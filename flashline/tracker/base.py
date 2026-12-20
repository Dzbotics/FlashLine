"""Tracker interface: the ONLY code that reads or writes robot records.

The station, dashboard and MCP server all go through a Tracker. To add a new
backend (Google Sheets, Firestore, a database...) subclass Tracker, implement
the abstract methods, and register it in flashline/tracker/__init__.py.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

# -----------------------------------------------------------------------------
# Required columns of the robots table. FlashLine needs these to work.
# You may ADD any number of extra columns to robots.csv (e.g. "batch",
# "colour", "customer"): they are preserved, shown on the dashboard and
# returned by the MCP tools. Do not remove or rename the columns below.
# -----------------------------------------------------------------------------
ROBOT_COLUMNS = [
    "robot_number",     # integer, unique
    "mac",              # AA:BB:CC:DD:EE:FF, unique
    "firmware_version", # semantic version currently on the robot
    "git_commit",       # commit the firmware was built from
    "artifact_sha256",  # hash of the flashed binary
    "status",           # active | failed_flash | retired | ...
    "first_flashed_at", # ISO-8601 timestamp
    "last_flashed_at",  # ISO-8601 timestamp
    "notes",
]

# Append-only history of every flash attempt (plan section 10).
EVENT_COLUMNS = [
    "run_id", "robot_number", "mac", "from_version", "to_version", "result",
    "reason_code", "git_commit", "artifact_sha256", "operator", "station_id", "timestamp",
]

RESERVATION_COLUMNS = ["robot_number", "mac", "run_id", "expires_at"]

AGENT_ATTEMPT_COLUMNS = [
    "run_id", "attempt", "diagnosis", "root_cause_category", "confidence",
    "patch_hash", "gate_result", "approved_by", "timestamp",
]


class Tracker(ABC):
    """Abstract robot registry."""

    # ---- reads ------------------------------------------------------------
    @abstractmethod
    def list_robots(self) -> list[dict]:
        """All robot rows (dicts with ROBOT_COLUMNS + any extra columns)."""

    def get_by_mac(self, mac: str) -> list[dict]:
        """All rows with this MAC (more than one = integrity problem)."""
        return [r for r in self.list_robots() if r.get("mac", "").upper() == mac.upper()]

    def get_by_number(self, robot_number: int) -> list[dict]:
        return [r for r in self.list_robots() if str(r.get("robot_number")) == str(robot_number)]

    @abstractmethod
    def list_events(self, robot_number: Optional[int] = None, mac: Optional[str] = None) -> list[dict]:
        """Flash history (append-only), oldest first."""

    @abstractmethod
    def list_reservations(self) -> list[dict]:
        """Active (non-expired) reservations."""

    @abstractmethod
    def list_agent_attempts(self, run_id: Optional[str] = None) -> list[dict]:
        ...

    def columns(self) -> list[str]:
        """Robot table columns in display order (required first, then extras)."""
        return list(ROBOT_COLUMNS)

    # ---- integrity --------------------------------------------------------
    def validate(self) -> list[dict]:
        """Check the registry on every read (plan section 8: hand-edited tracker).

        Returns a list of issues: {"type", "mac"?, "robot_number"?, "message"}.
        """
        issues: list[dict] = []
        by_mac: dict[str, list] = {}
        by_num: dict[str, list] = {}
        for r in self.list_robots():
            mac = (r.get("mac") or "").upper()
            num = str(r.get("robot_number") or "")
            if mac:
                by_mac.setdefault(mac, []).append(num)
            if num:
                by_num.setdefault(num, []).append(mac)
        for mac, nums in by_mac.items():
            if len(nums) > 1:
                issues.append({"type": "DUPLICATE_MAC", "mac": mac, "robot_numbers": nums,
                               "message": f"MAC {mac} is registered to robots {', '.join('#' + n for n in nums)}"})
        for num, macs in by_num.items():
            if len(macs) > 1:
                issues.append({"type": "DUPLICATE_NUMBER", "robot_number": num, "macs": macs,
                               "message": f"Robot #{num} is used by {len(macs)} different MACs"})
        return issues

    # ---- writes -----------------------------------------------------------
    @abstractmethod
    def reserve(self, mac: str, run_id: str, ttl_seconds: int) -> int:
        """Reserve the next robot number (max(robots, reservations) + 1) for this MAC.
        Re-reserving the same MAC returns its existing reservation."""

    @abstractmethod
    def release(self, run_id: str) -> None:
        """Release any reservation held by run_id (failed / aborted run)."""

    @abstractmethod
    def commit_flash(self, robot: dict, event: dict) -> None:
        """Atomically upsert the robot row (keyed by robot_number), append the
        flash event, and drop the run's reservation. Called only at RECORD."""

    @abstractmethod
    def append_event(self, event: dict) -> None:
        """Append a flash event without touching the robot row (failed runs)."""

    @abstractmethod
    def record_agent_attempt(self, attempt: dict) -> None:
        ...

    def set_status(self, robot_number: str = "", mac: str = "", status: str = "") -> dict:
        """Set the status of one robot row (e.g. "retired" / "active").

        The row is picked by robot_number and/or mac (every value given must
        match; at least one is required). Returns the updated row. Raises
        KeyError if no row matches. Flash history is never touched."""
        raise NotImplementedError

    def delete_robot(self, robot_number: str = "", mac: str = "") -> dict:
        """Remove one robot row. Same matching rules as set_status. Returns the
        removed row. Flash history (events) is kept as an audit trail."""
        raise NotImplementedError

    def expire_reservations(self) -> int:
        """Drop expired reservations. Returns how many were removed."""
        return 0
