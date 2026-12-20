"""Gate 2: static checks.

Uses cppcheck if it is installed (https://cppcheck.sourceforge.io), plus a few
built-in source rules that need no tools. -Wall -Wextra are enabled in
firmware_demo/main/CMakeLists.txt, so their output is covered by the compile gate.
"""
import re
import shutil
import subprocess

from ..models import GateResult, GateStatus

# Built-in rules: (regex, reason_code, message)
RULES = [
    (re.compile(r"\bgets\s*\("), "UNSAFE_GETS", "gets() is unsafe"),
    (re.compile(r"\bsprintf\s*\("), "UNSAFE_SPRINTF", "use snprintf() instead of sprintf()"),
    (re.compile(r"\bwhile\s*\(\s*1\s*\)\s*;\s*$", re.M), "BUSY_LOOP", "empty busy loop starves the watchdog"),
]


def run(ctx) -> GateResult:
    main = ctx.firmware_dir / "main"
    problems = []
    for src in sorted(main.glob("*.[ch]")):
        text = src.read_text(encoding="utf-8", errors="replace")
        for rx, code, msg in RULES:
            for m in rx.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                problems.append(f"main/{src.name}:{line}: {code}: {msg}")
    if problems:
        return GateResult("static_checks", GateStatus.FAIL, "STATIC_CHECK", problems[0],
                          log="\n".join(problems))

    cppcheck = shutil.which("cppcheck")
    if not cppcheck:
        return GateResult("static_checks", GateStatus.PASS, message="built-in rules ok (cppcheck not installed)")
    proc = subprocess.run([cppcheck, "--enable=warning,portability", "--error-exitcode=1",
                           "--quiet", "--inline-suppr", "--suppress=missingIncludeSystem", str(main)],
                          capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        first = (proc.stderr or proc.stdout).strip().splitlines()
        return GateResult("static_checks", GateStatus.FAIL, "CPPCHECK",
                          first[0] if first else "cppcheck failed", log=proc.stderr + proc.stdout)
    return GateResult("static_checks", GateStatus.PASS, message="cppcheck + built-in rules ok")
