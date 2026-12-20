"""CSV tracker backend (demo + small shops).

Files inside data_dir (set `tracker.csv.data_dir` in your config):

    robots.csv          one row per robot  (YOU provide this; see data_demo/robots.csv)
    flash_events.csv    append-only flash history (created automatically)
    reservations.csv    robot numbers reserved by in-progress runs (auto)
    agent_attempts.csv  debugger-agent audit trail (auto)

Adding / removing columns in robots.csv:
  * ADD a column: just add it to the header of robots.csv (or list it under
    `tracker.csv.extra_columns` in the config with a default value). Extra
    columns are preserved on every write and shown on the dashboard.
  * REMOVE a column: you can delete any column that is NOT in
    flashline/tracker/base.py -> ROBOT_COLUMNS. Required columns that are
    missing are added back (empty) on the next write.

Every write goes to a temp file first and is then swapped in with
os.replace(), so a crash never leaves a half-written CSV.
"""
from __future__ import annotations

import csv
import os
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .base import (AGENT_ATTEMPT_COLUMNS, EVENT_COLUMNS, RESERVATION_COLUMNS, ROBOT_COLUMNS,
                   Tracker)
from ..models import TrackerUnavailable

ROBOTS_FILE = "robots.csv"
EVENTS_FILE = "flash_events.csv"
RESERVATIONS_FILE = "reservations.csv"
AGENT_FILE = "agent_attempts.csv"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str) -> Optional[datetime]:
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


class LocalCsvTracker(Tracker):
    def __init__(self, data_dir: str | Path, seed_dir: str | Path | None = None,
                 extra_columns: Optional[dict] = None):
        self.data_dir = Path(data_dir)
        self.extra_columns = dict(extra_columns or {})
        self._lock = threading.RLock()
        if seed_dir and not (self.data_dir / ROBOTS_FILE).exists():
            self.seed_from(seed_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not (self.data_dir / ROBOTS_FILE).exists():
            self._write(ROBOTS_FILE, self.columns(), [])

    # ------------------------------------------------------------------ setup
    def seed_from(self, seed_dir: str | Path) -> None:
        """Copy every CSV from seed_dir into data_dir (overwrites)."""
        seed = Path(seed_dir)
        if not (seed / ROBOTS_FILE).exists():
            raise FileNotFoundError(f"Seed folder {seed} has no {ROBOTS_FILE}")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        for f in (ROBOTS_FILE, EVENTS_FILE, RESERVATIONS_FILE, AGENT_FILE):
            target = self.data_dir / f
            if (seed / f).exists():
                shutil.copyfile(seed / f, target)
            elif target.exists():
                target.unlink()

    # ---------------------------------------------------------------- csv io
    def _read(self, name: str) -> tuple[list[str], list[dict]]:
        path = self.data_dir / name
        if not path.exists():
            return [], []
        try:
            with open(path, "r", newline="", encoding="utf-8-sig") as fh:
                reader = csv.DictReader(fh)
                rows = [{k.strip(): (v or "").strip() for k, v in row.items() if k} for row in reader]
                header = [h.strip() for h in (reader.fieldnames or [])]
            return header, rows
        except OSError as exc:  # file locked (e.g. open in Excel) etc.
            raise TrackerUnavailable(f"Cannot read {path}: {exc}") from exc

    def _write(self, name: str, header: list[str], rows: list[dict]) -> None:
        path = self.data_dir / name
        tmp = path.with_suffix(".csv.tmp")
        try:
            with open(tmp, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=header, extrasaction="ignore")
                w.writeheader()
                for r in rows:
                    w.writerow({k: r.get(k, "") for k in header})
            # Windows refuses to replace a file another reader has open for a moment
            # (dashboard, MCP server): retry briefly before giving up.
            for attempt in range(10):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.05)
        except OSError as exc:
            raise TrackerUnavailable(f"Cannot write {path} (is it open in Excel?): {exc}") from exc

    def _append(self, name: str, header: list[str], row: dict) -> None:
        cols, rows = self._read(name)
        cols = cols or header
        for h in header:
            if h not in cols:
                cols.append(h)
        rows.append(row)
        self._write(name, cols, rows)

    # ------------------------------------------------------------------ reads
    def columns(self) -> list[str]:
        with self._lock:
            header, _ = self._read(ROBOTS_FILE) if (self.data_dir / ROBOTS_FILE).exists() else ([], [])
        cols = list(ROBOT_COLUMNS)
        for h in header + list(self.extra_columns):
            if h and h not in cols:
                cols.append(h)
        return cols

    def list_robots(self) -> list[dict]:
        with self._lock:
            _, rows = self._read(ROBOTS_FILE)
        for r in rows:
            for k, default in self.extra_columns.items():
                r.setdefault(k, default)
        return sorted(rows, key=lambda r: int(r["robot_number"]) if str(r.get("robot_number", "")).isdigit() else 10**9)

    def list_events(self, robot_number: Optional[int] = None, mac: Optional[str] = None) -> list[dict]:
        with self._lock:
            _, rows = self._read(EVENTS_FILE)
        if robot_number is not None:
            rows = [r for r in rows if str(r.get("robot_number")) == str(robot_number)]
        if mac:
            rows = [r for r in rows if r.get("mac", "").upper() == mac.upper()]
        return rows

    def list_reservations(self) -> list[dict]:
        now = utcnow()
        with self._lock:
            _, rows = self._read(RESERVATIONS_FILE)
        return [r for r in rows if (parse_iso(r.get("expires_at", "")) or now) > now]

    def list_agent_attempts(self, run_id: Optional[str] = None) -> list[dict]:
        with self._lock:
            _, rows = self._read(AGENT_FILE)
        return [r for r in rows if run_id is None or r.get("run_id") == run_id]

    # ----------------------------------------------------------------- writes
    def expire_reservations(self) -> int:
        with self._lock:
            _, rows = self._read(RESERVATIONS_FILE)
            active = self.list_reservations()
            if len(active) != len(rows):
                self._write(RESERVATIONS_FILE, RESERVATION_COLUMNS, active)
            return len(rows) - len(active)

    def reserve(self, mac: str, run_id: str, ttl_seconds: int) -> int:
        with self._lock:
            self.expire_reservations()
            active = self.list_reservations()
            for r in active:
                if r["mac"].upper() == mac.upper():
                    # Same board re-plugged: keep its number, refresh the hold.
                    r["run_id"] = run_id
                    r["expires_at"] = iso(utcnow() + timedelta(seconds=ttl_seconds))
                    self._write(RESERVATIONS_FILE, RESERVATION_COLUMNS, active)
                    return int(r["robot_number"])
            used = [int(r["robot_number"]) for r in self.list_robots()
                    if str(r.get("robot_number", "")).isdigit()]
            used += [int(r["robot_number"]) for r in active]
            number = (max(used) if used else 0) + 1
            active.append({"robot_number": number, "mac": mac.upper(), "run_id": run_id,
                           "expires_at": iso(utcnow() + timedelta(seconds=ttl_seconds))})
            self._write(RESERVATIONS_FILE, RESERVATION_COLUMNS, active)
            return number

    def release(self, run_id: str) -> None:
        with self._lock:
            _, rows = self._read(RESERVATIONS_FILE)
            keep = [r for r in rows if r.get("run_id") != run_id]
            if len(keep) != len(rows):
                self._write(RESERVATIONS_FILE, RESERVATION_COLUMNS, keep)

    def commit_flash(self, robot: dict, event: dict) -> None:
        with self._lock:
            header, rows = self._read(ROBOTS_FILE)
            cols = self.columns()
            for k in robot:
                if k not in cols:
                    cols.append(k)
            num = str(robot["robot_number"])
            for r in rows:
                if str(r.get("robot_number")) == num:
                    # Keep extra columns the operator filled in by hand.
                    r.update({k: v for k, v in robot.items() if v is not None})
                    break
            else:
                new = {k: default for k, default in self.extra_columns.items()}
                new.update(robot)
                rows.append(new)
            rows.sort(key=lambda r: int(r["robot_number"]) if str(r.get("robot_number", "")).isdigit() else 10**9)
            self._write(ROBOTS_FILE, cols, rows)
            self._append(EVENTS_FILE, EVENT_COLUMNS, event)
            self.release(event.get("run_id", ""))

    @staticmethod
    def _matches(row: dict, robot_number: str, mac: str) -> bool:
        number, mac = str(robot_number or "").strip(), str(mac or "").strip().upper()
        if not number and not mac:
            return False   # never match "everything"
        return ((not number or str(row.get("robot_number", "")).strip() == number)
                and (not mac or str(row.get("mac", "")).strip().upper() == mac))

    def set_status(self, robot_number: str = "", mac: str = "", status: str = "") -> dict:
        with self._lock:
            header, rows = self._read(ROBOTS_FILE)
            hit = [r for r in rows if self._matches(r, robot_number, mac)]
            if not hit:
                raise KeyError("No such robot")
            for r in hit:
                r["status"] = status
            self._write(ROBOTS_FILE, self.columns(), rows)
            return dict(hit[0])

    def delete_robot(self, robot_number: str = "", mac: str = "") -> dict:
        with self._lock:
            header, rows = self._read(ROBOTS_FILE)
            hit = [r for r in rows if self._matches(r, robot_number, mac)]
            if not hit:
                raise KeyError("No such robot")
            keep = [r for r in rows if not self._matches(r, robot_number, mac)]
            self._write(ROBOTS_FILE, self.columns(), keep)
            return dict(hit[0])

    def append_event(self, event: dict) -> None:
        with self._lock:
            self._append(EVENTS_FILE, EVENT_COLUMNS, event)

    def record_agent_attempt(self, attempt: dict) -> None:
        with self._lock:
            self._append(AGENT_FILE, AGENT_ATTEMPT_COLUMNS, attempt)
