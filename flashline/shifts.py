"""Operator accounts, login sessions and shift tracking.

    OperatorStore   who may log in (name + PIN + role), PINs stored as scrypt hashes
    ShiftManager    the one active login at this station, plus an append-only shift log

A *shift* starts when an operator logs in and ends when they log out, the app is closed,
or the station sees no activity for ``idle_timeout_minutes`` (the shift is then ended at the
moment of the last activity, so a forgotten logout does not inflate anyone's hours).

While a shift is open the station tallies every board it finishes (ok / failed / skipped).
"Output per hour" is boards-OK divided by hours logged in.

Storage is two small files in one folder (``auth.data_dir``, default ``runtime/auth``):

    operators.json   the accounts
    shifts.jsonl     append-only: start / run / beat / end records, one JSON object per line

The shift log is append-only on purpose: a crash can never corrupt it, and an unfinished shift
is closed at its last heartbeat the next time the station starts.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

ROLES = ("operator", "supervisor")
PIN_RE = re.compile(r"^\d{4,8}$")
MAX_FAILED_LOGINS = 5
LOCKOUT_SECONDS = 60
BEAT_SECONDS = 60                 # heartbeat written to the log while a shift is open
MIN_RATE_HOURS = 5 / 60           # no "per hour" figure before 5 minutes: it would be noise


class AuthError(Exception):
    """Login / permission problem. ``status`` is the HTTP status the dashboard should answer with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_name(name: str) -> str:
    name = " ".join(str(name or "").split())[:40]
    if not name or any(ord(c) < 32 for c in name):
        raise AuthError("Name is empty")
    if name[0] in "=+-@":            # would be run as a formula when the CSV history is opened in Excel
        raise AuthError("Name cannot start with = + - or @")
    return name


def _hash_pin(pin: str, salt: bytes) -> str:
    return hashlib.scrypt(pin.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------
class OperatorStore:
    def __init__(self, directory: Path, clock: Callable[[], float] = time.time):
        self.path = Path(directory) / "operators.json"
        self._clock = clock
        self._lock = threading.RLock()
        self._failures: dict[str, tuple[int, float]] = {}      # name.lower() -> (count, locked_until)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    # -- file helpers
    def _load(self) -> list[dict]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8")).get("operators", [])
        except FileNotFoundError:
            return []
        except (ValueError, OSError) as exc:
            raise AuthError(f"Operator file {self.path} is unreadable: {exc}", 500)

    def _save(self, operators: list[dict]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"operators": operators}, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    @staticmethod
    def _public(op: dict) -> dict:
        return {"name": op["name"], "role": op["role"], "active": op.get("active", True),
                "created_at": op.get("created_at", "")}

    def _find(self, operators: list[dict], name: str) -> Optional[dict]:
        key = str(name or "").strip().lower()
        return next((o for o in operators if o["name"].lower() == key), None)

    # -- queries
    def has_any(self) -> bool:
        return bool(self._load())

    def list(self) -> list[dict]:
        return [self._public(o) for o in self._load()]

    def active_names(self) -> list[str]:
        return sorted((o["name"] for o in self._load() if o.get("active", True)), key=str.lower)

    # -- changes
    def add(self, name: str, pin: str, role: str = "operator") -> dict:
        name = _clean_name(name)
        if role not in ROLES:
            raise AuthError(f"Role must be one of: {', '.join(ROLES)}")
        if not PIN_RE.match(pin or ""):
            raise AuthError("PIN must be 4 to 8 digits")
        with self._lock:
            operators = self._load()
            if self._find(operators, name):
                raise AuthError(f"Operator '{name}' already exists", 409)
            salt = secrets.token_bytes(16)
            op = {"name": name, "role": role, "active": True, "salt": salt.hex(),
                  "pin_hash": _hash_pin(pin, salt), "created_at": _iso(self._clock())}
            operators.append(op)
            self._save(operators)
            return self._public(op)

    def set_pin(self, name: str, pin: str) -> None:
        if not PIN_RE.match(pin or ""):
            raise AuthError("PIN must be 4 to 8 digits")
        with self._lock:
            operators = self._load()
            op = self._find(operators, name)
            if not op:
                raise AuthError("No such operator", 404)
            salt = secrets.token_bytes(16)
            op["salt"], op["pin_hash"] = salt.hex(), _hash_pin(pin, salt)
            self._save(operators)
            self._failures.pop(op["name"].lower(), None)

    def set_active(self, name: str, active: bool) -> None:
        with self._lock:
            operators = self._load()
            op = self._find(operators, name)
            if not op:
                raise AuthError("No such operator", 404)
            if not active and op["role"] == "supervisor" and op.get("active", True):
                others = [o for o in operators if o is not op and o["role"] == "supervisor"
                          and o.get("active", True)]
                if not others:
                    raise AuthError("Cannot disable the last active supervisor")
            op["active"] = bool(active)
            self._save(operators)

    def verify(self, name: str, pin: str) -> dict:
        """Return the operator if name + PIN are right; raise AuthError otherwise.
        Too many wrong PINs lock that name for a minute (a 4-digit PIN is otherwise guessable)."""
        key = str(name or "").strip().lower()
        with self._lock:
            count, locked_until = self._failures.get(key, (0, 0.0))
            now = self._clock()
            if locked_until > now:
                raise AuthError(f"Too many wrong PINs. Try again in {int(locked_until - now) + 1}s.", 429)
            op = self._find(self._load(), name)
            good = False
            if op and op.get("active", True):
                good = hmac.compare_digest(_hash_pin(str(pin or ""), bytes.fromhex(op["salt"])),
                                           op["pin_hash"])
            if not good:
                count += 1
                self._failures[key] = ((0, now + LOCKOUT_SECONDS) if count >= MAX_FAILED_LOGINS
                                       else (count, 0.0))
                raise AuthError("Wrong name or PIN", 401)
            self._failures.pop(key, None)
            return self._public(op)


# ---------------------------------------------------------------------------
# Sessions + shift log
# ---------------------------------------------------------------------------
class ShiftManager:
    def __init__(self, directory: Path, station_id: str, idle_timeout_minutes: float = 30,
                 clock: Callable[[], float] = time.time):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.dir / "shifts.jsonl"
        self.station_id = station_id
        self.idle_timeout = max(0.0, float(idle_timeout_minutes or 0)) * 60
        self._clock = clock
        self._lock = threading.RLock()
        self.store = OperatorStore(self.dir, clock)
        self.current: Optional[dict] = None
        self._recover()

    # -- log file
    def _append(self, record: dict) -> None:
        with self._lock, open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")

    def _records(self) -> list[dict]:
        out = []
        try:
            with open(self.log_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue          # a half-written last line after a crash
        except FileNotFoundError:
            pass
        return out

    def _recover(self) -> None:
        """Close shifts left open by a crash / power cut at their last sign of life."""
        last_seen: dict[str, float] = {}
        ended: set[str] = set()
        for r in self._records():
            if r.get("e") == "end":
                ended.add(r["id"])
            elif "id" in r and "at" in r:
                last_seen[r["id"]] = max(last_seen.get(r["id"], 0.0), r["at"])
        for sid, at in last_seen.items():
            if sid not in ended:
                self._append({"e": "end", "id": sid, "at": at, "reason": "station restarted"})

    # -- session lifecycle
    def login(self, name: str, pin: str) -> tuple[str, dict, Optional[str]]:
        """Check credentials and open a shift.  Returns (token, operator, ended_operator).

        Logging in again as the person already on shift just gives a new token (same shift).
        Anybody else logging in ends the previous shift."""
        op = self.store.verify(name, pin)
        return self.open_session(op)

    def open_session(self, op: dict) -> tuple[str, dict, Optional[str]]:
        with self._lock:
            now = self._clock()
            token = secrets.token_urlsafe(24)
            ended = None
            cur = self.current
            if cur and cur["operator"] == op["name"]:
                cur["token"], cur["last_activity"] = token, now
                return token, op, None
            if cur:
                ended = cur["operator"]
                self._end(f"replaced by {op['name']}")
            sid = "S" + datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
            self.current = {"id": sid, "operator": op["name"], "role": op["role"], "started": now,
                            "last_activity": now, "last_beat": now, "token": token,
                            "ok": 0, "failed": 0, "skipped": 0}
            self._append({"e": "start", "id": sid, "operator": op["name"], "role": op["role"],
                          "station": self.station_id, "at": now})
            return token, op, ended

    def _end(self, reason: str, at: Optional[float] = None) -> None:
        cur, self.current = self.current, None
        if cur:
            self._append({"e": "end", "id": cur["id"], "at": at if at is not None else self._clock(),
                          "reason": reason})

    def logout(self, reason: str = "logout") -> Optional[str]:
        with self._lock:
            name = self.current["operator"] if self.current else None
            self._end(reason)
            return name

    def valid(self, token: Optional[str]) -> bool:
        with self._lock:
            return bool(token and self.current and hmac.compare_digest(token, self.current["token"]))

    def touch(self) -> None:
        with self._lock:
            if self.current:
                self.current["last_activity"] = self._clock()

    def tick(self) -> Optional[str]:
        """Call regularly. Writes the heartbeat and enforces the idle timeout.
        Returns the operator's name when this call ended their shift."""
        with self._lock:
            cur = self.current
            if not cur:
                return None
            now = self._clock()
            if self.idle_timeout and now - cur["last_activity"] > self.idle_timeout:
                self._end("idle timeout", at=cur["last_activity"])
                return cur["operator"]
            if now - cur["last_beat"] >= BEAT_SECONDS:
                cur["last_beat"] = now
                self._append({"e": "beat", "id": cur["id"], "at": now})
            return None

    def record_run(self, result: str) -> None:
        """Tally one finished board on the open shift. result: success | skipped | failed."""
        with self._lock:
            cur = self.current
            if not cur:
                return
            key = {"success": "ok", "skipped": "skipped"}.get(result, "failed")
            cur[key] += 1
            cur["last_activity"] = self._clock()
            self._append({"e": "run", "id": cur["id"], "result": result, "at": cur["last_activity"]})

    # -- views
    def current_info(self) -> Optional[dict]:
        with self._lock:
            cur = self.current
            if not cur:
                return None
            hours = max(0.0, self._clock() - cur["started"]) / 3600
            return {"operator": cur["operator"], "role": cur["role"], "started_at": cur["started"],
                    "now": self._clock(), "ok": cur["ok"], "failed": cur["failed"],
                    "skipped": cur["skipped"],
                    "per_hour": round(cur["ok"] / hours, 1) if hours >= MIN_RATE_HOURS else None}

    def shifts(self, start: float = 0.0, end: float = float("inf"),
               operator: Optional[str] = None) -> list[dict]:
        """Every shift that STARTED inside [start, end), newest first. A shift that runs past
        midnight counts for the day it began."""
        folded: dict[str, dict] = {}
        for r in self._records():
            sid = r.get("id")
            if r.get("e") == "start":
                folded[sid] = {"id": sid, "operator": r["operator"], "station": r.get("station", ""),
                               "started": r["at"], "ended": None, "reason": "", "ok": 0, "failed": 0,
                               "skipped": 0, "seen": r["at"]}
            elif sid in folded:
                s = folded[sid]
                s["seen"] = max(s["seen"], r.get("at", 0))
                if r["e"] == "run":
                    key = {"success": "ok", "skipped": "skipped"}.get(r.get("result"), "failed")
                    s[key] += 1
                elif r["e"] == "end":
                    s["ended"], s["reason"] = r["at"], r.get("reason", "")
        now = self._clock()
        out = []
        for s in folded.values():
            if not (start <= s["started"] < end):
                continue
            if operator and s["operator"].lower() != operator.lower():
                continue
            is_open = s["ended"] is None
            stop = now if is_open else s["ended"]
            hours = max(0.0, stop - s["started"]) / 3600
            out.append({
                "id": s["id"], "operator": s["operator"], "station": s["station"],
                "started_at": _iso(s["started"]), "ended_at": None if is_open else _iso(s["ended"]),
                "open": is_open, "end_reason": s["reason"], "hours": round(hours, 2),
                "ok": s["ok"], "failed": s["failed"], "skipped": s["skipped"],
                "per_hour": round(s["ok"] / hours, 1) if hours >= MIN_RATE_HOURS else None,
                "_hours": hours,
            })
        out.sort(key=lambda s: s["started_at"], reverse=True)
        return out

    def report(self, start: float, end: float, operator: Optional[str] = None) -> dict:
        """Per-operator totals plus the shift list for a date range."""
        shifts = self.shifts(start, end, operator)
        per: dict[str, dict] = {}
        for s in shifts:
            t = per.setdefault(s["operator"], {"operator": s["operator"], "shifts": 0, "_hours": 0.0,
                                               "ok": 0, "failed": 0, "skipped": 0})
            t["shifts"] += 1
            t["_hours"] += s["_hours"]
            for k in ("ok", "failed", "skipped"):
                t[k] += s[k]
        operators = []
        for t in sorted(per.values(), key=lambda t: t["operator"].lower()):
            h = t.pop("_hours")
            t["hours"] = round(h, 2)
            t["per_hour"] = round(t["ok"] / h, 1) if h >= MIN_RATE_HOURS else None
            operators.append(t)
        for s in shifts:
            s.pop("_hours")
        return {"from": _iso(start) if start else None, "to": _iso(end) if end != float("inf") else None,
                "operators": operators, "shifts": shifts}

    @staticmethod
    def _csv_safe(value) -> str:
        """Stop a cell from being run as a spreadsheet formula (an operator named "=cmd|..." ).
        Excel / Sheets treat a leading = + - @ (or tab / CR) as a formula, so prefix a quote."""
        text = "" if value is None else str(value)
        return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text

    @staticmethod
    def shifts_csv(shifts: list[dict]) -> str:
        cols = ["operator", "station", "started_at", "ended_at", "end_reason", "hours", "ok", "failed",
                "skipped", "per_hour"]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(cols)
        for s in shifts:
            w.writerow([ShiftManager._csv_safe(s.get(c)) for c in cols])
        return buf.getvalue()
