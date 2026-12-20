"""Retire / reactivate / delete robots: tracker methods + dashboard endpoints."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from flashline.models import DecisionKind
from flashline.registry import decide
from flashline.tracker.local_csv import LocalCsvTracker
from flashline.ui.server import create_app
from tests.test_registry import row, write_robots

MAC1, MAC2 = "AA:00:00:00:00:01", "AA:00:00:00:00:02"


@pytest.fixture
def tracker(tmp_path):
    d = tmp_path / "data"
    write_robots(d, [row(1, MAC1), row(2, MAC2)])
    return LocalCsvTracker(d)


class FakeBus:
    def __init__(self):
        self.events = []

    def publish(self, kind, data):
        self.events.append(kind)


def make_station(tracker, busy=False, auth=False):
    return SimpleNamespace(tracker=tracker, busy=busy, auth_required=auth, operator="Dana",
                           cfg={"station_id": "st-1"}, bus=FakeBus(), logs=[],
                           target_version="1.2.0", _log=lambda *a: None)


# ------------------------------------------------------------------ tracker
def test_set_status_retires_and_blocks_flashing(tracker):
    tracker.set_status("1", "", "retired")
    assert tracker.get_by_number(1)[0]["status"] == "retired"
    assert tracker.get_by_number(2)[0]["status"] == "active"
    assert decide(tracker, MAC1, "1.2.0").kind == DecisionKind.BLOCKED_INTEGRITY
    tracker.set_status("1", MAC1, "active")
    assert decide(tracker, MAC1, "1.2.0").kind == DecisionKind.SKIP


def test_delete_removes_only_that_robot(tracker):
    removed = tracker.delete_robot("1", MAC1)
    assert removed["mac"] == MAC1
    assert [r["robot_number"] for r in tracker.list_robots()] == ["2"]
    assert decide(tracker, MAC1, "1.2.0").kind == DecisionKind.NEW_UNIT


def test_mac_disambiguates_duplicate_numbers(tmp_path):
    d = tmp_path / "data"
    write_robots(d, [row(5, MAC1), row(5, MAC2)])
    t = LocalCsvTracker(d)
    t.delete_robot("5", MAC2)
    assert [r["mac"] for r in t.list_robots()] == [MAC1]


def test_no_match_and_empty_reference_never_touch_anything(tracker):
    with pytest.raises(KeyError):
        tracker.delete_robot("99", "")
    with pytest.raises(KeyError):
        tracker.set_status("", "", "retired")   # must not match every row
    with pytest.raises(KeyError):
        tracker.delete_robot("", "")
    assert len(tracker.list_robots()) == 2


# ---------------------------------------------------------------------- api
def test_api_retire_audits_and_notifies(tracker):
    st = make_station(tracker)
    c = TestClient(create_app(st))
    r = c.post("/api/robots/retire", json={"robot_number": "1", "mac": MAC1})
    assert r.status_code == 200
    assert tracker.get_by_number(1)[0]["status"] == "retired"
    ev = tracker.list_events(robot_number=1)[-1]
    assert ev["result"] == "retired" and ev["operator"] == "Dana"
    assert "tracker" in st.bus.events
    c.post("/api/robots/retire", json={"robot_number": "1", "retired": False})
    assert tracker.get_by_number(1)[0]["status"] == "active"


def test_api_delete_keeps_history(tracker):
    c = TestClient(create_app(make_station(tracker)))
    assert c.post("/api/robots/delete", json={"robot_number": "2", "mac": MAC2}).status_code == 200
    assert tracker.get_by_number(2) == []
    assert tracker.list_events(robot_number=2)[-1]["result"] == "deleted"
    assert c.post("/api/robots/delete", json={"robot_number": "2"}).status_code == 404


def test_api_refuses_while_busy_and_without_target(tracker):
    c = TestClient(create_app(make_station(tracker, busy=True)))
    assert c.post("/api/robots/delete", json={"robot_number": "1"}).status_code == 409
    assert len(tracker.list_robots()) == 2
    c = TestClient(create_app(make_station(tracker)))
    assert c.post("/api/robots/delete", json={}).status_code == 400
    assert len(tracker.list_robots()) == 2
