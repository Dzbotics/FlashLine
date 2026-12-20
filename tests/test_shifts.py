"""Operator login, shift tracking, the shift report and the HTTP layer around them."""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from flashline.config import DEFAULTS, REPO_ROOT, Config, _merge
from flashline.flasher.simulated import SimulatedFlasher
from flashline.orchestrator import Station
from flashline.shifts import AuthError, OperatorStore, ShiftManager
from flashline.tracker.local_csv import LocalCsvTracker
from flashline.ui.server import create_app
from test_orchestrator import FakeBuilder


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def shifts(tmp_path, clock):
    m = ShiftManager(tmp_path / "auth", "ST-1", idle_timeout_minutes=30, clock=clock)
    m.store.add("Sam", "1234", "operator")
    m.store.add("Boss", "9999", "supervisor")
    return m


# ------------------------------------------------------------------ accounts
def test_pin_rules_and_duplicates(tmp_path):
    store = OperatorStore(tmp_path)
    for bad in ("", "12", "abcd", "123456789"):
        with pytest.raises(AuthError):
            store.add("Sam", bad)
    store.add("Sam", "1234")
    with pytest.raises(AuthError):
        store.add("sam", "5678")                      # names are unique, case-insensitive
    assert "1234" not in (tmp_path / "operators.json").read_text()   # only a hash is stored


def test_wrong_pin_and_lockout(tmp_path, clock):
    store = OperatorStore(tmp_path, clock)
    store.add("Sam", "1234")
    assert store.verify("sam", "1234")["name"] == "Sam"
    for _ in range(5):
        with pytest.raises(AuthError) as e:
            store.verify("Sam", "0000")
        assert e.value.status == 401
    with pytest.raises(AuthError) as e:               # locked now, even with the right PIN
        store.verify("Sam", "1234")
    assert e.value.status == 429
    clock.advance(61)
    assert store.verify("Sam", "1234")


def test_disabled_operator_cannot_login_and_last_supervisor_is_protected(tmp_path):
    store = OperatorStore(tmp_path)
    store.add("Boss", "9999", "supervisor")
    store.add("Sam", "1234")
    store.set_active("Sam", False)
    with pytest.raises(AuthError):
        store.verify("Sam", "1234")
    with pytest.raises(AuthError):
        store.set_active("Boss", False)
    assert store.active_names() == ["Boss"]


# -------------------------------------------------------------------- shifts
def test_shift_hours_and_output_per_hour(shifts, clock):
    shifts.login("Sam", "1234")
    for _ in range(10):
        clock.advance(300)
        shifts.record_run("success")
    shifts.record_run("failed")
    shifts.record_run("skipped")
    clock.advance(600)                                # 60 min in total
    info = shifts.current_info()
    assert (info["ok"], info["failed"], info["skipped"]) == (10, 1, 1)
    assert info["per_hour"] == 10.0
    shifts.logout()

    start = clock.t - 86400
    rep = shifts.report(start, clock.t + 86400)
    assert len(rep["shifts"]) == 1
    s = rep["shifts"][0]
    assert s["hours"] == 1.0 and s["ok"] == 10 and s["per_hour"] == 10.0 and not s["open"]
    assert rep["operators"][0]["operator"] == "Sam" and rep["operators"][0]["per_hour"] == 10.0


def test_no_rate_in_first_minutes(shifts, clock):
    shifts.login("Sam", "1234")
    shifts.record_run("success")
    clock.advance(60)
    assert shifts.current_info()["per_hour"] is None


def test_idle_timeout_ends_shift_at_last_activity(shifts, clock):
    shifts.login("Sam", "1234")
    clock.advance(600)
    shifts.record_run("success")                      # last activity at +10 min
    clock.advance(31 * 60)
    assert shifts.tick() == "Sam"
    assert shifts.current is None
    s = shifts.shifts()[0]
    assert s["end_reason"] == "idle timeout" and s["hours"] == pytest.approx(0.17, abs=0.01)


def test_touch_keeps_shift_alive(shifts, clock):
    shifts.login("Sam", "1234")
    for _ in range(5):
        clock.advance(20 * 60)
        shifts.touch()
        assert shifts.tick() is None
    assert shifts.current is not None


def test_other_operator_login_ends_previous_shift(shifts, clock):
    t1, _, _ = shifts.login("Sam", "1234")
    clock.advance(1800)
    t2, _, ended = shifts.login("Boss", "9999")
    assert ended == "Sam" and not shifts.valid(t1) and shifts.valid(t2)
    assert {s["operator"]: s["end_reason"] for s in shifts.shifts()}["Sam"] == "replaced by Boss"


def test_same_operator_relogin_keeps_the_shift(shifts, clock):
    t1, _, _ = shifts.login("Sam", "1234")
    shifts.record_run("success")
    t2, _, ended = shifts.login("Sam", "1234")
    assert ended is None and t1 != t2 and not shifts.valid(t1) and shifts.valid(t2)
    assert shifts.current_info()["ok"] == 1 and len(shifts.shifts()) == 1


def test_crash_recovery_closes_open_shift_at_last_heartbeat(tmp_path, clock):
    m = ShiftManager(tmp_path / "auth", "ST-1", clock=clock)
    m.store.add("Sam", "1234")
    m.login("Sam", "1234")
    clock.advance(1200)
    m.tick()                                          # heartbeat at +20 min
    clock.advance(3 * 3600)                           # ... then the power is cut
    m2 = ShiftManager(tmp_path / "auth", "ST-1", clock=clock)
    s = m2.shifts()[0]
    assert not s["open"] and s["end_reason"] == "station restarted" and s["hours"] == pytest.approx(0.33, abs=0.01)


def test_report_filters_by_operator_and_date(shifts, clock):
    shifts.login("Sam", "1234")
    shifts.record_run("success")
    shifts.logout()
    clock.advance(2 * 86400)
    shifts.login("Boss", "9999")
    shifts.record_run("success")
    shifts.logout()
    everything = shifts.report(0, float("inf"))
    assert [o["operator"] for o in everything["operators"]] == ["Boss", "Sam"]
    assert [s["operator"] for s in shifts.report(0, float("inf"), "sam")["shifts"]] == ["Sam"]
    assert [s["operator"] for s in shifts.report(clock.t - 3600, float("inf"))["shifts"]] == ["Boss"]
    assert shifts.shifts_csv(everything["shifts"]).splitlines()[0].startswith("operator,station,started_at")


# ------------------------------------------------- station + HTTP integration
@pytest.fixture
def station(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = Config(_merge(DEFAULTS, {
        "runtime_dir": str(tmp_path / "runtime"),
        "auth": {"required": True},
        "firmware": {"path": str(REPO_ROOT / "firmware_demo"),
                     "version_file": str(REPO_ROOT / "firmware_demo" / "version.txt")},
        "gates": {"host_test_command": []},
    }))
    tracker = LocalCsvTracker(tmp_path / "data", seed_dir=REPO_ROOT / "data_demo")
    return Station(cfg, flasher=SimulatedFlasher(cfg, speed=0), builder=FakeBuilder(),
                   tracker=tracker, start_watcher=False)


def test_runs_are_attributed_and_counted_per_operator(station):
    station.shifts.store.add("Sam", "1234")
    station.login("Sam", "1234")
    port = station.simulate_plug()
    snap = station.run_board(port)
    station.simulate_unplug()
    assert snap["state"] == "DONE" and snap["operator"] == "Sam"
    assert station.tracker.list_events()[-1]["operator"] == "Sam"
    assert snap["auth"]["shift"]["ok"] == 1
    # a board that is already current is a "skipped", not an "ok"
    port = station.simulate_plug(station.tracker.list_robots()[0]["mac"])
    station.run_board(port)
    assert station.snapshot()["auth"]["shift"]["skipped"] == 1


def test_board_waits_for_login_then_starts(station):
    station.shifts.store.add("Sam", "1234")
    port = station.simulate_plug()
    station.handle_event("connect", port)             # nobody logged in: must not run
    snap = station.snapshot()
    assert snap["headline"] == "Log in to start" and snap["run_id"] is None
    station.login("Sam", "1234")
    kind, queued_port = station._inbox.get_nowait()   # login re-queued the waiting board
    assert (kind, queued_port) == ("connect", port)
    station.handle_event(kind, queued_port)
    assert station.snapshot()["state"] in ("WAIT_UNPLUG", "DONE")
    assert station.tracker.list_events()[-1]["operator"] == "Sam"


def test_logout_blocked_while_board_runs(station):
    station.shifts.store.add("Sam", "1234")
    station.login("Sam", "1234")
    station._snap["state"] = "FLASH"
    with pytest.raises(AuthError) as e:
        station.logout()
    assert e.value.status == 409
    station._snap["state"] = "IDLE"
    assert station.logout() and station.operator == ""


@pytest.fixture
def client(station):
    return TestClient(create_app(station))


def test_http_commands_need_login_and_cookie_works(client, station):
    assert client.post("/api/stop").status_code == 401
    assert client.post("/api/sim/plug", json={}).status_code == 401
    status = client.get("/api/auth/status").json()
    assert status["required"] and status["setup_needed"] and not status["logged_in"]

    assert client.post("/api/auth/setup", json={"name": "Boss", "pin": "9999"}).status_code == 200
    assert client.post("/api/auth/setup", json={"name": "X", "pin": "1111"}).status_code == 409
    assert client.post("/api/stop").status_code == 200
    me = client.get("/api/auth/status").json()
    assert me["logged_in"] and me["operator"] == "Boss" and me["role"] == "supervisor"

    assert client.post("/api/auth/logout").status_code == 200
    assert client.post("/api/stop").status_code == 401
    assert client.post("/api/auth/login", json={"name": "Boss", "pin": "0000"}).status_code == 401
    assert client.post("/api/auth/login", json={"name": "Boss", "pin": "9999"}).status_code == 200


def test_http_other_browser_without_cookie_is_refused(client, station):
    client.post("/api/auth/setup", json={"name": "Boss", "pin": "9999"})
    other = TestClient(create_app(station))           # a second browser: no cookie
    assert other.post("/api/stop").status_code == 401
    assert other.get("/api/auth/status").json()["logged_in"] is False


def test_http_supervisor_vs_operator_permissions(client, station):
    client.post("/api/auth/setup", json={"name": "Boss", "pin": "9999"})
    assert client.post("/api/operators", json={"name": "Sam", "pin": "1234"}).status_code == 200
    assert client.post("/api/operators", json={"name": "Sam", "pin": "1234"}).status_code == 409
    assert {o["name"] for o in client.get("/api/operators").json()["operators"]} == {"Boss", "Sam"}

    client.post("/api/auth/logout")
    assert client.post("/api/auth/login", json={"name": "Sam", "pin": "1234"}).status_code == 200
    assert client.get("/api/operators").status_code == 403
    assert client.post("/api/operators", json={"name": "Eve", "pin": "1111"}).status_code == 403


def test_http_report_scopes_operator_to_own_shifts(client, station):
    client.post("/api/auth/setup", json={"name": "Boss", "pin": "9999"})
    client.post("/api/operators", json={"name": "Sam", "pin": "1234"})
    client.post("/api/auth/logout")                   # Boss had a (tiny) shift
    client.post("/api/auth/login", json={"name": "Sam", "pin": "1234"})
    today = datetime.now().strftime("%Y-%m-%d")
    mine = client.get("/api/report", params={"date_from": today, "date_to": today}).json()
    assert [o["operator"] for o in mine["operators"]] == ["Sam"]

    client.post("/api/auth/logout")
    client.post("/api/auth/login", json={"name": "Boss", "pin": "9999"})
    everyone = client.get("/api/report", params={"date_from": today, "date_to": today}).json()
    assert {o["operator"] for o in everyone["operators"]} == {"Boss", "Sam"}
    csv_resp = client.get("/api/report.csv")
    assert csv_resp.status_code == 200 and "attachment" in csv_resp.headers["content-disposition"]
    assert client.get("/api/report", params={"date_from": "nonsense"}).status_code == 400


def test_login_disabled_keeps_old_behaviour(tmp_path):
    cfg = Config(_merge(DEFAULTS, {"runtime_dir": str(tmp_path / "rt"),
                                   "firmware": {"path": str(REPO_ROOT / "firmware_demo"),
                                                "version_file": str(REPO_ROOT / "firmware_demo" / "version.txt")}}))
    st = Station(cfg, flasher=SimulatedFlasher(cfg, speed=0), builder=FakeBuilder(),
                 tracker=LocalCsvTracker(tmp_path / "d", seed_dir=REPO_ROOT / "data_demo"), start_watcher=False)
    c = TestClient(create_app(st))
    assert st.operator == cfg["operator"]
    assert c.post("/api/stop").status_code == 200
    assert c.post("/api/operator", json={"name": "Alex"}).status_code == 200 and st.operator == "Alex"
    assert c.get("/api/report").status_code == 400
