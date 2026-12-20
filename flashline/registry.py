"""Registry lookup: the decision table from plan section 4.3.

Pure function of (tracker contents, MAC, firmware version). No side effects.
"""
from __future__ import annotations

from .models import Decision, DecisionKind
from .tracker.base import Tracker
from .versioning import Version


def decide(tracker: Tracker, mac: str, target_version: str) -> Decision:
    mac = mac.upper()
    target = Version(target_version)

    # 1. Integrity first: the registry is validated on every read. If this MAC
    #    (or the robot number it maps to) is involved in a conflict, block.
    rows = tracker.get_by_mac(mac)
    for issue in tracker.validate():
        if issue.get("mac") == mac or (issue["type"] == "DUPLICATE_NUMBER" and mac in issue.get("macs", [])):
            return Decision(DecisionKind.BLOCKED_INTEGRITY, reason=issue["message"],
                            target_version=target_version, record=rows[0] if rows else None)

    # 2. Unknown MAC -> new unit (number is reserved later by the orchestrator).
    if not rows:
        return Decision(DecisionKind.NEW_UNIT, target_version=target_version,
                        reason="MAC not in registry: new unit")

    row = rows[0]
    number = int(row["robot_number"])
    if (row.get("status") or "").lower() == "retired":
        return Decision(DecisionKind.BLOCKED_INTEGRITY, robot_number=number, record=row,
                        target_version=target_version, flashed_version=row.get("firmware_version"),
                        reason=f"Robot #{number} is marked retired in the tracker")
    flashed = (row.get("firmware_version") or "").strip()
    if not flashed:
        return Decision(DecisionKind.UPGRADE, robot_number=number, target_version=target_version,
                        flashed_version=None, record=row,
                        reason="Known robot with no recorded firmware: flashing")
    try:
        current = Version(flashed)
    except ValueError:
        return Decision(DecisionKind.BLOCKED_INTEGRITY, robot_number=number, record=row,
                        flashed_version=flashed, target_version=target_version,
                        reason=f"Robot #{number} has an unreadable version {flashed!r} in the tracker")

    if target > current:
        kind, reason = DecisionKind.UPGRADE, f"Upgrade v{current} -> v{target}"
    elif target == current:
        # A previous failed flash leaves status=failed_flash: re-flash it.
        if (row.get("status") or "").lower() in ("failed_flash", "suspect"):
            kind, reason = DecisionKind.UPGRADE, f"Previous flash {row['status']}: re-flashing v{target}"
        else:
            kind, reason = DecisionKind.SKIP, f"Already on v{current}"
    else:
        kind, reason = DecisionKind.BLOCKED_DOWNGRADE, (
            f"Robot has v{current}, station builds v{target}: downgrade needs an override")
    return Decision(kind, robot_number=number, flashed_version=flashed,
                    target_version=target_version, reason=reason, record=row)
