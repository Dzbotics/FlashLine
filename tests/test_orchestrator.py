"""State-machine tests: full runs with a simulated board and a fake builder."""
import hashlib
import shutil
import threading
from pathlib import Path

import pytest

from flashline.config import DEFAULTS, REPO_ROOT, Config, _merge
from flashline.flasher.simulated import SimulatedFlasher
from flashline.models import BuildResult
from flashline.orchestrator import Station
from flashline.tracker.local_csv import LocalCsvTracker


class FakeBuilder:
    """Instant 'build'. Set .fail = 'COMPILE_ERROR' to make the build fail."""
    mode = "simulated"

    def __init__(self):
        self.fail = ""
        self.stamped = None

    def stamp(self, firmware_dir, robot_number):
        self.stamped = robot_number
        return Path(firmware_dir) / "main" / "robot_id.h"

    def build(self, firmware_dir, log, build_dir=None):
        if self.fail:
            return BuildResult(ok=False, firmware_dir=str(firmware_dir), reason_code=self.fail,
                               log="main/main.c:10: error: expected ';'", simulated=True)
        data = f"fw-{self.stamped}".encode()
        return BuildResult(ok=True, firmware_dir=str(firmware_dir), artifact_sha256=hashlib.sha256(data).hexdigest(),
                           size_bytes=180_000, partition_size_bytes=0x100000, simulated=True)


@pytest.fixture
def station(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = Config(_merge(DEFAULTS, {
        "runtime_dir": str(tmp_path / "runtime"),
        "firmware": {"path": str(REPO_ROOT / "firmware_demo"),
                     "version_file": str(REPO_ROOT / "firmware_demo" / "version.txt")},
        "gates": {"host_test_command": []},
    }))
    tracker = LocalCsvTracker(tmp_path / "data", seed_dir=REPO_ROOT / "data_demo")
    st = Station(cfg, flasher=SimulatedFlasher(cfg, speed=0), builder=FakeBuilder(),
                 tracker=tracker, start_watcher=False)
    return st


def run(st, mac=None, flaky=False):
    port = st.simulate_plug(mac, flaky=flaky)
    snap = st.run_board(port)
    st.simulate_unplug()
    return snap


def row(st, number):
    return st.tracker.get_by_number(number)[0]


def test_new_unit_gets_next_number(station):
    max_before = max(int(r["robot_number"]) for r in station.tracker.list_robots())
    snap = run(station)
    assert snap["state"] == "DONE", snap["headline"]
    assert snap["robot_number"] == max_before + 1
    r = row(station, max_before + 1)
    assert r["firmware_version"] == station.target_version and r["status"] == "active"
    assert station.tracker.list_reservations() == []


def test_upgrade_reuses_number(station):
    snap = run(station, "DE:AD:BE:EF:00:04")   # robot #4 on 1.0.0
    assert snap["state"] == "DONE" and snap["robot_number"] == 4
    assert row(station, 4)["firmware_version"] == station.target_version
    assert station.tracker.list_events(robot_number=4)[-1]["result"] == "success"


def test_same_version_skips(station):
    snap = run(station, "DE:AD:BE:EF:00:01")
    assert snap["state"] == "SKIP"


def test_duplicate_mac_blocked(station):
    mac = row(station, 23)["mac"]
    snap = run(station, mac)
    assert snap["state"] == "BLOCKED" and snap["failure"]["category"] == "integrity"


def test_downgrade_blocked_by_default(station):
    mac = row(station, 26)["mac"]
    # Answer the prompt with "cancel" from another thread.
    def answer():
        import time
        for _ in range(100):
            p = station.snapshot().get("prompt")
            if p:
                station.respond(p["id"], "cancel")
                return
            time.sleep(0.02)
    threading.Thread(target=answer, daemon=True).start()
    snap = run(station, mac)
    assert snap["state"] == "BLOCKED"
    assert row(station, 26)["firmware_version"] == "1.3.0"


def test_flaky_flash_recovers_with_retry(station):
    snap = run(station, None, flaky=True)
    assert snap["state"] == "DONE"


def test_build_failure_without_api_key_escalates_and_releases(station):
    station.builder.fail = "COMPILE_ERROR"
    before = len(station.tracker.list_robots())
    snap = run(station)
    assert snap["state"] == "FAILED" and snap["failure"]["category"] == "build"
    assert "ANTHROPIC_API_KEY" in snap["failure"]["message"]
    assert len(station.tracker.list_robots()) == before          # no phantom robot
    assert station.tracker.list_reservations() == []             # number not burned


def test_crash_recovery_releases_reservation(station):
    station.tracker.reserve("02:00:00:00:00:99", "R-crashed", 900)
    station.journal.write("R-crashed", "FLASH", "enter")
    station._recover_after_crash()
    assert station.tracker.list_reservations() == []


def test_downgrade_override_flashes_and_is_logged(station):
    mac = row(station, 26)["mac"]
    def answer():
        import time
        for _ in range(200):
            p = station.snapshot().get("prompt")
            if p:
                station.respond(p["id"], "override")
                return
            time.sleep(0.02)
    threading.Thread(target=answer, daemon=True).start()
    snap = run(station, mac)
    assert snap["state"] == "DONE", snap["headline"]
    assert row(station, 26)["firmware_version"] == station.target_version
    assert station.tracker.list_events(robot_number=26)[-1]["reason_code"] == "DOWNGRADE_OVERRIDE"


def test_red_screen_stays_after_unplug_then_next_board_runs(station):
    station.builder.fail = "COMPILE_ERROR"
    port = station.simulate_plug(None)
    station.handle_event("connect", port)          # runs + settles (board still present)
    station.simulate_unplug()
    station.handle_event("remove", port)
    assert station.snapshot()["state"] == "IDLE"   # unplug after red -> idle
    # Board pulled out DURING the run: red screen must remain for the operator.
    port = station.simulate_plug(None)
    station.flasher.unplug()                        # gone before settle
    station.run_board(port)
    station._current_port = port
    station._settle_after_run()
    assert station.snapshot()["state"] == "FAILED"
    station.builder.fail = ""
    port2 = station.simulate_plug(None)
    station.handle_event("connect", port2)          # next board replaces the red screen
    assert station.snapshot()["state"] in ("WAIT_UNPLUG", "DONE")


def test_environmental_build_failure_skips_agent(station, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-used")
    station.builder.fail = "IDF_NOT_FOUND"
    snap = run(station)
    assert snap["state"] == "FAILED"
    assert snap["failure"]["category"] == "environmental"
    assert snap["agent"] is None
