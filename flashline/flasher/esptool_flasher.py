"""Real-hardware flasher: talks to an ESP32 over USB using esptool.

esptool is run as a subprocess (`python -m esptool ...`) so a crash or a hung
serial port can never take FlashLine down, and so we get a clean timeout.
Written against esptool 5.x (hyphenated commands such as `write-flash`); esptool
4.7+ also accepts those names.

The ESP32-C3 Super Mini has no UART chip: USB goes straight into the chip's
built-in USB-Serial-JTAG block (VID 0x303A). That port disappears and
re-appears when the chip resets, which is why verify() retries opening it.

Resetting out of download mode: if the operator put the chip into download mode
by hand (hold BOOT, tap RESET), an RTS "hard reset" over USB-Serial-JTAG often
drops it straight back into "waiting for download". The RTC-watchdog reset
(esptool `--after watchdog-reset`) does a full system reset that boots the app,
so that is the default after flashing, and reset_to_app() uses it to recover a
board that verify() found still sitting in the ROM bootloader.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import serial
from serial.tools import list_ports

from .. import credentials
from ..builder import _kill_tree, track_process, untrack_process
from ..models import BoardInfo, BuildResult, Category, FlashLineError, VerifyResult, normalize_mac
from .base import Flasher, LogFn, parse_identity_line

# USB vendor IDs we treat as "an ESP32 might be on this port".
ESP_USB_VIDS = {
    0x303A: "Espressif USB-Serial-JTAG",
    0x10C4: "Silicon Labs CP210x",
    0x1A86: "WCH CH340/CH343",
    0x0403: "FTDI",
}

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_MAC_LINE_RE = re.compile(r"\bMAC:\s*([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
_CHIP_RES = [re.compile(r"Chip type:\s*(.+)"), re.compile(r"Chip is\s+(.+)"),
             re.compile(r"Connected to\s+(ESP32[\w-]*)")]
_FLASH_SIZE_RE = re.compile(r"Detected flash size:\s*(\S+)")


class EsptoolFlasher(Flasher):
    simulated = False

    def __init__(self, cfg):
        self.cfg = cfg
        self.fcfg = cfg["flasher"]
        self.target = cfg["firmware"].get("target", "esp32c3")

    # ------------------------------------------------------------------ ports
    def list_ports(self) -> list[str]:
        """Serial ports that look like an ESP32 (or only the configured one)."""
        wanted = (self.fcfg.get("port") or "").strip()
        ports = list(list_ports.comports())
        if wanted:
            return [p.device for p in ports if p.device.lower() == wanted.lower()]
        return sorted(p.device for p in ports if p.vid in ESP_USB_VIDS)

    # ----------------------------------------------------------- run esptool
    def _esptool(self, args: list[str], log: LogFn, timeout_s: float) -> tuple[int, str, bool]:
        """Run esptool, streaming lines to `log`. Returns (exit_code, full_output, timed_out)."""
        cmd = [sys.executable, "-m", "esptool"] + args
        log("$ esptool " + " ".join(args))
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                                errors="replace", bufsize=1, env=credentials.scrubbed_env())
        timed_out = threading.Event()

        def _watchdog():
            timed_out.set()
            _kill_tree(proc)

        timer = threading.Timer(timeout_s, _watchdog)
        timer.daemon = True
        timer.start()
        track_process(proc)
        lines: list[str] = []
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = _ANSI_RE.sub("", raw.rstrip("\r\n"))
                if not line.strip():
                    continue
                lines.append(line)
                log(line)
            proc.wait()
        except BaseException:
            _kill_tree(proc)          # e.g. operator pressed STOP: never leave esptool running
            raise
        finally:
            timer.cancel()
            untrack_process(proc)
        return proc.returncode, "\n".join(lines), timed_out.is_set()

    # --------------------------------------------------------------- identify
    def identify(self, port: str, log: LogFn) -> BoardInfo:
        """Read MAC, chip type and flash size with `esptool flash-id`."""
        rc, out, timed_out = self._esptool(
            ["--chip", "auto", "-p", port, "-b", "115200", "--connect-attempts", "3", "flash-id"],
            log, 45)
        low = out.lower()
        if timed_out:
            raise FlashLineError(Category.ENVIRONMENTAL, "NO_CONNECT",
                                 f"Timed out talking to the board on {port}. Re-seat the cable.", out)
        if rc != 0 or not _MAC_LINE_RE.search(out):
            if "permission" in low or "access is denied" in low or "is busy" in low:
                raise FlashLineError(Category.ENVIRONMENTAL, "PERMISSION_DENIED",
                                     f"Cannot open {port}: it is in use or access was denied. "
                                     "Close any serial monitor and try again.", out)
            raise FlashLineError(Category.ENVIRONMENTAL, "NO_CONNECT",
                                 f"Could not connect to an ESP32 on {port}. Check the cable; "
                                 "hold BOOT while plugging in if it keeps failing.", out)
        try:
            mac = normalize_mac(_MAC_LINE_RE.search(out).group(1))
        except ValueError as exc:
            raise FlashLineError(Category.ENVIRONMENTAL, "BAD_MAC", str(exc), out) from exc

        chip = "unknown"
        for rx in _CHIP_RES:
            m = rx.search(out)
            if m:
                chip = m.group(1).strip()
                break
        size_m = _FLASH_SIZE_RE.search(out)
        return BoardInfo(port=port, mac=mac, chip=chip,
                         flash_size=size_m.group(1) if size_m else "unknown", simulated=False)

    # ------------------------------------------------------------------ flash
    @staticmethod
    def _flash_settings(build: BuildResult) -> list[str]:
        """--flash-mode/-freq/-size taken from the build's flasher_args.json (if present)."""
        fa_path = Path(build.build_dir) / "flasher_args.json" if build.build_dir else None
        if not fa_path or not fa_path.exists():
            return []
        try:
            s = json.loads(fa_path.read_text(encoding="utf-8")).get("flash_settings", {})
        except (OSError, ValueError):
            return []
        out: list[str] = []
        for key, flag in (("flash_mode", "--flash-mode"), ("flash_freq", "--flash-freq"),
                          ("flash_size", "--flash-size")):
            if s.get(key):
                out += [flag, str(s[key])]
        return out

    def flash(self, port: str, build: BuildResult, baud: int, log: LogFn) -> None:
        if not build.flash_files:
            raise FlashLineError(Category.FLASH, "FLASH_WRITE_ERROR", "Build has no files to flash.")
        if port not in self.list_ports():
            raise FlashLineError(Category.FLASH, "BOARD_UNPLUGGED", f"{port} is not present any more.")

        after = str(self.fcfg.get("after_flash_reset") or "watchdog-reset")
        args = ["--chip", self.target, "-p", port, "-b", str(baud), "--before", "default-reset",
                "--after", after, "write-flash", "--no-progress"]
        args += self._flash_settings(build)
        if self.fcfg.get("erase_before_flash"):
            args.append("--erase-all")
        # esptool verifies every written region with an on-chip MD5 by default
        # ("Hash of data verified.") - we deliberately do not pass --no-verify.
        for offset, path in build.flash_files:
            args += [str(offset), str(path)]

        rc, out, timed_out = self._esptool(args, log, float(self.fcfg.get("flash_timeout_seconds", 180)))
        if rc == 0 and not timed_out:
            return

        low = out.lower()
        if timed_out:
            code, msg = "FLASH_TIMEOUT", "Flashing timed out."
        elif port not in self.list_ports() or any(k in low for k in (
                "device disconnected", "clearcommerror", "writefile failed", "device not configured",
                "device reports readiness to read but returned no data")):
            code, msg = "BOARD_UNPLUGGED", "The board was unplugged during flashing."
        elif any(k in low for k in ("failed to connect", "no serial data received", "could not open port",
                                    "wrong boot mode", "timed out waiting for packet header")):
            code, msg = "FLASH_CONNECT_FAILED", "Could not connect to the board's bootloader."
        elif "hash of data" in low and ("differs" in low or "failed" in low) or "verify failed" in low \
                or "digest mismatch" in low:
            code, msg = "FLASH_VERIFY_MISMATCH", "Written image did not match what was sent."
        else:
            code, msg = "FLASH_WRITE_ERROR", "esptool failed while writing flash."
        raise FlashLineError(Category.FLASH, code, msg, out)

    def reset_to_app(self, port: str, log: LogFn) -> bool:
        """Kick a board that is stuck in the ROM bootloader into the app (RTC watchdog reset).

        Connects without resetting first (the chip is already in download mode) and
        leaves with a watchdog reset. Harmless if the app is already running: esptool
        just fails to connect.
        """
        log("[verify] board looks stuck in download mode, trying a watchdog reset")
        rc, _out, timed_out = self._esptool(
            ["--chip", self.target, "-p", port, "-b", "115200", "--before", "no-reset",
             "--after", "watchdog-reset", "--connect-attempts", "2", "--no-stub", "read-mac"],
            log, 25)
        return rc == 0 and not timed_out

    # ----------------------------------------------------------------- verify
    @staticmethod
    def _open_port(port: str, deadline: float) -> Optional[serial.Serial]:
        """Open the serial port, retrying while the USB device re-enumerates after a reset."""
        while time.monotonic() < deadline:
            ser = serial.Serial()
            ser.port, ser.baudrate, ser.timeout = port, 115200, 0.3
            # Keep DTR/RTS low so opening the port does not reset the chip or enter the bootloader.
            ser.dtr = False
            ser.rts = False
            try:
                ser.open()
                return ser
            except (serial.SerialException, OSError):
                time.sleep(0.3)
        return None

    @staticmethod
    def _pulse_reset(ser: serial.Serial) -> None:
        """Hard-reset the chip via RTS (wired to EN, also on USB-Serial-JTAG)."""
        try:
            ser.dtr = False
            ser.rts = True
            time.sleep(0.15)
            ser.rts = False
        except (serial.SerialException, OSError):
            pass

    def verify(self, port: str, timeout_s: float, log: LogFn) -> VerifyResult:
        """Read serial output until the FLASHLINE identity line appears (or panic / timeout)."""
        t0 = time.monotonic()
        deadline = t0 + timeout_s
        boot_lines: list[str] = []
        ser = self._open_port(port, deadline)
        if ser is None:
            return VerifyResult(ok=False, reason_code="VERIFY_NO_PORT",
                                message=f"Could not open {port} after flashing (board did not re-appear).")
        got_bytes = False
        reset_tried = False
        rst_count = 0
        buf = b""
        try:
            while time.monotonic() < deadline:
                try:
                    chunk = ser.read(256)
                except (serial.SerialException, OSError):
                    # USB re-enumerated underneath us: reopen and keep going.
                    ser.close()
                    ser = self._open_port(port, deadline)
                    if ser is None:
                        break
                    continue
                if chunk:
                    got_bytes = True
                    buf += chunk
                elif (not got_bytes and not reset_tried and time.monotonic() - t0 > 4):
                    log("[verify] no serial output yet, resetting the board")
                    reset_tried = True
                    self._pulse_reset(ser)
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = _ANSI_RE.sub("", raw.decode("utf-8", errors="replace")).strip()
                    if not line:
                        continue
                    boot_lines.append(line)
                    log(f"[serial] {line}")
                    boot_log = "\n".join(boot_lines)
                    low_line = line.lower()
                    if "waiting for download" in low_line or "(download" in low_line:
                        # ROM bootloader, not our app: waiting longer will not help.
                        return VerifyResult(ok=False, boot_log=boot_log, reason_code="VERIFY_IN_DOWNLOAD_MODE",
                                            message="Board rebooted into download mode instead of the "
                                                    "firmware. Press RESET on the board.")
                    ident = parse_identity_line(line)
                    if ident:
                        try:
                            mac = normalize_mac(ident["mac"])
                            robot = int(ident["robot"])
                        except ValueError:
                            return VerifyResult(ok=False, boot_log=boot_log, reason_code="VERIFY_BAD_IDENTITY",
                                                message=f"Unreadable identity line: {line}")
                        return VerifyResult(ok=True, version=ident["version"], robot_number=robot,
                                            mac=mac, boot_log=boot_log)
                    if "guru meditation" in line.lower() or "abort() was called" in line.lower() \
                            or line.startswith("Backtrace:"):
                        return VerifyResult(ok=False, boot_log=boot_log, reason_code="BOOT_PANIC",
                                            message="Firmware crashed (panic) right after boot.")
                    if re.match(r"^(ESP-ROM:|rst:)", line) and "rst:" in line:
                        rst_count += 1
                        if rst_count > 2:
                            return VerifyResult(ok=False, boot_log=boot_log, reason_code="BOOT_LOOP",
                                                message="Board keeps resetting (boot loop).")
        finally:
            try:
                ser.close()
            except Exception:
                pass
        return VerifyResult(ok=False, boot_log="\n".join(boot_lines), reason_code="VERIFY_TIMEOUT",
                            message=f"No FLASHLINE identity line within {timeout_s:.0f}s.")
