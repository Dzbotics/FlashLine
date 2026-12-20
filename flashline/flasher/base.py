"""Flasher interface. Two implementations:

    simulated.SimulatedFlasher   fake boards for demos/tests (no hardware)
    esptool_flasher.EsptoolFlasher  real ESP32 over USB via esptool

The debugger agent NEVER gets a Flasher. Only the orchestrator calls these.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, Optional

from ..models import BoardInfo, BuildResult, VerifyResult

LogFn = Callable[[str], None]


class Flasher(ABC):
    simulated: bool = False

    @abstractmethod
    def list_ports(self) -> list[str]:
        """Ports that currently have an ESP32 attached (used by the watcher)."""

    @abstractmethod
    def identify(self, port: str, log: LogFn) -> BoardInfo:
        """Read MAC, chip type and flash size. Raise FlashLineError(ENVIRONMENTAL, ...) on failure."""

    @abstractmethod
    def flash(self, port: str, build: BuildResult, baud: int, log: LogFn) -> None:
        """Write the image and verify the written hash.
        Raise FlashLineError(Category.FLASH, reason_code, msg, log) on failure."""

    @abstractmethod
    def verify(self, port: str, timeout_s: float, log: LogFn) -> VerifyResult:
        """Reboot the board and parse the firmware's identity line from serial:
            FLASHLINE version=<semver> robot=<n> mac=<AA:BB:..>
        Also detect boot loops / panics within the timeout."""

    def reset_to_app(self, port: str, log: LogFn) -> bool:
        """Try to reboot a board stuck in the ROM bootloader into its app.
        Return True if a reset was issued. Default: not supported."""
        return False


def make_flasher(cfg) -> Flasher:
    kind = cfg["flasher"]["type"]
    if kind == "simulated":
        from .simulated import SimulatedFlasher
        return SimulatedFlasher(cfg)
    if kind == "esptool":
        from .esptool_flasher import EsptoolFlasher
        return EsptoolFlasher(cfg)
    raise ValueError(f"Unknown flasher type {kind!r} (simulated | esptool)")


# The identity line printed by the firmware on boot (and every 2 s after).
# Both the real verify step and the simulated device use this format.
IDENTITY_PREFIX = "FLASHLINE"


def parse_identity_line(line: str) -> Optional[dict]:
    """Parse 'FLASHLINE version=1.2.0 robot=7 mac=AA:BB:CC:DD:EE:FF' -> dict."""
    line = line.strip()
    idx = line.find(IDENTITY_PREFIX + " ")
    if idx < 0:
        return None
    out = {}
    for tok in line[idx + len(IDENTITY_PREFIX):].split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k.strip()] = v.strip()
    return out if {"version", "robot", "mac"} <= out.keys() else None
