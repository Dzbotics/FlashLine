"""Tests for flashline/tracker/local_csv.py (LocalCsvTracker) using tmp_path only."""
import csv
from datetime import datetime, timedelta, timezone

import pytest

from flashline.tracker.base import ROBOT_COLUMNS, EVENT_COLUMNS
from flashline.tracker.local_csv import LocalCsvTracker, iso

ROBOTS_HEADER = ROBOT_COLUMNS + ["batch"]


def write_csv(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=header, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in header})


def robot(n, mac, ver="1.2.0", status="active", **extra):
    row = {"robot_number": n, "mac": mac, "firmware_version": ver, "git_commit": "decafe2",
           "artifact_sha256": "ab" * 32, "status": status, "first_flashed_at": "2026-09-01T08:00:00Z",
           "last_flashed_at": "2026-09-01T08:00:00Z", "notes": ""}
    row.update(extra)
    return row


def event(run_id, n, mac, result="success", to="1.2.0"):
    return {"run_id": run_id, "robot_number": n, "mac": mac, "from_version": "", "to_version": to,
            "result": result, "reason_code": "", "git_commit": "decafe2", "artifact_sha256": "ab" * 32,
            "operator": "tester", "station_id": "STATION-TEST", "timestamp": "2026-09-01T08:00:00Z"}


def read_rows(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "data"
    write_csv(d / "robots.csv", ROBOTS_HEADER, [
        robot(1, "AA:00:00:00:00:01"),
        robot(2, "AA:00:00:00:00:02"),
        robot(3, "AA:00:00:00:00:03", ver="1.1.0", batch="DEMO-A"),
    ])
    return d


# ---------------------------------------------------------------- setup / seeding
def test_seeding_copies_seed_dir(tmp_path):
    seed = tmp_path / "seed"
    write_csv(seed / "robots.csv", ROBOTS_HEADER, [robot(7, "BB:00:00:00:00:07")])
    t = LocalCsvTracker(tmp_path / "runtime", seed_dir=seed)
    assert [r["robot_number"] for r in t.list_robots()] == ["7"]
    assert (tmp_path / "runtime" / "robots.csv").exists()


def test_seed_not_applied_when_data_exists(data_dir, tmp_path):
    seed = tmp_path / "seed"
    write_csv(seed / "robots.csv", ROBOTS_HEADER, [robot(99, "BB:00:00:00:00:99")])
    t = LocalCsvTracker(data_dir, seed_dir=seed)
    assert [r["robot_number"] for r in t.list_robots()] == ["1", "2", "3"]


# ---------------------------------------------------------------- reads
def test_list_robots_sorted_numerically(tmp_path):
    d = tmp_path / "data"
    write_csv(d / "robots.csv", ROBOTS_HEADER,
              [robot(10, "AA:00:00:00:00:10"), robot(2, "AA:00:00:00:00:02"), robot(1, "AA:00:00:00:00:01")])
    t = LocalCsvTracker(d)
    assert [r["robot_number"] for r in t.list_robots()] == ["1", "2", "10"]


def test_extra_columns_config_default_applied(data_dir):
    t = LocalCsvTracker(data_dir, extra_columns={"colour": "white"})
    rows = {r["robot_number"]: r for r in t.list_robots()}
    assert rows["1"]["colour"] == "white"        # missing in the file -> config default
    assert rows["3"]["batch"] == "DEMO-A"        # value from the file is kept


def test_columns_include_extra_from_file(data_dir):
    t = LocalCsvTracker(data_dir)
    cols = t.columns()
    assert cols[:len(ROBOT_COLUMNS)] == ROBOT_COLUMNS
    assert "batch" in cols


# ---------------------------------------------------------------- reservations
def test_reserve_gives_max_plus_one(data_dir):
    t = LocalCsvTracker(data_dir)
    assert t.reserve("CC:00:00:00:00:01", "R1", 900) == 4


def test_reserve_on_empty_registry_starts_at_one(tmp_path):
    t = LocalCsvTracker(tmp_path / "empty")
    assert t.reserve("CC:00:00:00:00:01", "R1", 900) == 1


def test_reserve_considers_active_reservations(data_dir):
    t = LocalCsvTracker(data_dir)
    first = t.reserve("CC:00:00:00:00:01", "R1", 900)
    second = t.reserve("CC:00:00:00:00:02", "R2", 900)
    assert (first, second) == (4, 5)


def test_re_reserving_same_mac_returns_same_number(data_dir):
    t = LocalCsvTracker(data_dir)
    n1 = t.reserve("CC:00:00:00:00:01", "R1", 900)
    n2 = t.reserve("cc:00:00:00:00:01", "R2", 900)  # same board, different case
    assert n1 == n2 == 4
    assert len(t.list_reservations()) == 1
    assert t.list_reservations()[0]["run_id"] == "R2"


def test_release_frees_number(data_dir):
    t = LocalCsvTracker(data_dir)
    assert t.reserve("CC:00:00:00:00:01", "R1", 900) == 4
    t.release("R1")
    assert t.list_reservations() == []
    assert t.reserve("CC:00:00:00:00:02", "R2", 900) == 4


def test_expired_reservations_are_ignored(data_dir):
    past = iso(datetime.now(timezone.utc) - timedelta(hours=1))
    write_csv(data_dir / "reservations.csv", ["robot_number", "mac", "run_id", "expires_at"],
              [{"robot_number": 9, "mac": "CC:00:00:00:00:09", "run_id": "OLD", "expires_at": past}])
    t = LocalCsvTracker(data_dir)
    assert t.list_reservations() == []
    # The expired hold on #9 must not push the next number up.
    assert t.reserve("CC:00:00:00:00:01", "R1", 900) == 4


# ---------------------------------------------------------------- writes
def test_commit_flash_new_robot_appends_and_drops_reservation(data_dir):
    t = LocalCsvTracker(data_dir)
    n = t.reserve("CC:00:00:00:00:01", "R1", 900)
    t.commit_flash(robot(n, "CC:00:00:00:00:01"), event("R1", n, "CC:00:00:00:00:01"))
    assert len(t.list_robots()) == 4
    assert t.list_reservations() == []
    assert len(t.list_events(robot_number=n)) == 1


def test_commit_flash_upserts_existing_robot_without_duplicates(data_dir):
    t = LocalCsvTracker(data_dir)
    t.commit_flash(robot(1, "AA:00:00:00:00:01", ver="1.2.0"), event("R9", 1, "AA:00:00:00:00:01"))
    rows = t.list_robots()
    assert len(rows) == 3
    assert [r["firmware_version"] for r in rows if r["robot_number"] == "1"] == ["1.2.0"]
    assert len(t.list_events(robot_number=1)) == 1


def test_commit_flash_preserves_extra_columns(data_dir):
    t = LocalCsvTracker(data_dir)
    # Robot dict has no "batch" key: the hand-filled value must survive the write.
    t.commit_flash(robot(3, "AA:00:00:00:00:03", ver="1.2.0"), event("R9", 3, "AA:00:00:00:00:03"))
    row = [r for r in t.list_robots() if r["robot_number"] == "3"][0]
    assert row["batch"] == "DEMO-A"
    assert row["firmware_version"] == "1.2.0"
    assert "batch" in read_rows(data_dir / "robots.csv")[0]


def test_append_event(data_dir):
    t = LocalCsvTracker(data_dir)
    t.append_event(event("RFAIL", 2, "AA:00:00:00:00:02", result="failed", to="1.2.0"))
    evs = t.list_events(robot_number=2)
    assert len(evs) == 1 and evs[0]["result"] == "failed"
    # append_event must not touch the robot row
    assert [r["firmware_version"] for r in t.list_robots() if r["robot_number"] == "2"] == ["1.2.0"]


def test_record_agent_attempt(data_dir):
    t = LocalCsvTracker(data_dir)
    t.record_agent_attempt({"run_id": "R5", "attempt": 1, "diagnosis": "missing include",
                            "root_cause_category": "build", "confidence": "high", "patch_hash": "abc",
                            "gate_result": "pass", "approved_by": "", "timestamp": "2026-09-01T08:00:00Z"})
    assert len(t.list_agent_attempts("R5")) == 1
    assert t.list_agent_attempts("OTHER") == []


# ---------------------------------------------------------------- integrity
def test_validate_clean_registry(data_dir):
    assert LocalCsvTracker(data_dir).validate() == []


def test_validate_finds_duplicate_mac(tmp_path):
    d = tmp_path / "data"
    write_csv(d / "robots.csv", ROBOTS_HEADER, [
        robot(1, "AA:00:00:00:00:01"),
        robot(2, "AA:00:00:00:00:01"),
    ])
    issues = LocalCsvTracker(d).validate()
    assert [i["type"] for i in issues] == ["DUPLICATE_MAC"]
    assert issues[0]["mac"] == "AA:00:00:00:00:01"


def test_validate_finds_duplicate_number(tmp_path):
    d = tmp_path / "data"
    write_csv(d / "robots.csv", ROBOTS_HEADER, [
        robot(5, "AA:00:00:00:00:01"),
        robot(5, "AA:00:00:00:00:02"),
    ])
    issues = LocalCsvTracker(d).validate()
    assert [i["type"] for i in issues] == ["DUPLICATE_NUMBER"]
    assert issues[0]["robot_number"] == "5"
