"""Shared data types used across FlashLine.

Every module (orchestrator, tracker, flasher, builder, gates, agents, UI)
talks in terms of these small dataclasses, so they live in one place.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Optional


# ---------------------------------------------------------------------------
# State machine states (plan section 3)
# ---------------------------------------------------------------------------
class State(str, Enum):
    IDLE = "IDLE"
    DETECTED = "DETECTED"
    IDENTIFY = "IDENTIFY"
    LOOKUP = "LOOKUP"
    NEW_UNIT = "NEW_UNIT"
    UPGRADE = "UPGRADE"
    SKIP = "SKIP"
    BLOCKED = "BLOCKED"
    PREPARE = "PREPARE"
    BUILD = "BUILD"
    GATES = "GATES"
    DEBUGGING = "DEBUGGING"          # debugger agent is working on a failure
    AWAITING_OPERATOR = "AWAITING_OPERATOR"  # amber: needs a human click
    FLASH = "FLASH"
    VERIFY = "VERIFY"
    RECORD = "RECORD"
    DONE = "DONE"
    FAILED = "FAILED"
    WAIT_UNPLUG = "WAIT_UNPLUG"


# ---------------------------------------------------------------------------
# Failure categories (plan section 5). Each category has a different owner.
# ---------------------------------------------------------------------------
class Category(str, Enum):
    ENVIRONMENTAL = "environmental"
    BUILD = "build"
    GATE = "gate"
    FLASH = "flash"
    INTEGRITY = "integrity"
    TRACKER = "tracker"


class FlashLineError(Exception):
    """A failure with a reason code + category. Raised anywhere in the pipeline."""

    def __init__(self, category: Category, reason_code: str, message: str, log: str = ""):
        super().__init__(message)
        self.category = category
        self.reason_code = reason_code
        self.message = message
        self.log = log

    def to_dict(self) -> dict:
        return {"category": self.category.value, "reason_code": self.reason_code,
                "message": self.message}


class TrackerUnavailable(FlashLineError):
    def __init__(self, message: str):
        super().__init__(Category.TRACKER, "TRACKER_UNAVAILABLE", message)


# ---------------------------------------------------------------------------
# MAC helpers
# ---------------------------------------------------------------------------
_MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


def normalize_mac(mac: str) -> str:
    """Return MAC as uppercase colon-separated (AA:BB:CC:DD:EE:FF).

    Raises ValueError for malformed or all-zero / all-FF MACs (plan 4.2).
    """
    if mac is None:
        raise ValueError("MAC is empty")
    text = str(mac).strip()
    if re.search(r"[^0-9A-Fa-f:\-. ]", text):
        raise ValueError(f"Malformed MAC: {mac!r}")
    hexdigits = re.sub(r"[^0-9A-Fa-f]", "", text).upper()
    if len(hexdigits) != 12:
        raise ValueError(f"Malformed MAC: {mac!r}")
    out = ":".join(hexdigits[i:i + 2] for i in range(0, 12, 2))
    if out in ("00:00:00:00:00:00", "FF:FF:FF:FF:FF:FF"):
        raise ValueError(f"Invalid MAC: {out}")
    assert _MAC_RE.match(out)
    return out


# ---------------------------------------------------------------------------
# Data passed between pipeline stages
# ---------------------------------------------------------------------------
@dataclass
class BoardInfo:
    """What IDENTIFY learns about the board on the USB port."""
    port: str
    mac: str
    chip: str = "unknown"
    flash_size: str = "unknown"
    simulated: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


class DecisionKind(str, Enum):
    NEW_UNIT = "NEW_UNIT"
    UPGRADE = "UPGRADE"
    SKIP = "SKIP"
    BLOCKED_DOWNGRADE = "BLOCKED_DOWNGRADE"
    BLOCKED_INTEGRITY = "BLOCKED_INTEGRITY"


@dataclass
class Decision:
    """Result of the registry lookup (plan 4.3 decision table)."""
    kind: DecisionKind
    robot_number: Optional[int] = None
    flashed_version: Optional[str] = None
    target_version: Optional[str] = None
    reason: str = ""
    record: Optional[dict] = None   # existing robot row, if any


@dataclass
class BuildResult:
    ok: bool
    firmware_dir: str
    build_dir: str = ""
    app_bin: str = ""              # path to the application .bin
    artifact_sha256: str = ""
    size_bytes: int = 0
    partition_size_bytes: int = 0  # size of the app partition the image must fit in
    flash_files: list = field(default_factory=list)  # [(offset_str, path), ...] for esptool
    log: str = ""
    simulated: bool = False
    reason_code: str = ""          # e.g. COMPILE_ERROR when ok is False
    stamped: dict = field(default_factory=dict)  # {"version", "robot_number"} set by the orchestrator


class GateStatus(str, Enum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


@dataclass
class GateResult:
    name: str
    status: GateStatus
    reason_code: str = ""
    message: str = ""
    log: str = ""
    policy: bool = False   # True = a policy failure (human only), False = fixable by the debugger agent

    def to_dict(self) -> dict:
        d = asdict(self)
        d["status"] = self.status.value
        return d


@dataclass
class VerifyResult:
    ok: bool
    version: Optional[str] = None
    robot_number: Optional[int] = None
    mac: Optional[str] = None
    boot_log: str = ""
    reason_code: str = ""
    message: str = ""


def jsonable(obj: Any) -> Any:
    """Best-effort conversion to JSON-friendly types (for events / journal)."""
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if hasattr(obj, "__dataclass_fields__"):
        return {k: jsonable(v) for k, v in asdict(obj).items()}
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, dict):
        return {k: jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    return obj
