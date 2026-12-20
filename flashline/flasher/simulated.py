"""Simulated ESP32 boards, so the whole pipeline can be demoed without hardware.

Boards are "plugged in" from the dashboard (or tests) with plug()/unplug().
Each simulated board remembers what was flashed onto it, so the verify step
reads back the same identity line a real board would print:

    FLASHLINE version=1.2.0 robot=7 mac=DE:AD:BE:EF:00:07
"""
from __future__ import annotations

import random
import threading
import time

from ..models import BoardInfo, BuildResult, Category, FlashLineError, VerifyResult, normalize_mac
from .base import Flasher, LogFn, parse_identity_line


class SimulatedBoard:
    def __init__(self, mac: str, flaky: bool = False):
        self.mac = mac
        self.flaky = flaky              # first flash attempt fails (demo of the retry ladder)
        self.flash_attempts = 0
        self.version: str | None = None
        self.robot_number: int | None = None


class SimulatedFlasher(Flasher):
    simulated = True

    def __init__(self, cfg, speed: float = 1.0):
        self.cfg = cfg
        self.speed = speed  # tests use a tiny value so nothing sleeps
        self._lock = threading.Lock()
        self._boards: dict[str, SimulatedBoard] = {}   # port -> board
        self._flashed: dict[str, tuple] = {}            # mac -> (version, robot) survives unplug
        self._fail_first = bool(cfg["flasher"].get("simulated", {}).get("fail_first_flash_attempt"))

    # -------------------------------------------------------- demo controls
    def plug(self, mac: str | None = None, flaky: bool = False) -> str:
        """Attach a fake board. mac=None makes a brand-new random (fake) MAC."""
        if mac is None:
            # 02:xx = "locally administered" MAC, so it can never clash with a real device.
            mac = "02:FA:4E:" + ":".join(f"{random.randint(0, 255):02X}" for _ in range(3))
        mac = normalize_mac(mac)
        with self._lock:
            port = f"SIM{len(self._boards) + 1}"
            board = SimulatedBoard(mac, flaky=flaky or self._fail_first)
            if mac in self._flashed:
                board.version, board.robot_number = self._flashed[mac]
            self._boards[port] = board
        return port

    def unplug(self, port: str | None = None) -> None:
        with self._lock:
            if port is None:
                self._boards.clear()
            else:
                self._boards.pop(port, None)

    def _board(self, port: str) -> SimulatedBoard:
        with self._lock:
            board = self._boards.get(port)
        if board is None:
            raise FlashLineError(Category.FLASH, "BOARD_UNPLUGGED", f"Board on {port} was unplugged")
        return board

    def _sleep(self, seconds: float) -> None:
        time.sleep(seconds * self.speed)

    # -------------------------------------------------------- Flasher API
    def list_ports(self) -> list[str]:
        with self._lock:
            return list(self._boards)

    def identify(self, port: str, log: LogFn) -> BoardInfo:
        board = self._board(port)
        log(f"[sim] esptool read-mac on {port}")
        self._sleep(0.6)
        log(f"[sim] Chip is ESP32-C3 (QFN32) (revision v0.4), MAC: {board.mac}")
        return BoardInfo(port=port, mac=board.mac, chip="ESP32-C3", flash_size="4MB", simulated=True)

    def flash(self, port: str, build: BuildResult, baud: int, log: LogFn) -> None:
        board = self._board(port)
        board.flash_attempts += 1
        log(f"[sim] Connecting to {port} at {baud} baud...")
        self._sleep(0.5)
        if board.flaky and board.flash_attempts == 1:
            log("[sim] A fatal error occurred: Failed to connect to ESP32-C3: No serial data received.")
            raise FlashLineError(Category.FLASH, "FLASH_CONNECT_FAILED",
                                 "Failed to connect to the board (simulated flaky cable)")
        size = max(build.size_bytes, 1)
        for pct in (25, 50, 75, 100):
            self._sleep(0.35)
            self._board(port)  # raises if unplugged mid-flash
            log(f"[sim] Writing at 0x{0x10000 + size * pct // 100:08x}... ({pct} %)")
        log(f"[sim] Hash of data verified. sha256={build.artifact_sha256[:16]}...")
        # Remember what was "written" so verify() can read it back.
        stamped = getattr(build, "stamped", None) or {}
        board.version = stamped.get("version")
        board.robot_number = stamped.get("robot_number")
        self._flashed[board.mac] = (board.version, board.robot_number)

    def verify(self, port: str, timeout_s: float, log: LogFn) -> VerifyResult:
        board = self._board(port)
        log("[sim] Hard resetting via RTS pin... reading boot output")
        self._sleep(0.8)
        line = f"FLASHLINE version={board.version} robot={board.robot_number} mac={board.mac}"
        log(f"[sim] {line}")
        ident = parse_identity_line(line) or {}
        try:
            robot = int(ident.get("robot", ""))
        except ValueError:
            robot = None
        return VerifyResult(ok=True, version=ident.get("version"), robot_number=robot,
                            mac=ident.get("mac"), boot_log=line)
