"""Station orchestrator: the state machine from plan section 3.

This is the ONLY place where decisions happen. Agents propose, the pipeline decides:
  * the debugger agent only ever returns a diagnosis + patch; this file validates
    the patch, applies it in a sandbox, re-runs the SAME gates and (in production)
    asks a human before anything patched reaches a board;
  * the agent never sees the flasher or the tracker.

Threads:
  watcher thread  -> pushes ("connect"/"remove", port) onto self._inbox
  station thread  -> pops the inbox and runs one board at a time (run_board)
  UI thread       -> reads snapshot(), calls respond()/simulate_plug()
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import queue
import re
import secrets
import shutil
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import diffcheck
from .config import Config
from .events import EventBus
from .flasher.base import Flasher, make_flasher
from .gates import GateContext, first_failure, run_gates
from .models import (BoardInfo, BuildResult, Category, DecisionKind, FlashLineError, GateStatus,
                     State, TrackerUnavailable, jsonable, normalize_mac)
from .registry import decide
from .shifts import AuthError, ShiftManager
from .tracker import make_tracker
from .tracker.base import Tracker
from .versioning import read_version_file

# Build failures caused by the environment, not the code. Never sent to the agent.
ENVIRONMENTAL_BUILD_CODES = {"IDF_NOT_FOUND", "BUILD_TIMEOUT", "ARTIFACT_MISSING"}

STEPS = ["Detect", "Identify", "Lookup", "Prepare", "Build", "Gates", "Flash", "Verify", "Record"]

# Colour shown on the dashboard for each state.
COLORS = {
    State.IDLE: "idle", State.WAIT_UNPLUG: "idle", State.DONE: "green", State.SKIP: "green",
    State.FAILED: "red", State.BLOCKED: "red", State.AWAITING_OPERATOR: "amber",
}

# Verify failures that mean "the board is not running the new firmware yet" and can be
# fixed by resetting it (as opposed to a panic, boot loop or wrong identity).
RESETTABLE_VERIFY_CODES = {"VERIFY_TIMEOUT", "VERIFY_IN_DOWNLOAD_MODE", "VERIFY_NO_PORT"}
MANUAL_RESET_ATTEMPTS = 3

# Plain-language guidance per failure category (plan section 7, red screen).
GUIDANCE = {
    Category.ENVIRONMENTAL: "Check the USB cable and port, then plug the board in again.",
    Category.BUILD: "Firmware does not build. A developer needs to look at it.",
    Category.GATE: "Firmware failed a production check. A developer needs to look at it.",
    Category.FLASH: "Flashing failed. Re-seat the cable or try another board.",
    Category.INTEGRITY: "Registry conflict. Do not reuse this board. Call a supervisor.",
    Category.TRACKER: "Tracker unavailable. Result is queued; call a supervisor if this persists.",
}

STOPPED_CODE = "STOPPED_BY_OPERATOR"
STOPPED_GUIDANCE = ("Process stopped by the operator. If it stopped while flashing, the board may be "
                    "half-written: plug it in again to re-flash it.")

# States in which no run is in progress (nothing for the STOP button to stop).
RESTING_STATES = {State.IDLE.value, State.WAIT_UNPLUG.value, State.DONE.value, State.SKIP.value,
                  State.FAILED.value, State.BLOCKED.value}
# A board is sitting on the screen after its run; unplugging it returns the station to IDLE.
FINISHED_STATES = {State.WAIT_UNPLUG.value, State.DONE.value, State.SKIP.value,
                   State.FAILED.value, State.BLOCKED.value}
UNPLUG_CONFIRM_S = 1.5    # port must stay missing this long before we call it "unplugged"


def utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id() -> str:
    # Monotonic-ish, sortable, unique (plan section 8: clock skew -> run id + wall clock).
    return datetime.now(timezone.utc).strftime("R%Y%m%d-%H%M%S-") + secrets.token_hex(2)


# ---------------------------------------------------------------------------
# Run journal: one JSON-lines file per run. Lets us recover after a crash and
# reconstructs every run for the audit log.
# ---------------------------------------------------------------------------
class Journal:
    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)

    def write(self, run_id: str, state: str, event: str, data: Optional[dict] = None) -> None:
        line = {"ts": utc_iso(), "state": state, "event": event, "data": jsonable(data or {})}
        with open(self.folder / f"{run_id}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")

    def unfinished_runs(self) -> list[str]:
        out = []
        for f in self.folder.glob("R*.jsonl"):
            lines = f.read_text(encoding="utf-8").strip().splitlines()
            try:
                last = json.loads(lines[-1]) if lines else {}
            except json.JSONDecodeError:
                last = {}
            if last.get("event") != "run_end":
                out.append(f.stem)
        return out


# ---------------------------------------------------------------------------
# Local append-only queue for tracker writes that failed (plan 6.4).
# ---------------------------------------------------------------------------
class PendingQueue:
    def __init__(self, path: Path):
        self.path = path

    def items(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text(encoding="utf-8").splitlines() if l.strip()]

    def push(self, item: dict) -> None:
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(item) + "\n")

    def replay(self, tracker: Tracker) -> int:
        items = self.items()
        done = 0
        for it in items:
            try:
                tracker.commit_flash(it["robot"], it["event"])
                done += 1
            except TrackerUnavailable:
                break
        rest = items[done:]
        self.path.write_text("".join(json.dumps(i) + "\n" for i in rest), encoding="utf-8")
        return done

    def __len__(self):
        return len(self.items())


class Station:
    def __init__(self, cfg: Config, flasher: Optional[Flasher] = None, builder=None,
                 tracker: Optional[Tracker] = None, start_watcher: bool = True):
        self.cfg = cfg
        self.bus = EventBus()
        self.tracker = tracker or make_tracker(cfg)
        self.flasher = flasher or make_flasher(cfg)
        if builder is None:
            from .builder import Builder
            builder = Builder(cfg)
        self.builder = builder
        self.firmware_dir = cfg.firmware_dir
        self.target_version = read_version_file(cfg.path(cfg["firmware"]["version_file"]))
        # Operator login: when auth.required, nobody can run boards until someone logs in,
        # and self.operator is whoever is on shift. Otherwise it is the fixed name from the config.
        auth_cfg = cfg.get("auth") or {}
        self.auth_required = bool(auth_cfg.get("required"))
        self.shifts = ShiftManager(cfg.auth_dir, cfg.get("station_id", ""),
                                   auth_cfg.get("idle_timeout_minutes", 30))
        self.operator = "" if self.auth_required else cfg.get("operator", "operator")
        self._waiting_port: Optional[str] = None   # board plugged in while nobody was logged in
        self.journal = Journal(cfg.runtime_dir / "journal")
        self.pending = PendingQueue(cfg.runtime_dir / "pending_tracker_writes.jsonl")

        self._inbox: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._abort = threading.Event()      # operator pressed the emergency STOP button
        self._abort_by = ""
        self._prompt_answer: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self._current_port: Optional[str] = None
        self._gone_since: Optional[float] = None    # when the finished board's port first went missing
        self._last_port_check = 0.0
        self._thread: Optional[threading.Thread] = None
        self._start_watcher = start_watcher
        self.watcher = None
        self._snap = self._blank_snapshot()

        self._recover_after_crash()

    # =================================================================== API
    def start(self) -> None:
        """Start the watcher + station threads (non-blocking)."""
        if self._start_watcher:
            from .watcher import Watcher
            self.watcher = Watcher(self.flasher, on_connect=lambda p: self._inbox.put(("connect", p)),
                                   on_remove=lambda p: self._inbox.put(("remove", p)))
            self.watcher.start()
        self._thread = threading.Thread(target=self._loop, name="station", daemon=True)
        self._thread.start()
        self._log("info", f"Station {self.cfg['station_id']} ready. Firmware v{self.target_version}, "
                          f"flasher={self.flasher_kind}, builder={self.builder.mode}, mode={self.cfg['mode']}")

    def stop(self) -> None:
        self._stop.set()
        if self.watcher:
            self.watcher.stop()

    @property
    def flasher_kind(self) -> str:
        return "simulated" if self.flasher.simulated else "esptool"

    def snapshot(self) -> dict:
        with self._lock:
            snap = json.loads(json.dumps(self._snap, default=str))
        state = snap.get("state")
        # Tell the dashboard what the operator can do right now.
        snap["board_attached"] = self._current_port is not None
        snap["accepting_board"] = state == State.IDLE.value or (
            self._current_port is None and state in (State.FAILED.value, State.BLOCKED.value))
        snap["can_stop"] = state not in RESTING_STATES and not self._abort.is_set()
        snap["pending_queue"] = len(self.pending)
        info = self.shifts.current_info()
        snap["auth"] = {"required": self.auth_required, "logged_in": info is not None,
                        "operator": info["operator"] if info else None,
                        "role": info["role"] if info else None, "shift": info,
                        "idle_timeout_minutes": self.shifts.idle_timeout / 60}
        try:
            snap["integrity_issues"] = self.tracker.validate()
        except TrackerUnavailable:
            snap["integrity_issues"] = []
        return snap

    def respond(self, prompt_id: str, choice: str) -> bool:
        """Operator answered the amber prompt (dashboard button / CLI)."""
        with self._lock:
            prompt = self._snap.get("prompt")
            if not prompt or prompt["id"] != prompt_id:
                return False
            if choice not in [c["id"] for c in prompt["choices"]]:
                return False
        self._prompt_answer.put((prompt_id, choice))
        return True

    def emergency_stop(self) -> bool:
        """Operator pressed STOP: abort the current run as fast as possible.

        Kills any running idf.py / esptool process, cancels an open prompt and makes the
        station thread raise STOPPED_BY_OPERATOR at its next checkpoint. The run then ends
        on the normal red failure path (reservation released, event logged).
        Returns False when nothing is running.
        """
        with self._lock:
            state = self._snap["state"]
            if state in RESTING_STATES or self._abort.is_set():
                return False
            self._abort_by = self.operator
            self._abort.set()
        self._log("error", f"EMERGENCY STOP pressed by {self.operator} (state {state})")
        from .builder import kill_active_processes
        killed = kill_active_processes()
        if killed:
            self._log("warn", f"Killed {killed} running tool process(es)")
        self._update(headline="Stopping...", detail="Emergency stop requested - aborting the current step.")
        return True

    def _stop_error(self) -> FlashLineError:
        # Stopped during/after flashing: the board may be half-written, so treat it as
        # a flash failure (an existing robot is then marked failed_flash for re-flash).
        flash_step = next((s for s in self._snap["steps"] if s["name"] == "Flash"), {})
        category = Category.FLASH if flash_step.get("status") in ("running", "done") \
            else Category.ENVIRONMENTAL
        return FlashLineError(category, STOPPED_CODE, f"Stopped by operator {self._abort_by}".strip())

    def _check_abort(self) -> None:
        if self._abort.is_set():
            raise self._stop_error()

    def set_operator(self, name: str) -> None:
        """Fixed operator name (only used when login is not required, and by the CLI)."""
        name = (name or "").strip()[:40]
        if name:
            self.operator = name
            self._update(operator=name)

    # ------------------------------------------------------- operator login
    def _board_in_progress(self) -> bool:
        return self._snap["state"] not in RESTING_STATES

    @property
    def busy(self) -> bool:
        """True while a board is being built / flashed / verified."""
        return self._board_in_progress()

    def login(self, name: str, pin: str) -> str:
        """Operator login. Returns the session token (the dashboard keeps it in a cookie)."""
        if not self.auth_required:
            raise AuthError("Operator login is not enabled in this config")
        if self.shifts.current and self.shifts.current["operator"].lower() != str(name).strip().lower() \
                and self._board_in_progress():
            raise AuthError(f"{self.shifts.current['operator']} still has a board running. "
                            "Wait until it finishes.", 409)
        token, op, ended = self.shifts.login(name, pin)
        self._started_shift(op, ended)
        return token

    def setup_first_supervisor(self, name: str, pin: str) -> str:
        """First run: create the supervisor account and log in as them."""
        if self.shifts.store.has_any():
            raise AuthError("Accounts already exist. Log in instead.", 409)
        op = self.shifts.store.add(name, pin, "supervisor")
        token, op, ended = self.shifts.open_session(op)
        self._started_shift(op, ended)
        return token

    def _started_shift(self, op: dict, ended: Optional[str]) -> None:
        self.operator = op["name"]
        self._update(operator=op["name"])
        if ended:
            self._log("info", f"{ended}'s shift ended (replaced by {op['name']})")
        self._log("info", f"{op['name']} logged in")
        # A board was plugged in while the login screen was up: start it now.
        port, self._waiting_port = self._waiting_port, None
        if port and port in self.flasher.list_ports():
            self._inbox.put(("connect", port))

    def logout(self, reason: str = "logout") -> bool:
        """End the current shift. Refused while a board is being processed."""
        if self._board_in_progress():
            raise AuthError("A board is being processed. Wait for it to finish (or press STOP) "
                            "before logging out.", 409)
        name = self.shifts.logout(reason)
        if name:
            self._log("info", f"{name} logged out ({reason})")
        if self.auth_required:
            self.operator = ""
            self._update(operator="")
        return name is not None

    def _tick_shift(self) -> None:
        name = self.shifts.tick()
        if name:
            self._log("warn", f"{name} was logged out after "
                              f"{int(self.shifts.idle_timeout / 60)} minutes without activity")
            self.operator = ""
            self._update(operator="")

    def simulate_plug(self, mac: Optional[str] = None, flaky: bool = False) -> str:
        if not self.flasher.simulated:
            raise RuntimeError("simulate_plug only works with flasher.type: simulated")
        if self.flasher.list_ports():
            raise RuntimeError("A simulated board is already plugged in. Unplug it first.")
        port = self.flasher.plug(mac, flaky=flaky)
        if not self._start_watcher:          # tests run without the watcher thread
            self._inbox.put(("connect", port))
        return port

    def simulate_unplug(self) -> None:
        if not self.flasher.simulated:
            raise RuntimeError("simulate_unplug only works with flasher.type: simulated")
        ports = self.flasher.list_ports()
        self.flasher.unplug()
        if not self._start_watcher:
            for p in ports:
                self._inbox.put(("remove", p))

    # ============================================================ main loop
    def _loop(self) -> None:
        while not self._stop.is_set():
            self._tick_shift()
            self._check_finished_board_unplugged()
            try:
                kind, port = self._inbox.get(timeout=0.3)
            except queue.Empty:
                continue
            self.handle_event(kind, port)

    def _check_finished_board_unplugged(self) -> None:
        """Backstop for the watcher's "remove" event: once a board is finished (DONE / WAIT_UNPLUG /
        SKIP / red) and its port has been gone for a moment, go back to the waiting screen even if
        the event never arrived (e.g. it was lost while the watcher resynced after the run)."""
        port = self._current_port
        if port is None or self._snap["state"] not in FINISHED_STATES:
            self._gone_since = None
            return
        now = time.monotonic()
        if now - self._last_port_check < 0.5:
            return
        self._last_port_check = now
        try:
            present = port in self.flasher.list_ports()
        except Exception:
            return
        if present:
            self._gone_since = None
        elif self._gone_since is None:
            self._gone_since = now
        elif now - self._gone_since >= UNPLUG_CONFIRM_S:   # ignore a momentary USB re-enumeration
            self._gone_since = None
            self._log("info", f"Board on {port} removed - waiting for the next board.")
            self._go_idle()

    def handle_event(self, kind: str, port: str) -> None:
        state = self._snap["state"]
        if kind == "connect":
            # A red FAILED/BLOCKED screen stays up after its board is unplugged so the
            # operator can read it; the next board simply replaces it.
            red_and_empty = self._current_port is None and state in (State.FAILED.value, State.BLOCKED.value)
            if state != State.IDLE.value and not red_and_empty:
                if port != self._current_port:
                    self._log("warn", f"Second board on {port} ignored: one board at a time. "
                                      "Unplug the current board first.")
                    self._update(detail="Only one board at a time - unplug the extra board.")
                return
            if self.auth_required and not self.shifts.current:
                self._waiting_port = port
                self._update(state=State.IDLE.value, color="idle", headline="Log in to start",
                             detail="A board is plugged in. Log in and it will start automatically.")
                return
            self._current_port = port
            self.run_board(port)
            self._settle_after_run()
        elif kind == "remove":
            if port == self._waiting_port:
                self._waiting_port = None
                self._go_idle()
                return
            if port == self._current_port and state in (State.WAIT_UNPLUG.value, State.DONE.value,
                                                         State.FAILED.value, State.BLOCKED.value,
                                                         State.SKIP.value):
                self._go_idle()

    def _settle_after_run(self) -> None:
        """After a run, ignore events queued while busy and look at reality:
        board still there -> WAIT_UNPLUG, board gone -> IDLE (plan: unplug guard)."""
        while True:
            try:
                self._inbox.get_nowait()
            except queue.Empty:
                break
        # A real ESP32-C3 drops off USB for a moment whenever esptool resets it, so
        # give the port a few seconds to come back before deciding it was unplugged.
        deadline = time.monotonic() + (0 if self.flasher.simulated else 5.0)
        present = self._current_port in self.flasher.list_ports()
        while not present and time.monotonic() < deadline:
            time.sleep(0.25)
            present = self._current_port in self.flasher.list_ports()
        if self.watcher:
            self.watcher.resume()
        others = [p for p in self.flasher.list_ports() if p != self._current_port]
        if others:
            self._log("warn", f"Extra board on {', '.join(others)} ignored: one board at a time.")
        if present:
            self._update(state=State.WAIT_UNPLUG.value, detail=self._snap.get("detail") or "Unplug to continue")
        elif self._snap["state"] in (State.FAILED.value, State.BLOCKED.value):
            # Keep the red screen (and its guidance) until the next board is plugged in.
            self._current_port = None
            self._update(detail=(self._snap.get("detail") or "") + " Board removed - plug in the next board.")
            self._requeue_other_boards()
        else:
            self._go_idle()

    def _go_idle(self) -> None:
        self._current_port = None
        with self._lock:
            self._snap = self._blank_snapshot()
        self._publish_state()
        self._requeue_other_boards()

    def _requeue_other_boards(self) -> None:
        """A board plugged in while another was running was never processed:
        start it now (the watcher already announced it, so it would not fire again)."""
        for p in self.flasher.list_ports():
            if p != self._current_port:
                self._inbox.put(("connect", p))
                break

    # ============================================================ the pipeline
    def run_board(self, port: str) -> dict:
        """Run the full pipeline for the board on `port`. Returns the final snapshot."""
        run_id = new_run_id()
        self._abort.clear()
        self.shifts.touch()
        ctx = {"run_id": run_id, "reserved": False, "board": None, "robot_number": None,
               "decision": None, "from_version": None}
        with self._lock:
            self._snap = self._blank_snapshot()
            self._snap.update(run_id=run_id, state=State.DETECTED.value, color="busy",
                              headline="Board detected", detail=f"on {port}")
        self._step("Detect", "done", port)
        self.journal.write(run_id, "DETECTED", "run_start", {"port": port, "station": self.cfg["station_id"],
                                                            "operator": self.operator})
        self._log("info", f"[{run_id}] Board detected on {port}")
        # The watcher is paused for the whole run: identify/flash/verify all reset the
        # board, which makes a USB-Serial-JTAG port vanish and reappear. It is resumed
        # in _settle_after_run, which then looks at which ports really are present.
        if self.watcher:
            self.watcher.pause()
        try:
            self._replay_pending()
            self._run_pipeline(port, ctx)
        except FlashLineError as err:
            # A tool killed by STOP fails with its own error (e.g. esptool exit code):
            # report what really happened.
            self._handle_failure(self._stop_error() if self._abort.is_set() else err, ctx)
        except Exception as exc:  # never crash the station thread
            if self._abort.is_set():
                self._handle_failure(self._stop_error(), ctx)
                return self.snapshot()
            err = FlashLineError(Category.ENVIRONMENTAL, "INTERNAL_ERROR", f"{type(exc).__name__}: {exc}",
                                 log=traceback.format_exc())
            self._log("error", traceback.format_exc())
            self._handle_failure(err, ctx)
        finally:
            self._abort.clear()
            self.journal.write(run_id, self._snap["state"], "run_end", {"color": self._snap["color"]})
        return self.snapshot()

    def _run_pipeline(self, port: str, ctx: dict) -> None:
        run_id = ctx["run_id"]

        # ---- IDENTIFY ---------------------------------------------------
        self._enter(State.IDENTIFY, "Reading board identity", step="Identify")
        board: BoardInfo = self.flasher.identify(port, self._runlog)
        try:
            board.mac = normalize_mac(board.mac)
        except ValueError as exc:
            raise FlashLineError(Category.ENVIRONMENTAL, "BAD_MAC", str(exc))
        ctx["board"] = board
        self._update(board=board.to_dict())
        self._step("Identify", "done", f"{board.chip} {board.mac}")
        self.journal.write(run_id, "IDENTIFY", "identified", board.to_dict())

        # ---- LOOKUP -----------------------------------------------------
        self._enter(State.LOOKUP, "Looking up registry", step="Lookup")
        if len(self.pending) >= int(self.cfg["tracker"].get("pending_queue_limit", 5)):
            raise FlashLineError(Category.TRACKER, "TRACKER_QUEUE_FULL",
                                 f"{len(self.pending)} tracker writes are queued; new boards are blocked "
                                 "until the tracker is reachable again")
        self.tracker.expire_reservations()
        decision = decide(self.tracker, board.mac, self.target_version)
        ctx["decision"] = decision.kind.value
        ctx["from_version"] = decision.flashed_version
        self.journal.write(run_id, "LOOKUP", "decision", decision)
        self._update(decision=decision.kind.value, from_version=decision.flashed_version,
                     robot_number=decision.robot_number)
        self._log("info", f"[{run_id}] Decision: {decision.kind.value} - {decision.reason}")

        if decision.kind == DecisionKind.BLOCKED_INTEGRITY:
            raise FlashLineError(Category.INTEGRITY, "INTEGRITY_CONFLICT", decision.reason)

        if decision.kind == DecisionKind.SKIP:
            self._step("Lookup", "done", "already current")
            for s in STEPS[3:]:
                self._step(s, "skipped")
            ctx["robot_number"] = decision.robot_number
            self._update(state=State.SKIP.value, color="green",
                         headline=f"Already current: Robot #{decision.robot_number}, v{self.target_version}",
                         detail="Nothing to do. Unplug to continue.")
            self.journal.write(run_id, "SKIP", "skip", {"robot_number": decision.robot_number})
            self.shifts.record_run("skipped")
            self._publish_state()
            return

        if decision.kind == DecisionKind.BLOCKED_DOWNGRADE:
            choice = self._ask("override_downgrade", "Downgrade requested",
                               f"{decision.reason}. Flashing would DOWNGRADE robot #{decision.robot_number}. "
                               "This is logged with your operator name.",
                               [("cancel", "Cancel (recommended)"), ("override", "Override and downgrade")])
            if choice != "override":
                raise FlashLineError(Category.INTEGRITY, "DOWNGRADE_BLOCKED", decision.reason)
            ctx["override"] = f"downgrade override by {self.operator}"
            self._log("warn", f"[{run_id}] Downgrade override by {self.operator}")

        if decision.kind == DecisionKind.NEW_UNIT:
            number = self.tracker.reserve(board.mac, run_id, int(self.cfg["tracker"]["reservation_ttl_seconds"]))
            ctx["reserved"] = True
            self._enter(State.NEW_UNIT, f"New unit: reserved Robot #{number}")
            self.journal.write(run_id, "NEW_UNIT", "reserved", {"robot_number": number})
        else:
            number = decision.robot_number
            self._enter(State.UPGRADE, f"Robot #{number}: v{decision.flashed_version or '?'} -> v{self.target_version}")
        ctx["robot_number"] = number
        self._update(robot_number=number)
        self._step("Lookup", "done", f"{decision.kind.value} #{number}")

        # ---- PREPARE ----------------------------------------------------
        self._enter(State.PREPARE, "Preparing firmware", step="Prepare")
        git = diffcheck.collect_git_state(self.firmware_dir)
        ctx["git_commit"] = git.commit
        if git.dirty_files and (self.cfg.is_production or self.cfg["gates"].get("require_clean_tree")):
            raise FlashLineError(Category.GATE, "DIRTY_TREE",
                                 "Uncommitted firmware changes: " + ", ".join(git.dirty_files[:5]))
        if git.dirty_files:
            self._log("warn", f"[{run_id}] Uncommitted firmware changes (allowed in demo mode): "
                              + ", ".join(git.dirty_files[:5]))
        last_commit = (decision.record or {}).get("git_commit")
        diff_info = diffcheck.collect_diff(self.firmware_dir, last_commit)
        self.builder.stamp(self.firmware_dir, number)
        self._step("Prepare", "done", f"commit {git.commit}, {len(diff_info.changed_files)} file(s) changed")
        self.journal.write(run_id, "PREPARE", "prepared", {"git_commit": git.commit, "branch": git.branch,
                                                          "dirty": git.dirty_files, "baseline": diff_info.baseline,
                                                          "changed_files": diff_info.changed_files})
        self._optional_review(diff_info, decision.flashed_version)

        # ---- BUILD + GATES (+ debugger agent on failure) -------------------
        build, fw_dir, failure = self._build_and_gate(self.firmware_dir, diff_info, ctx)
        if failure is not None:
            build, fw_dir = self._debugger_loop(failure, diff_info, ctx)
        build.stamped = {"version": self.target_version, "robot_number": number}
        ctx["artifact_sha256"] = build.artifact_sha256

        # ---- FLASH (retry ladder, plan 6.1) ------------------------------
        self._flash_with_retries(port, build, ctx)

        # ---- VERIFY -------------------------------------------------------
        self._enter(State.VERIFY, "Verifying boot output", step="Verify")
        v = self._verify_with_reset_help(port, run_id)
        self.journal.write(run_id, "VERIFY", "verified", v)
        problems = []
        if not v.ok:
            problems.append(v.message or v.reason_code or "no identity line")
        else:
            if v.version != self.target_version:
                problems.append(f"version {v.version} != {self.target_version}")
            if v.robot_number != number:
                problems.append(f"robot {v.robot_number} != {number}")
            if (v.mac or "").upper() != board.mac:
                problems.append(f"MAC {v.mac} != {board.mac}")
        if problems:
            raise FlashLineError(Category.FLASH, v.reason_code or "VERIFY_MISMATCH",
                                 "Verify failed: " + "; ".join(problems), log=v.boot_log)
        self._step("Verify", "done", f"v{v.version} #{v.robot_number}")

        # ---- RECORD -------------------------------------------------------
        self._enter(State.RECORD, "Recording in tracker", step="Record")
        now = utc_iso()
        existing = decision.record or {}
        notes = existing.get("notes", "")
        reason = ""
        if ctx.get("agent_patched"):
            reason = "AGENT_PATCHED"
            notes = (notes + f" | run {run_id}: agent hotfix applied").strip(" |")
        if ctx.get("override"):
            reason = "DOWNGRADE_OVERRIDE"
            notes = (notes + f" | {ctx['override']}").strip(" |")
        robot = {
            "robot_number": number, "mac": board.mac, "firmware_version": self.target_version,
            "git_commit": git.commit, "artifact_sha256": build.artifact_sha256, "status": "active",
            "first_flashed_at": existing.get("first_flashed_at") or now, "last_flashed_at": now, "notes": notes,
        }
        event = self._event(ctx, "success", reason, now)
        queued = False
        try:
            self.tracker.commit_flash(robot, event)
        except TrackerUnavailable as exc:
            self.pending.push({"robot": robot, "event": event})
            queued = True
            self._log("warn", f"[{run_id}] Tracker unavailable, result queued locally: {exc}")
        self.bus.publish("tracker", {})
        self._step("Record", "done", "queued" if queued else "committed")
        self.journal.write(run_id, "RECORD", "recorded", {"robot": robot, "event": event, "queued": queued})

        # ---- DONE ---------------------------------------------------------
        self._update(state=State.DONE.value, color="amber" if queued else "green",
                     headline=f"DONE: Robot #{number}, v{self.target_version}",
                     detail=("Tracker offline - result queued. " if queued else "") + "Unplug to continue.")
        self._log("info", f"[{run_id}] DONE: Robot #{number} v{self.target_version} ({board.mac})")
        self.shifts.record_run("success")
        self._publish_state()

    # ----------------------------------------------------------------- verify
    def _verify_with_reset_help(self, port: str, run_id: str):
        """Verify; if the board never booted the app, reset it (automatically, then by hand).

        A board put into download mode by hand (hold BOOT, tap RESET) can come back up in
        the ROM bootloader after flashing even though the image was written fine. First try
        a watchdog reset from software; if that does not help, ask the operator to press
        RESET and verify again. The firmware repeats its identity line, so timing is loose.
        """
        timeout = float(self.cfg["flasher"]["verify_timeout_seconds"])
        v = self.flasher.verify(port, timeout, self._runlog)
        if v.ok or v.reason_code not in RESETTABLE_VERIFY_CODES:
            return v
        if self.flasher.reset_to_app(port, self._runlog):
            self._log("info", f"[{run_id}] Board was not running the firmware; reset it, verifying again")
            v = self.flasher.verify(port, timeout, self._runlog)
        for attempt in range(1, MANUAL_RESET_ATTEMPTS + 1):
            if v.ok or v.reason_code not in RESETTABLE_VERIFY_CODES:
                return v
            self._check_abort()
            choice = self._ask(
                "manual_reset", "Press RESET on the board",
                "The firmware was written, but the board did not start it "
                f"({v.message or v.reason_code}). Press and release the RESET (EN) button "
                "- do NOT hold BOOT - then click 'Verify again'.",
                [("retry", "I pressed RESET - verify again"), ("fail", "Give up (mark failed)")])
            if choice != "retry":
                return v
            self._log("info", f"[{run_id}] Manual reset by {self.operator}, verifying again ({attempt})")
            self._enter(State.VERIFY, "Verifying boot output (after manual reset)", step="Verify")
            v = self.flasher.verify(port, timeout, self._runlog)
        return v

    # ------------------------------------------------------------------ build
    def _build_and_gate(self, fw_dir: Path, diff_info, ctx, label: str = "") -> tuple:
        """Build + run gates. Returns (build, fw_dir, failure_or_None)."""
        self._enter(State.BUILD, "Building firmware" + label, step="Build")
        build_dir = None if fw_dir == self.firmware_dir else fw_dir / "build"
        build: BuildResult = self.builder.build(fw_dir, self._runlog, build_dir=build_dir)
        self.journal.write(ctx["run_id"], "BUILD", "built", {"ok": build.ok, "reason_code": build.reason_code,
                                                            "sha256": build.artifact_sha256, "size": build.size_bytes,
                                                            "simulated": build.simulated, "dir": str(fw_dir)})
        self._step("Build", "done" if build.ok else "failed",
                   f"{build.size_bytes // 1024} KB" if build.ok else (build.reason_code or "COMPILE_ERROR"))

        self._enter(State.GATES, "Running production checks" + label, step="Gates")
        self._update(gates=[])
        gctx = GateContext(cfg=self.cfg, firmware_dir=fw_dir, build=build, diff_info=diff_info,
                           from_version=ctx.get("from_version"), target_version=self.target_version,
                           log=self._runlog, extra={"downgrade_override": bool(ctx.get("override"))})
        results = run_gates(gctx, on_result=lambda r: self._append_gate(r))
        self.journal.write(ctx["run_id"], "GATES", "gates", results)
        failed = first_failure(results)
        if failed is None:
            self._step("Gates", "done", f"{sum(r.status == GateStatus.PASS for r in results)} passed")
            return build, fw_dir, None
        self._step("Gates", "failed", failed.reason_code)
        category = Category.BUILD if failed.name == "compile" else Category.GATE
        policy = failed.policy
        if failed.reason_code in ENVIRONMENTAL_BUILD_CODES:
            # Missing toolchain / timeout is not a code problem: no agent (plan section 5).
            category, policy = Category.ENVIRONMENTAL, True
        err = FlashLineError(category, failed.reason_code or "GATE_FAILED",
                             f"{failed.name}: {failed.message}", log=failed.log or build.log)
        err.policy = policy
        return build, fw_dir, err

    # ---------------------------------------------------------- debugger agent
    def _debugger_loop(self, err: FlashLineError, diff_info, ctx) -> tuple:
        """Plan 6.2 / 6.3: hand a build/gate failure to the debugger agent.

        Returns (build, sandbox_dir) when a patched build passes ALL gates and is
        approved. Raises FlashLineError (escalate to human) otherwise.
        """
        run_id = ctx["run_id"]
        acfg = self.cfg["agents"]
        # Policy failures (credentials, debug config, version rules...) are for humans only.
        if getattr(err, "policy", False):
            raise err
        if not acfg.get("enabled"):
            raise err
        from .agents.debugger import DebuggerAgent, apply_patch, trim_log, validate_patch
        if not DebuggerAgent.available():
            err.message += " (debugger agent needs ANTHROPIC_API_KEY - escalated to a human)"
            raise err

        agent = DebuggerAgent(self.cfg)
        allow = list(self.cfg["firmware"]["agent_allowlist"])
        deny = list(self.cfg["firmware"]["agent_denylist"])

        # Sandbox: a scratch copy of the firmware. The real tree is never edited.
        sandbox = self.cfg.runtime_dir / "sandbox" / run_id / "firmware"
        if sandbox.exists():
            shutil.rmtree(sandbox)
        shutil.copytree(self.firmware_dir, sandbox,
                        ignore=shutil.ignore_patterns("build", "managed_components", "sdkconfig.old"))

        max_attempts = int(acfg.get("max_attempts", 3))
        previous: list[dict] = []
        last = err
        for attempt in range(1, max_attempts + 1):
            self._enter(State.DEBUGGING, f"Debugger agent: attempt {attempt}/{max_attempts}")
            self._refresh_reservation(ctx)
            self._update(agent={"attempt": attempt, "max": max_attempts, "status": "thinking",
                                "diagnosis": f"Analysing {last.reason_code}...", "confidence": ""})
            files = {}
            for f in sorted(sandbox.rglob("*")):
                rel = f.relative_to(sandbox).as_posix()
                if f.is_file() and any(fnmatch.fnmatch(rel, p) for p in allow) \
                        and not any(fnmatch.fnmatch(rel, p) for p in deny):
                    files[rel] = f.read_text(encoding="utf-8", errors="replace")
            context = {
                "reason_code": last.reason_code, "category": last.category.value,
                "log": trim_log(last.log or last.message), "files": files,
                "allowlist": allow, "denylist": deny, "diff": diff_info.diff[-20000:],
                "previous_attempts": previous, "read_only": False,
                "toolchain": f"ESP-IDF ({self.builder.mode} build), target {self.cfg['firmware']['target']}",
            }
            result = agent.diagnose(context)
            self._check_abort()
            patch = result.get("patch")
            patch_hash = hashlib.sha256(patch.encode()).hexdigest()[:16] if patch else ""
            self._update(agent={"attempt": attempt, "max": max_attempts,
                                "status": "patched" if patch else "escalated",
                                "diagnosis": result.get("diagnosis", ""),
                                "confidence": result.get("confidence", "")})
            self._log("info", f"[{run_id}] Agent attempt {attempt}: {result.get('diagnosis', '')[:300]}")
            self.journal.write(run_id, "DEBUGGING", "agent_attempt", {"attempt": attempt, "context_reason":
                               last.reason_code, "result": result})

            outcome = ""
            approved_by = ""
            new_build = None
            if not patch:
                outcome = "no patch (needs human)"
            else:
                ok, why = validate_patch(patch, allow, deny)
                if not ok:
                    outcome = f"patch rejected: {why}"
                else:
                    ok, out = apply_patch(patch, sandbox)
                    if not ok:
                        outcome = f"patch did not apply: {out[:200]}"
                    else:
                        # No self-grading: the pipeline re-runs the SAME build + gates.
                        diff_info.patch_diff = diffcheck.sandbox_diff(self.firmware_dir, sandbox)
                        new_build, _, failure = self._build_and_gate(sandbox, diff_info, ctx,
                                                                     label=f" (agent patch {attempt})")
                        if failure is None:
                            outcome = "gates passed"
                        else:
                            outcome = f"still failing: {failure.reason_code}"
                            last = failure
                            new_build = None
                            if getattr(failure, "policy", False):
                                self._record_attempt(run_id, attempt, result, patch_hash, outcome, "")
                                raise failure
            if new_build is not None:
                # Human approval before flashing agent-authored code (always in production).
                if self.cfg.is_production or not acfg.get("auto_approve_patches"):
                    self._refresh_reservation(ctx)
                    choice = self._ask("approve_patch", "Approve the debugger agent's fix?",
                                       "The build was fixed by an AI-written patch and passed every gate. "
                                       "Review it before it is flashed.",
                                       [("approve", "Approve and flash"), ("reject", "Reject")],
                                       extra={"diagnosis": result.get("diagnosis", ""), "patch": patch})
                    approved_by = self.operator if choice == "approve" else ""
                    if choice != "approve":
                        self._record_attempt(run_id, attempt, result, patch_hash, "rejected by operator", "")
                        raise FlashLineError(last.category, "PATCH_REJECTED",
                                             "Operator rejected the agent's patch - escalated to a developer")
                else:
                    approved_by = "auto (demo mode)"
                self._record_attempt(run_id, attempt, result, patch_hash, outcome, approved_by)
                ctx["agent_patched"] = True
                self._update(agent={"attempt": attempt, "max": max_attempts, "status": "fixed",
                                    "diagnosis": result.get("diagnosis", ""),
                                    "confidence": result.get("confidence", "")})
                self._log("info", f"[{run_id}] Agent patch approved by {approved_by}; flashing patched build")
                return new_build, sandbox

            self._record_attempt(run_id, attempt, result, patch_hash, outcome, "")
            previous.append({"attempt": attempt, "diagnosis": result.get("diagnosis", ""),
                             "patch": patch, "result": outcome})
            self._log("warn", f"[{run_id}] Agent attempt {attempt}: {outcome}")
            if not patch:
                break

        self._update(agent={**(self._snap.get("agent") or {}), "status": "escalated"})
        raise FlashLineError(last.category, "ESCALATED_TO_HUMAN",
                             f"Debugger agent could not fix {last.reason_code} - escalated to a developer",
                             log=last.log)

    def _refresh_reservation(self, ctx: dict) -> None:
        """Long runs (agent attempts, approval waits) must not let the hold expire."""
        if ctx.get("reserved") and ctx.get("board") is not None:
            try:
                self.tracker.reserve(ctx["board"].mac, ctx["run_id"],
                                     int(self.cfg["tracker"]["reservation_ttl_seconds"]))
            except TrackerUnavailable:
                pass

    def _record_attempt(self, run_id, attempt, result, patch_hash, outcome, approved_by) -> None:
        try:
            self.tracker.record_agent_attempt({
                "run_id": run_id, "attempt": attempt, "diagnosis": result.get("diagnosis", "")[:500],
                "root_cause_category": result.get("root_cause_category", ""),
                "confidence": result.get("confidence", ""), "patch_hash": patch_hash,
                "gate_result": outcome, "approved_by": approved_by, "timestamp": utc_iso()})
        except TrackerUnavailable:
            pass

    # -------------------------------------------------------------- flashing
    def _flash_with_retries(self, port: str, build: BuildResult, ctx: dict) -> None:
        fcfg = self.cfg["flasher"]
        ladder = [("retry", int(fcfg["baud"])), ("retry", int(fcfg["baud"])),
                  ("retry", int(fcfg["fallback_baud"])), ("reseat", None), ("retry", int(fcfg["fallback_baud"]))]
        last: Optional[FlashLineError] = None
        attempt = 0
        for action, baud in ladder:
            self._check_abort()
            if action == "reseat":
                choice = self._ask("reseat", "Flash failed - re-seat the board",
                                   "Unplug and re-plug the USB cable (hold BOOT while plugging in if the board "
                                   "will not connect), then press Continue.",
                                   [("continue", "Continue"), ("abort", "Abort")])
                if choice != "continue":
                    break
                continue
            attempt += 1
            self._enter(State.FLASH, f"Flashing (attempt {attempt}, {baud} baud)", step="Flash")
            self._refresh_reservation(ctx)
            try:
                self.flasher.flash(port, build, baud, self._runlog)
                self._step("Flash", "done", f"attempt {attempt} @ {baud}")
                self.journal.write(ctx["run_id"], "FLASH", "flashed", {"attempt": attempt, "baud": baud})
                return
            except FlashLineError as exc:
                last = exc
                self.journal.write(ctx["run_id"], "FLASH", "flash_failed", {"attempt": attempt, **exc.to_dict()})
                self._log("warn", f"[{ctx['run_id']}] Flash attempt {attempt} failed: {exc.message}")
                if exc.reason_code == "BOARD_UNPLUGGED":
                    break
        raise last or FlashLineError(Category.FLASH, "FLASH_ABORTED", "Flashing aborted by operator")

    # ------------------------------------------------------- failure handling
    def _handle_failure(self, err: FlashLineError, ctx: dict) -> None:
        run_id = ctx["run_id"]
        if ctx.get("reserved"):
            try:
                self.tracker.release(run_id)       # failed flash never burns a number
            except TrackerUnavailable:
                pass
        board: Optional[BoardInfo] = ctx.get("board")
        if board is not None:
            event = self._event(ctx, "blocked" if err.category == Category.INTEGRITY else "failed",
                                err.reason_code, utc_iso())
            try:
                if (err.category == Category.FLASH and not ctx.get("reserved")
                        and ctx.get("robot_number") is not None):
                    # Existing robot whose flash failed: mark it suspect so the next
                    # connect re-flashes it from scratch (plan section 8).
                    self.tracker.commit_flash({"robot_number": ctx["robot_number"], "status": "failed_flash"}, event)
                else:
                    self.tracker.append_event(event)
                self.bus.publish("tracker", {})
            except TrackerUnavailable:
                pass
        blocked = err.category == Category.INTEGRITY
        stopped = err.reason_code == STOPPED_CODE
        if board is not None:
            self.shifts.record_run("failed")
        with self._lock:
            for s in self._snap["steps"]:
                if s["status"] == "running":
                    s["status"] = "failed"
        self._update(state=(State.BLOCKED if blocked else State.FAILED).value, color="red", prompt=None,
                     headline=("STOPPED: " if stopped else "BLOCKED: " if blocked else "FAILED: ") + err.message,
                     detail=STOPPED_GUIDANCE if stopped else GUIDANCE.get(err.category, ""),
                     failure=err.to_dict())
        self.journal.write(run_id, "BLOCKED" if blocked else "FAILED", "failure", {**err.to_dict(), "log_tail": (err.log or "")[-4000:]})
        self._log("error", f"[{run_id}] {err.category.value}/{err.reason_code}: {err.message}")

    def _event(self, ctx: dict, result: str, reason: str, ts: str) -> dict:
        board = ctx.get("board")
        return {"run_id": ctx["run_id"], "robot_number": ctx.get("robot_number") or "",
                "mac": board.mac if board else "", "from_version": ctx.get("from_version") or "",
                "to_version": self.target_version, "result": result, "reason_code": reason,
                "git_commit": ctx.get("git_commit", ""), "artifact_sha256": ctx.get("artifact_sha256", ""),
                "operator": self.operator, "station_id": self.cfg["station_id"], "timestamp": ts}

    # ------------------------------------------------------------- recovery
    def _recover_after_crash(self) -> None:
        """Plan 6.4: runs that never finished are marked aborted, reservations released."""
        for run_id in self.journal.unfinished_runs():
            try:
                self.tracker.release(run_id)
            except TrackerUnavailable:
                pass
            self.journal.write(run_id, "ABORTED", "run_end", {"reason": "station restarted mid-run"})
        try:
            self.tracker.expire_reservations()
        except TrackerUnavailable:
            pass
        self._replay_pending()

    def _replay_pending(self) -> None:
        if len(self.pending):
            n = self.pending.replay(self.tracker)
            if n:
                self._log("info", f"Replayed {n} queued tracker write(s)")
                self.bus.publish("tracker", {})

    # ------------------------------------------------------- operator prompts
    def _ask(self, kind: str, title: str, message: str, choices: list[tuple[str, str]],
             extra: Optional[dict] = None, timeout: float = 3600) -> str:
        """Show an amber prompt and block until the operator answers (or the station stops)."""
        prompt_id = "p" + secrets.token_hex(3)
        prompt = {"id": prompt_id, "kind": kind, "title": title, "message": message,
                  "choices": [{"id": c, "label": l} for c, l in choices], **(extra or {})}
        prev_state = self._snap["state"]
        self._update(state=State.AWAITING_OPERATOR.value, color="amber", prompt=prompt,
                     headline=title, detail=message)
        self._log("warn", f"Operator action needed: {title}")
        deadline = time.monotonic() + timeout
        answer = choices[0][0] if kind != "approve_patch" else "reject"
        while time.monotonic() < deadline and not self._stop.is_set():
            if self._abort.is_set():
                self._update(prompt=None)
                self._check_abort()
            try:
                pid, choice = self._prompt_answer.get(timeout=0.3)
            except queue.Empty:
                continue
            if pid == prompt_id:
                answer = choice
                break
        self._update(state=prev_state, color="busy", prompt=None)
        self._log("info", f"Operator ({self.operator}) chose: {answer}")
        return answer

    # --------------------------------------------------------------- reviewer
    def _optional_review(self, diff_info, from_version) -> None:
        if not self.cfg["gates"].get("claude_review") or not diff_info.diff.strip():
            return
        try:
            from .agents.reviewer import ReviewerAgent
            reviewer = ReviewerAgent(self.cfg)
            if not reviewer.available():
                self._log("warn", "Claude review skipped: ANTHROPIC_API_KEY not set")
                return
            review = reviewer.review(diff_info.diff, from_version, self.target_version)
            self._log("info", f"Claude review ({review.get('risk')} risk): {review.get('summary')}")
            if review.get("request_human_review"):
                self._log("warn", "Claude review requests human review (advisory): "
                                  + "; ".join(review.get("flags", [])))
        except Exception as exc:  # advisory only: never blocks
            self._log("warn", f"Claude review failed (advisory, ignored): {exc}")

    # ======================================================== state helpers
    def _blank_snapshot(self) -> dict:
        return {
            "state": State.IDLE.value, "color": "idle", "headline": "Waiting for board",
            "detail": "Plug in an ESP32 to start", "run_id": None,
            "mode": self.cfg.get("mode"), "flasher": self.flasher_kind, "builder": self.builder.mode,
            "operator": self.operator, "station_id": self.cfg.get("station_id"),
            "target_version": self.target_version, "board": None, "robot_number": None,
            "from_version": None, "decision": None,
            "steps": [{"name": s, "status": "pending", "detail": ""} for s in STEPS],
            "gates": [], "prompt": None, "failure": None, "agent": None,
        }

    def _update(self, **kw) -> None:
        with self._lock:
            self._snap.update(kw)
        self._publish_state()

    def _publish_state(self) -> None:
        self.bus.publish("state", self.snapshot())

    def _enter(self, state: State, headline: str, step: Optional[str] = None) -> None:
        self._check_abort()
        if step:
            self._step(step, "running", publish=False)
        self._update(state=state.value, color=COLORS.get(state, "busy"), headline=headline, detail="")
        if self._snap.get("run_id"):
            self.journal.write(self._snap["run_id"], state.value, "enter", {"headline": headline})

    def _step(self, name: str, status: str, detail: str = "", publish: bool = True) -> None:
        with self._lock:
            for s in self._snap["steps"]:
                if s["name"] == name:
                    s["status"], s["detail"] = status, detail or s["detail"]
        if publish:
            self._publish_state()

    def _append_gate(self, result) -> None:
        with self._lock:
            self._snap["gates"] = self._snap.get("gates", []) + [result.to_dict()]
        self._publish_state()

    def _log(self, level: str, msg: str) -> None:
        self.bus.publish("log", {"level": level, "msg": msg, "run_id": self._snap.get("run_id")
                                 if hasattr(self, "_snap") else None})

    def _runlog(self, line: str) -> None:
        """Log callback handed to the builder / flasher (raw tool output).
        Also a STOP checkpoint: raising here aborts the build / flash mid-way."""
        self._check_abort()
        line = line.rstrip()
        if not line:
            return
        # A real ESP-IDF build prints ~1000 "[n/m] Building ..." lines. Only forward
        # every 50th one (plus the last) so the dashboard log stays readable.
        m = re.match(r"^\[(\d+)/(\d+)\]", line)
        if m and int(m.group(1)) % 50 and m.group(1) != m.group(2):
            return
        self._log("debug", line)
