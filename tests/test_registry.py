"""Tests for flashline/registry.py: the plan 4.3 decision table."""
import csv
import shutil
from pathlib import Path

import pytest

from flashline.models import DecisionKind
from flashline.registry import decide
from flashline.tracker.base import ROBOT_COLUMNS
from flashline.tracker.local_csv import LocalCsvTracker

REPO = Path(__file__).resolve().parent.parent
DEMO_ROBOTS = REPO / "data_demo" / "robots.csv"
TARGET = "1.2.0"


def write_robots(data_dir: Path, rows):
    data_dir.mkdir(parents=True, exist_ok=True)
    with open(data_dir / "robots.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=ROBOT_COLUMNS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            full = {c: "" for c in ROBOT_COLUMNS}
            full.update(r)
            w.writerow(full)


def row(n, mac, ver="1.2.0", status="active"):
    return {"robot_number": n, "mac": mac, "firmware_version": ver, "status": status}


KNOWN = "AA:00:00:00:00:01"


@pytest.fixture
def base(tmp_path):
    d = tmp_path / "data"
    write_robots(d, [row(1, KNOWN, "1.2.0")])
    return LocalCsvTracker(d)


def test_new_mac_is_new_unit(base):
    d = decide(base, "CC:00:00:00:00:09", TARGET)
    assert d.kind == DecisionKind.NEW_UNIT
    assert d.robot_number is None


def test_older_version_is_upgrade_with_same_number(tmp_path):
    d = tmp_path / "data"
    write_robots(d, [row(4, KNOWN, "1.1.0")])
    dec = decide(LocalCsvTracker(d), KNOWN.lower(), TARGET)
    assert dec.kind == DecisionKind.UPGRADE
    assert dec.robot_number == 4
    assert dec.flashed_version == "1.1.0"


def test_same_version_is_skip(base):
    dec = decide(base, KNOWN, TARGET)
    assert dec.kind == DecisionKind.SKIP
    assert dec.robot_number == 1


def test_newer_version_is_blocked_downgrade(tmp_path):
    d = tmp_path / "data"
    write_robots(d, [row(26, KNOWN, "1.3.0")])
    dec = decide(LocalCsvTracker(d), KNOWN, TARGET)
    assert dec.kind == DecisionKind.BLOCKED_DOWNGRADE
    assert dec.robot_number == 26


def test_duplicate_mac_is_blocked_integrity(tmp_path):
    d = tmp_path / "data"
    write_robots(d, [row(23, KNOWN, "1.2.0"), row(24, KNOWN, "1.2.0")])
    dec = decide(LocalCsvTracker(d), KNOWN, TARGET)
    assert dec.kind == DecisionKind.BLOCKED_INTEGRITY


def test_duplicate_robot_number_is_blocked_integrity(tmp_path):
    d = tmp_path / "data"
    write_robots(d, [row(5, KNOWN, "1.2.0"), row(5, "AA:00:00:00:00:02", "1.2.0")])
    dec = decide(LocalCsvTracker(d), KNOWN, TARGET)
    assert dec.kind == DecisionKind.BLOCKED_INTEGRITY


def test_failed_flash_at_same_version_is_upgrade(tmp_path):
    d = tmp_path / "data"
    write_robots(d, [row(19, KNOWN, "1.2.0", status="failed_flash")])
    dec = decide(LocalCsvTracker(d), KNOWN, TARGET)
    assert dec.kind == DecisionKind.UPGRADE
    assert dec.robot_number == 19


def test_unreadable_version_is_blocked_integrity(tmp_path):
    d = tmp_path / "data"
    write_robots(d, [row(6, KNOWN, "banana")])
    dec = decide(LocalCsvTracker(d), KNOWN, TARGET)
    assert dec.kind == DecisionKind.BLOCKED_INTEGRITY


def test_demo_dataset_awkward_cases(tmp_path):
    """Run decide() against the real data_demo/robots.csv (copied, never modified)."""
    data = tmp_path / "data"
    data.mkdir()
    shutil.copyfile(DEMO_ROBOTS, data / "robots.csv")
    t = LocalCsvTracker(data)

    def dec_for(number):
        r = t.get_by_number(number)[0]
        return decide(t, r["mac"], TARGET)

    # Failed previous flash (#19 on 1.1.0, status failed_flash) -> re-flash
    d19 = dec_for(19)
    assert d19.kind == DecisionKind.UPGRADE and d19.robot_number == 19

    # Beta robot on 1.3.0 -> downgrade blocked
    d26 = dec_for(26)
    assert d26.kind == DecisionKind.BLOCKED_DOWNGRADE and d26.robot_number == 26

    # Cloned MAC shared by #23 and #24 -> integrity block for both
    d23 = dec_for(23)
    d24 = dec_for(24)
    assert d23.kind == DecisionKind.BLOCKED_INTEGRITY
    assert d24.kind == DecisionKind.BLOCKED_INTEGRITY
    assert d23.target_version == TARGET

    # Outdated robots -> upgrade, reusing their number
    for n in (4, 11, 7, 15):
        d = dec_for(n)
        assert d.kind == DecisionKind.UPGRADE, n
        assert d.robot_number == n, n

    # Up-to-date robot -> skip
    d1 = dec_for(1)
    assert d1.kind == DecisionKind.SKIP and d1.robot_number == 1
    assert d1.target_version == TARGET
