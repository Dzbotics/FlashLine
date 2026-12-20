"""Builder: stamp the robot number into the firmware and compile it.

Two modes (cfg["builder"]["mode"]):

    idf        real ESP-IDF build through idf.py (needs ESP-IDF installed)
    simulated  no compiler needed: fake-but-deterministic artifact plus a
               tiny "simulated compiler" that rejects obviously broken C
               (unbalanced braces, unknown #include, missing semicolon).
               This lets the debugger-agent demo work on any machine.
    auto       idf if ESP-IDF can be found, otherwise simulated (default)

Public API used by the orchestrator:

    b = Builder(cfg)
    b.mode                                  -> "idf" | "simulated"
    b.stamp(firmware_dir, robot_number)     -> Path of generated robot_id.h
    b.build(firmware_dir, log, build_dir)   -> BuildResult

`firmware_dir` may be the real firmware folder or a scratch copy (the debugger
agent's sandbox) so nothing here hardcodes a project path.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import credentials
from .models import BuildResult

LogFn = Callable[[str], None]

IS_WINDOWS = os.name == "nt"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


# =============================================================================
# ESP-IDF discovery
# =============================================================================
def _eim_json_candidates() -> list[Path]:
    """Places the ESP-IDF Installation Manager (used by the VS Code extension)
    records installed ESP-IDF versions."""
    out: list[Path] = []
    tools = os.environ.get("IDF_TOOLS_PATH")
    if tools:
        out.append(Path(tools) / "eim_idf.json")
    if IS_WINDOWS:
        out.append(Path(r"C:\Espressif\tools\eim_idf.json"))
    out.append(Path.home() / ".espressif" / "tools" / "eim_idf.json")
    out.append(Path.home() / ".espressif" / "eim_idf.json")
    return out


def _script_kind(script: Path) -> str:
    ext = script.suffix.lower()
    return {".ps1": "ps1", ".bat": "bat", ".cmd": "bat", ".sh": "sh"}.get(ext, "sh")


def _export_script_for(idf_path: Path) -> Optional[Path]:
    """Pick the export script that ships with ESP-IDF for this OS."""
    names = ["export.ps1", "export.bat"] if IS_WINDOWS else ["export.sh"]
    for n in names:
        p = idf_path / n
        if p.exists():
            return p
    return None


def find_idf(cfg) -> Optional[dict]:
    """Locate ESP-IDF. Returns {"idf_path", "activate_script", "kind", "source"} or None.

    Order: cfg builder.idf_activate_script / idf_path -> EIM install (what the
    VS Code ESP-IDF extension uses) -> $IDF_PATH environment variable.
    """
    bcfg = cfg.get("builder", {}) if hasattr(cfg, "get") else {}

    def _path(p: str) -> Path:
        return cfg.path(p) if hasattr(cfg, "path") else Path(os.path.expandvars(p))

    # 1. explicit config -------------------------------------------------------
    script = (bcfg.get("idf_activate_script") or "").strip()
    idf_path = (bcfg.get("idf_path") or "").strip()
    if script:
        sp = _path(script)
        if sp.exists():
            return {"idf_path": str(_path(idf_path)) if idf_path else os.environ.get("IDF_PATH", ""),
                    "activate_script": str(sp), "kind": _script_kind(sp), "source": "config"}
    if idf_path:
        ip = _path(idf_path)
        exp = _export_script_for(ip)
        if exp:
            return {"idf_path": str(ip), "activate_script": str(exp),
                    "kind": _script_kind(exp), "source": "config"}

    # 2. EIM install (VS Code ESP-IDF extension) --------------------------------
    for jf in _eim_json_candidates():
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        entries = data.get("idfInstalled") or []
        sel = data.get("idfSelectedId")
        chosen = next((e for e in entries if e.get("id") == sel), None) or (entries[0] if entries else None)
        if not chosen:
            continue
        ip = Path(chosen.get("path", ""))
        act = Path(chosen.get("activationScript", "") or "")
        if IS_WINDOWS and act.suffix.lower() != ".ps1":
            act = Path("")
        if act.name and act.exists():
            return {"idf_path": str(ip), "activate_script": str(act),
                    "kind": _script_kind(act), "source": f"eim:{jf}"}
        exp = _export_script_for(ip)
        if exp:
            return {"idf_path": str(ip), "activate_script": str(exp),
                    "kind": _script_kind(exp), "source": f"eim:{jf}"}

    # 3. $IDF_PATH ---------------------------------------------------------------
    env_ip = os.environ.get("IDF_PATH")
    if env_ip:
        exp = _export_script_for(Path(env_ip))
        if exp:
            return {"idf_path": env_ip, "activate_script": str(exp),
                    "kind": _script_kind(exp), "source": "env:IDF_PATH"}
    return None


# =============================================================================
# Helpers
# =============================================================================
def _ps_quote(s: str) -> str:
    """Quote a string as a PowerShell single-quoted literal."""
    return "'" + str(s).replace("'", "''") + "'"


def _sh_quote(s: str) -> str:
    return "'" + str(s).replace("'", "'\\''") + "'"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, timeout=15)
        else:
            proc.kill()
    except Exception:
        pass


# Child processes (idf.py, esptool) that are running right now, so the operator's
# emergency STOP can kill them immediately instead of waiting for their next line.
_ACTIVE_PROCS: set = set()
_ACTIVE_LOCK = threading.Lock()


def track_process(proc: subprocess.Popen) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_PROCS.add(proc)


def untrack_process(proc: subprocess.Popen) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_PROCS.discard(proc)


def kill_active_processes() -> int:
    """Kill every tracked child process (emergency stop). Returns how many were running."""
    with _ACTIVE_LOCK:
        procs = [p for p in _ACTIVE_PROCS if p.poll() is None]
    for p in procs:
        _kill_tree(p)
    return len(procs)


def _sdkconfig_target(firmware_dir: Path) -> Optional[str]:
    sdk = firmware_dir / "sdkconfig"
    if not sdk.exists():
        return None
    try:
        for line in sdk.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r'CONFIG_IDF_TARGET="([^"]+)"', line)
            if m:
                return m.group(1)
    except OSError:
        pass
    return None


def classify_failure(log: str) -> str:
    """Map a failed build log to a reason code (best effort)."""
    low = log.lower()
    if any(k in low for k in ("overflowed", "partition is too small", "does not fit",
                              "image is too big", "app partition is too")):
        return "PARTITION_OVERFLOW"
    if "undefined reference to" in low or "ld returned" in low or "collect2: error" in low:
        return "LINK_ERROR"
    if "no such file or directory" in low and "fatal error" in low:
        return "MISSING_DEPENDENCY"
    if "failed to resolve component" in low or "could not find a package" in low \
            or "no module named" in low:
        return "MISSING_DEPENDENCY"
    return "COMPILE_ERROR"


def _read_partition_app_size(build_dir: Path) -> int:
    """Size of the first app partition in the built partition table (0 if unknown).

    Partition table entries are 32 bytes: magic(2) type(1) subtype(1) offset(4)
    size(4) name(16) flags(4). Type 0 = app.
    """
    pt = build_dir / "partition_table" / "partition-table.bin"
    try:
        data = pt.read_bytes()
    except OSError:
        return 0
    for i in range(0, len(data) - 31, 32):
        magic, ptype, _sub, _off, size = struct.unpack_from("<HBBII", data, i)
        if magic != 0x50AA:
            break
        if ptype == 0:
            return size
    return 0


# =============================================================================
# Simulated compiler (used when ESP-IDF isn't installed)
# =============================================================================
# Headers a real ESP-IDF build of the demo firmware can resolve.
KNOWN_HEADERS = {
    "stdio.h", "string.h", "stdint.h", "stdlib.h", "stdbool.h",
    "freertos/FreeRTOS.h", "freertos/task.h", "driver/gpio.h", "esp_log.h",
    "esp_mac.h", "esp_app_desc.h", "esp_system.h", "sdkconfig.h", "robot_id.h",
}


def _strip_c(text: str) -> str:
    """Blank out comments and the *contents* of string/char literals, keeping
    newlines and column positions so line numbers stay correct."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":                       # line comment
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
        elif c == "/" and nxt == "*":                     # block comment
            out.append("  ")
            i += 2
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            if i < n:
                out.append("  ")
                i += 2
        elif c in "\"'":                                  # string / char literal
            quote = c
            out.append(c)
            i += 1
            while i < n and text[i] != quote and text[i] != "\n":
                if text[i] == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                else:
                    out.append(" ")
                    i += 1
            if i < n and text[i] == quote:
                out.append(quote)
                i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


_CONTROL_START = re.compile(r"^(if|for|while|switch|else)\b")
_CONT_END = tuple("=+-*/%&|^<>,?:([\\.")
_CONT_START = tuple("+-*/%&|^<>=?:.,)]}")


def simulated_compile_check(firmware_dir: Path) -> list[str]:
    """Return gcc-style error lines for obviously broken C in main/*.c, else []."""
    errors: list[str] = []
    main_dir = firmware_dir / "main"
    local_headers = {p.name for p in main_dir.glob("*.h")} if main_dir.exists() else set()
    for src in sorted(main_dir.glob("*.c")) if main_dir.exists() else []:
        rel = f"main/{src.name}"
        raw = src.read_text(encoding="utf-8", errors="replace")
        raw_lines = raw.splitlines()

        # 1. #include of a header that does not exist -----------------------------
        for ln, line in enumerate(raw_lines, 1):
            m = re.match(r'\s*#\s*include\s*[<"]([^>"]+)[>"]', line)
            if m and m.group(1) not in KNOWN_HEADERS and m.group(1) not in local_headers:
                errors.append(f"{rel}:{ln}:10: fatal error: {m.group(1)}: No such file or directory")

        # 2. unbalanced braces / parentheses ---------------------------------------
        code = _strip_c(raw)
        code_lines = code.split("\n")
        stack: list[tuple[str, int]] = []
        pairs = {")": "(", "]": "[", "}": "{"}
        for ln, line in enumerate(code_lines, 1):
            if line.lstrip().startswith("#"):
                continue                                   # preprocessor lines
            for ch in line:
                if ch in "([{":
                    stack.append((ch, ln))
                elif ch in ")]}":
                    if stack and stack[-1][0] == pairs[ch]:
                        stack.pop()
                    else:
                        errors.append(f"{rel}:{ln}: error: expected declaration specifiers or "
                                      f"'...' before '{ch}' token (unbalanced '{ch}')")
        if stack:
            ch, ln = stack[-1]
            end_ln = max(len(raw_lines), 1)
            errors.append(f"{rel}:{end_ln}: error: expected declaration or statement at end of input "
                          f"(unclosed '{ch}' opened at line {ln})")

        # 3. missing ';' at the end of a statement inside a function -----------------
        depth, paren, prev_cont, ctrl_stmt = 0, 0, False, False
        stripped = [l.rstrip() for l in code_lines]
        for idx, line in enumerate(stripped):
            ln = idx + 1
            body = line.strip()
            start_paren = paren
            start_depth = depth
            if not body.startswith("#"):
                for ch in body:
                    depth += ch == "{"
                    depth -= ch == "}"
                    paren += ch in "(["
                    paren -= ch in ")]"
            if not body or body.startswith("#"):
                continue
            nxt = next((l.strip() for l in stripped[idx + 1:] if l.strip()), "")
            if start_paren == 0 and not prev_cont:       # first line of a new statement
                ctrl_stmt = bool(_CONTROL_START.match(body))
            suspicious = (
                start_depth >= 1 and paren == 0 and not prev_cont and not ctrl_stmt
                and re.search(r"[A-Za-z0-9_\]\)\"']$", body)
                and not re.search(r"\b(else|do)$", body)
                and not body.startswith(("case ", "default"))
                and not (nxt.startswith(_CONT_START) and not nxt.startswith("}"))
                and not (nxt.startswith("}") and not body.endswith(")"))   # initializer lists
                and not nxt.startswith("{")
            )
            if suspicious:
                errors.append(f"{rel}:{ln}: error: expected ';' at end of statement "
                              f"(next token: '{nxt[:20]}')")
            prev_cont = paren > 0 or body.endswith(_CONT_END) or body.endswith("\\")
            if paren > 0:
                prev_cont = False        # inside ( ): handled by the paren depth, not the operator rule
    return errors


# =============================================================================
# Builder
# =============================================================================
class Builder:
    def __init__(self, cfg):
        self.cfg = cfg
        self._bcfg = cfg.get("builder", {})
        self._fcfg = cfg.get("firmware", {})
        want = (self._bcfg.get("mode") or "auto").lower()
        if want not in ("auto", "idf", "simulated"):
            raise ValueError(f"builder.mode must be auto|idf|simulated, got {want!r}")
        self.idf = find_idf(cfg) if want in ("auto", "idf") else None
        self._mode = want if want != "auto" else ("idf" if self.idf else "simulated")

    @property
    def mode(self) -> str:
        return self._mode

    # ------------------------------------------------------------------ stamp
    def stamp(self, firmware_dir: Path, robot_number: int) -> Path:
        """Write the generated robot_id.h (never hand-edited). Returns its path."""
        firmware_dir = Path(firmware_dir)
        if not isinstance(robot_number, int) or isinstance(robot_number, bool) or robot_number < 0:
            raise ValueError(f"robot_number must be a non-negative int, got {robot_number!r}")
        header = firmware_dir / self._fcfg.get("robot_id_header", "main/robot_id.h")
        header.parent.mkdir(parents=True, exist_ok=True)
        content = (
            "/* DO NOT EDIT - generated by FlashLine.\n"
            " * This file is rewritten for every unit that is flashed. */\n"
            "#ifndef ROBOT_ID_H\n"
            "#define ROBOT_ID_H\n"
            f"#define ROBOT_ID {robot_number}\n"
            "#endif\n"
        )
        # Only touch the file when it changes so the compiler can reuse its cache.
        created = not header.exists()
        if created or header.read_text(encoding="utf-8") != content:
            header.write_text(content, encoding="utf-8", newline="\n")
        if created:
            # main.c uses __has_include("robot_id.h"). If the build folder was made
            # before this header existed (e.g. a VS Code build), ninja does not know
            # main.c depends on it - touch the sources so they are recompiled.
            for src in header.parent.glob("*.c"):
                src.touch()
        return header

    # ------------------------------------------------------------------ build
    def build(self, firmware_dir: Path, log: LogFn, build_dir: Path | None = None) -> BuildResult:
        firmware_dir = Path(firmware_dir)
        build_dir = Path(build_dir) if build_dir else firmware_dir / "build"
        build_dir.mkdir(parents=True, exist_ok=True)
        if self._mode == "simulated":
            return self._build_simulated(firmware_dir, build_dir, log)
        return self._build_idf(firmware_dir, build_dir, log)

    # --------------------------------------------------------- real ESP-IDF
    def _command(self, firmware_dir: Path, build_dir: Path, idf_args: list[str]) -> list[str]:
        """Command line that activates ESP-IDF and then runs idf.py with idf_args."""
        target = self._fcfg.get("target", "esp32c3")
        idf = self.idf
        script, kind = idf["activate_script"], idf["kind"]
        idf_py_args = ["-C", str(firmware_dir), "-B", str(build_dir)] + idf_args
        if kind == "ps1":
            quoted = " ".join(_ps_quote(a) for a in idf_py_args)
            # `python` is the ESP-IDF venv python once the script has run; calling
            # idf.py through it works for both the EIM profile and export.ps1.
            cmd = (f"& {_ps_quote(script)}; "
                   f"$env:IDF_TARGET={_ps_quote(target)}; "
                   f"python (Join-Path $env:IDF_PATH 'tools/idf.py') {quoted}; "
                   f"exit $LASTEXITCODE")
            return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd]
        if kind == "bat":
            quoted = " ".join(f'"{a}"' for a in idf_py_args)
            return ["cmd", "/c", f'call "{script}" && set IDF_TARGET={target}&& '
                                 f'python "%IDF_PATH%\\tools\\idf.py" {quoted}']
        quoted = " ".join(_sh_quote(a) for a in idf_py_args)
        return ["bash", "-c", f". {_sh_quote(script)} >/dev/null 2>&1 && "
                              f"IDF_TARGET={_sh_quote(target)} python \"$IDF_PATH/tools/idf.py\" {quoted}"]

    def _run_streaming(self, cmd: list[str], log: LogFn, timeout_s: float, collected: list[str]) -> int:
        """Run cmd, streaming each output line to `log`. Returns exit code (-1 on timeout)."""
        # Drop variables that confuse idf.py: our own venv, and MSYS/MinGW markers that
        # are set when FlashLine is launched from Git Bash (idf.py refuses to run then).
        drop = {"VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "MSYSTEM", "MSYSTEM_PREFIX",
                "MINGW_PREFIX", "MINGW_CHOST", "MINGW_PACKAGE_PREFIX", "MSYSTEM_CARCH", "MSYSTEM_CHOST"}
        env = credentials.scrubbed_env(extra_drop=drop)   # build tools run code we don't control: no API keys
        env.update(PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=env, text=True,
                                encoding="utf-8", errors="replace", bufsize=1)
        timed_out = threading.Event()

        def _watchdog():
            timed_out.set()
            _kill_tree(proc)

        timer = threading.Timer(timeout_s, _watchdog)
        timer.daemon = True
        timer.start()
        track_process(proc)
        try:
            assert proc.stdout is not None
            in_banner, banner_lines = False, 0  # hide the ESP-IDF activation script's welcome text
            for raw in proc.stdout:
                line = _ANSI_RE.sub("", raw.rstrip("\r\n"))
                if line.startswith("IDF PowerShell Environment"):
                    in_banner, banner_lines = True, 0
                if in_banner:
                    banner_lines += 1
                    # Bounded: if the banner text ever changes we stop hiding after 40 lines.
                    if line.startswith("You can now use IDF commands") or banner_lines > 40:
                        in_banner = False
                    continue
                if not line.strip():
                    continue
                collected.append(line)
                log(line)
            proc.wait()
        except BaseException:
            _kill_tree(proc)          # e.g. operator pressed STOP: never leave idf.py running
            raise
        finally:
            timer.cancel()
            untrack_process(proc)
        return -1 if timed_out.is_set() else proc.returncode

    def _build_idf(self, firmware_dir: Path, build_dir: Path, log: LogFn) -> BuildResult:
        res = BuildResult(ok=False, firmware_dir=str(firmware_dir), build_dir=str(build_dir))
        if not self.idf:
            res.reason_code = "IDF_NOT_FOUND"
            res.log = ("ESP-IDF was not found. Install it (VS Code ESP-IDF extension) or set "
                       "builder.idf_path / builder.idf_activate_script, or use builder.mode: simulated.")
            log(res.log)
            return res
        timeout = float(self._bcfg.get("timeout_seconds", 900))
        deadline = time.monotonic() + timeout
        collected: list[str] = []
        target = self._fcfg.get("target", "esp32c3")
        log(f"[build] ESP-IDF: {self.idf['idf_path']} (via {self.idf['source']})")

        # set-target wipes the build dir, so only do it when sdkconfig has a different target.
        existing = _sdkconfig_target(firmware_dir)
        steps = []
        if existing and existing != target:
            log(f"[build] sdkconfig target is {existing}, switching to {target}")
            steps.append(["set-target", target])
        steps.append(["build"])

        rc = 0
        for step in steps:
            remaining = max(deadline - time.monotonic(), 1)
            rc = self._run_streaming(self._command(firmware_dir, build_dir, step), log, remaining, collected)
            if rc != 0:
                break
        res.log = "\n".join(collected)
        if rc == -1:
            res.reason_code = "BUILD_TIMEOUT"
            res.log += f"\nBuild timed out after {timeout:.0f}s"
            return res
        if rc != 0:
            res.reason_code = classify_failure(res.log)
            return res

        # ---- success: gather artifacts from flasher_args.json ----
        fa_path = build_dir / "flasher_args.json"
        try:
            fa = json.loads(fa_path.read_text(encoding="utf-8"))
            flash_files = [(off, str((build_dir / rel).resolve())) for off, rel in fa["flash_files"].items()]
            app_rel = fa.get("app", {}).get("file") or next(
                (r for o, r in fa["flash_files"].items() if r.endswith(".bin") and "bootloader" not in r
                 and "partition" not in r), None)
            app_bin = (build_dir / app_rel).resolve()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            res.reason_code = "ARTIFACT_MISSING"
            res.log += f"\nBuild reported success but flasher_args.json is unusable: {exc}"
            return res
        if not app_bin.exists():
            res.reason_code = "ARTIFACT_MISSING"
            res.log += f"\nApplication binary not found: {app_bin}"
            return res
        flash_files.sort(key=lambda f: int(f[0], 16))
        res.ok = True
        res.app_bin = str(app_bin)
        res.artifact_sha256 = _sha256_file(app_bin)
        res.size_bytes = app_bin.stat().st_size
        res.partition_size_bytes = _read_partition_app_size(build_dir) or 0x100000
        res.flash_files = flash_files
        return res

    # ------------------------------------------------------------ simulated
    def _build_simulated(self, firmware_dir: Path, build_dir: Path, log: LogFn) -> BuildResult:
        res = BuildResult(ok=False, firmware_dir=str(firmware_dir), build_dir=str(build_dir),
                          simulated=True)
        lines: list[str] = []

        def emit(s: str) -> None:
            lines.append(s)
            log(s)

        emit("[sim-build] ESP-IDF not used: simulated compile (no toolchain needed)")
        emit(f"[sim-build] project: {firmware_dir.name}  target: {self._fcfg.get('target', 'esp32c3')}")

        main_dir = firmware_dir / "main"
        sources = sorted(main_dir.glob("*.c")) if main_dir.exists() else []
        if not sources:
            emit("CMake Error: no source files found in main/")
            res.reason_code = "COMPILE_ERROR"
            res.log = "\n".join(lines)
            return res
        for src in sources:
            emit(f"[sim-build] Building C object main/{src.name}.obj")

        errors = simulated_compile_check(firmware_dir)
        if errors:
            for e in errors:
                emit(e)
            emit(f"ninja: build stopped: subcommand failed. ({len(errors)} error(s))")
            res.reason_code = classify_failure("\n".join(errors))
            res.log = "\n".join(lines)
            return res

        # Deterministic fake image: same sources + robot number => identical bytes.
        seed = hashlib.sha256()
        for p in sorted(list(main_dir.glob("*.c")) + list(main_dir.glob("*.h")) + list(main_dir.glob("*.txt"))
                        + [firmware_dir / "version.txt"]):
            if p.exists():
                seed.update(p.name.encode() + b"\0" + p.read_bytes() + b"\0")
        size = 180_000 + int.from_bytes(seed.digest()[:2], "big") % 8192
        size -= size % 16
        body = hashlib.shake_256(seed.digest()).digest(size - 8)
        image = b"\xE9\x03\x02\x2F" + struct.pack("<I", 0x40380000) + body   # looks like an ESP image header
        app_bin = build_dir / "flashline_demo.bin"
        app_bin.write_bytes(image)
        emit("[sim-build] Linking CXX executable flashline_demo.elf")
        emit(f"[sim-build] Generated {app_bin.name}")
        emit(f"flashline_demo.bin binary size 0x{len(image):x} bytes. "
             f"Smallest app partition is 0x100000 bytes.")

        res.ok = True
        res.app_bin = str(app_bin)
        res.artifact_sha256 = hashlib.sha256(image).hexdigest()
        res.size_bytes = len(image)
        res.partition_size_bytes = 0x100000
        res.flash_files = [("0x10000", str(app_bin))]
        res.log = "\n".join(lines)
        return res
