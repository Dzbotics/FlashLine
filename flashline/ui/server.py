"""FlashLine operator dashboard: a small FastAPI app that wraps a Station.

The Station (flashline/orchestrator.py) does all the
real work. This file is only a thin web layer:

    browser  <--HTTP / WebSocket-->  this app  <--method calls-->  Station

* REST endpoints return JSON (state, robots, history, logs) or send a command
  (answer a prompt, plug a simulated board, change the operator).
* ``/ws`` pushes every event from the Station's EventBus to the browser, so the
  dashboard updates instantly without polling.

The Station contract this file relies on (see plan.md section 7):

    station.cfg                      config dict  (cfg["ui"]["host"/"port"], cfg["mode"])
    station.bus                      EventBus     (subscribe(), recent_logs())
    station.tracker                  Tracker      (list_robots(), columns(), ...)
    station.snapshot()               current status dict
    station.respond(prompt_id, choice) -> bool
    station.simulate_plug(mac=None, flaky=False) -> str
    station.simulate_unplug()
    station.set_operator(name)
    station.emergency_stop() -> bool  (False when nothing was running)
    station.target_version           firmware version the station builds
    station.auth_required, station.shifts, station.login(), station.logout(), station.operator
                                     operator login + shift tracking (flashline/shifts.py)
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from flashline.credentials import redact
from flashline.shifts import ROLES, AuthError
from flashline.versioning import Version

# The HTML/CSS/JS live next to this file. No build step, no CDN.
STATIC_DIR = Path(__file__).parent / "static"
SESSION_COOKIE = "fl_session"

log = logging.getLogger("flashline.ui")

# Sent with every response. The dashboard has no inline scripts, no CDN and no iframes,
# so the policy can be strict: even an injected <script> would not run.
SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                                "img-src 'self' data:; font-src 'self'; connect-src 'self' ws: wss:; "
                                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "::1", "[::1]")


def is_loopback(host: str) -> bool:
    """True for 127.x, ::1 and 'localhost'."""
    host = (host or "").strip().strip("[]")
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# Max events buffered per browser. If a tab stalls we drop its oldest news
# rather than let memory grow; the dashboard re-syncs from /api/state anyway.
WS_QUEUE_SIZE = 500


# ---------------------------------------------------------------------------
# Request bodies (validated by pydantic)
# ---------------------------------------------------------------------------
class RespondBody(BaseModel):
    prompt_id: str
    choice: str


class PlugBody(BaseModel):
    mac: Optional[str] = None   # None = a brand-new random board
    flaky: bool = False         # simulate a bad USB connection


class OperatorBody(BaseModel):
    name: str


class LoginBody(BaseModel):
    name: str
    pin: str


class NewOperatorBody(BaseModel):
    name: str
    pin: str
    role: str = "operator"


class PinBody(BaseModel):
    pin: str


class ActiveBody(BaseModel):
    active: bool


class RobotRef(BaseModel):
    """Which robot row to change. Give the number and the MAC (the MAC tells apart
    rows that share a number); at least one is required."""
    robot_number: str = ""
    mac: str = ""


class RetireBody(RobotRef):
    retired: bool = True    # False = bring it back into service


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _is_outdated(firmware_version: Any, target_version: Any) -> bool:
    """True if a robot's firmware is older than the station's target.

    Bad / empty values (hand-edited CSV!) never raise: they count as "not
    outdated" so one broken row cannot take the dashboard down.
    """
    try:
        return Version(firmware_version) < Version(target_version)
    except Exception:
        return False


def _day_range(date_from: Optional[str], date_to: Optional[str]) -> tuple[float, float]:
    """'YYYY-MM-DD' .. 'YYYY-MM-DD' (inclusive, LOCAL time) -> epoch seconds [start, end)."""
    try:
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        start = datetime.strptime(date_from, "%Y-%m-%d") if date_from else today
        end = (datetime.strptime(date_to, "%Y-%m-%d") if date_to else today) + timedelta(days=1)
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must look like 2026-12-31")
    return start.timestamp(), end.timestamp()


def create_app(station) -> FastAPI:
    """Build the FastAPI app bound to one Station instance."""
    app = FastAPI(title="FlashLine dashboard", docs_url=None, redoc_url=None, openapi_url=None)

    # ---- who may talk to us ------------------------------------------------------
    # Host header check: blocks DNS-rebinding (a web page re-pointing its own name at
    # 127.0.0.1 to read this dashboard). Only names the operator expects are served.
    ui_cfg = (station.cfg or {}).get("ui", {}) or {}
    allowed_hosts = list(LOOPBACK_NAMES) + [str(h) for h in (ui_cfg.get("allowed_hosts") or [])]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts + ["testserver"])

    def _origin_ok(origin: Optional[str]) -> bool:
        if not origin:                    # not a browser cross-site request (curl, our own app window)
            return True
        host = (urlsplit(origin).hostname or "").lower()
        return host in {h.strip("[]").lower() for h in allowed_hosts} or host == "testserver"

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _origin_ok(request.headers.get("origin")):
            return JSONResponse(status_code=403, content={"detail": "Cross-site request refused"})
        response = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        return response

    # ---- pages & static files ------------------------------------------------
    @app.get("/", include_in_schema=False)
    def index():
        # no-cache so edits to the HTML/JS show up on a plain refresh
        return FileResponse(STATIC_DIR / "index.html",
                            headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    # ---- login -------------------------------------------------------------
    # One station = one person at the keyboard, so there is one active session. The
    # browser holds its token in an httpOnly cookie; every command checks it.
    def _auth_error(exc: AuthError) -> HTTPException:
        return HTTPException(status_code=exc.status, detail=str(exc))

    def session(request: Request) -> Optional[dict]:
        """Dependency: the logged-in operator (None when login is not required).
        Any authenticated request also counts as activity for the idle timeout."""
        if not station.auth_required:
            return None
        if not station.shifts.valid(request.cookies.get(SESSION_COOKIE)):
            raise HTTPException(status_code=401, detail="Please log in")
        station.shifts.touch()
        return station.shifts.current_info()

    def supervisor(user: Optional[dict] = Depends(session)) -> dict:
        if not user or user["role"] != "supervisor":
            raise HTTPException(status_code=403, detail="Supervisor only")
        return user

    def supervisor_if_login(user: Optional[dict] = Depends(session)) -> Optional[dict]:
        """Destructive actions: a supervisor when login is on; anyone at the station when it is off."""
        if station.auth_required and (not user or user["role"] != "supervisor"):
            raise HTTPException(status_code=403, detail="Supervisor only")
        return user

    def _set_cookie(response: Response, token: str) -> None:
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict", max_age=14 * 24 * 3600)

    @app.get("/api/auth/status")
    def auth_status(request: Request):
        info = station.shifts.current_info()
        mine = station.auth_required and station.shifts.valid(request.cookies.get(SESSION_COOKIE))
        return {"required": station.auth_required,
                "setup_needed": station.auth_required and not station.shifts.store.has_any(),
                "operators": station.shifts.store.active_names() if station.auth_required else [],
                "logged_in": bool(mine) or not station.auth_required,
                "operator": info["operator"] if mine else (station.operator if not station.auth_required else None),
                "role": info["role"] if mine else None}

    @app.post("/api/auth/setup")
    def auth_setup(body: LoginBody, request: Request, response: Response):
        """First run only: create the supervisor account. Only from this computer."""
        if request.client and request.client.host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(status_code=403, detail="First-time setup must be done on the station itself")
        try:
            _set_cookie(response, station.setup_first_supervisor(body.name, body.pin))
        except AuthError as exc:
            raise _auth_error(exc)
        return {"ok": True}

    @app.post("/api/auth/login")
    def auth_login(body: LoginBody, response: Response):
        try:
            _set_cookie(response, station.login(body.name, body.pin))
        except AuthError as exc:
            raise _auth_error(exc)
        return {"ok": True}

    @app.post("/api/auth/logout")
    def auth_logout(response: Response, user: Optional[dict] = Depends(session)):
        try:
            station.logout()
        except AuthError as exc:
            raise _auth_error(exc)
        response.delete_cookie(SESSION_COOKIE)
        return {"ok": True}

    @app.post("/api/auth/ping")
    def auth_ping(user: Optional[dict] = Depends(session)):
        """The page sends this while the operator is clicking / typing (keeps the shift alive)."""
        return {"ok": True}

    # ---- operator accounts (supervisor) -----------------------------------
    @app.get("/api/operators")
    def operators_list(user: dict = Depends(supervisor)):
        return {"roles": list(ROLES), "operators": station.shifts.store.list()}

    @app.post("/api/operators")
    def operators_add(body: NewOperatorBody, user: dict = Depends(supervisor)):
        try:
            return station.shifts.store.add(body.name, body.pin, body.role)
        except AuthError as exc:
            raise _auth_error(exc)

    @app.post("/api/operators/{name}/pin")
    def operators_pin(name: str, body: PinBody, user: dict = Depends(supervisor)):
        try:
            station.shifts.store.set_pin(name, body.pin)
        except AuthError as exc:
            raise _auth_error(exc)
        return {"ok": True}

    @app.post("/api/operators/{name}/active")
    def operators_active(name: str, body: ActiveBody, user: dict = Depends(supervisor)):
        try:
            station.shifts.store.set_active(name, body.active)
        except AuthError as exc:
            raise _auth_error(exc)
        return {"ok": True}

    # ---- shift reports ------------------------------------------------------
    # A supervisor sees everyone; an operator only sees their own shifts.
    def _report_scope(user: Optional[dict]) -> Optional[str]:
        if not station.auth_required:
            raise HTTPException(status_code=400, detail="Operator login is not enabled in this config")
        return None if user["role"] == "supervisor" else user["operator"]

    @app.get("/api/report")
    def report(date_from: Optional[str] = None, date_to: Optional[str] = None,
               user: Optional[dict] = Depends(session)):
        start, end = _day_range(date_from, date_to)
        return station.shifts.report(start, end, _report_scope(user))

    @app.get("/api/report.csv")
    def report_csv(date_from: Optional[str] = None, date_to: Optional[str] = None,
                   user: Optional[dict] = Depends(session)):
        start, end = _day_range(date_from, date_to)
        rows = station.shifts.report(start, end, _report_scope(user))["shifts"]
        return Response(station.shifts.shifts_csv(rows), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="flashline_shifts.csv"'})

    # ---- read-only JSON ------------------------------------------------------
    # Plain `def` endpoints run in a worker thread, so slow tracker I/O
    # (CSV today, Google Sheets tomorrow) never blocks the event loop.
    @app.get("/api/state")
    def api_state(user: Optional[dict] = Depends(session)):
        return station.snapshot()

    @app.get("/api/robots")
    def api_robots(user: Optional[dict] = Depends(session)):
        tracker = station.tracker
        target = getattr(station, "target_version", None)
        robots = []
        for row in tracker.list_robots():
            row = dict(row)  # never mutate the tracker's own data
            # Computed field (not a CSV column): firmware older than the target?
            row["outdated"] = _is_outdated(row.get("firmware_version"), target)
            robots.append(row)
        return {
            "columns": tracker.columns(),
            "robots": robots,
            "integrity_issues": tracker.validate(),
            "reservations": tracker.list_reservations(),
            "target_version": target,
        }

    # ---- edit the registry (retire / delete) -----------------------------------
    def _change_robot(action: str, body: RobotRef, user: Optional[dict], fn):
        """Shared guard + audit trail for registry edits.

        Refused while a board is running (the run would write its row back at
        RECORD). Flash history is kept; one audit event records who did what."""
        if not (body.robot_number.strip() or body.mac.strip()):
            raise HTTPException(status_code=400, detail="Say which robot (number or MAC)")
        if station.busy:
            raise HTTPException(status_code=409, detail="A board is being processed. Wait for it to finish (or press STOP).")
        try:
            row = fn()
        except KeyError:
            raise HTTPException(status_code=404, detail="No such robot")
        who = user["operator"] if user else station.operator
        station.tracker.append_event({
            "run_id": f"admin-{int(time.time())}", "robot_number": row.get("robot_number", ""),
            "mac": row.get("mac", ""), "from_version": row.get("firmware_version", ""),
            "to_version": "", "result": action, "reason_code": "",
            "operator": who, "station_id": (station.cfg or {}).get("station_id", ""),
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        station._log("warn", f"{who}: robot #{row.get('robot_number') or '?'} {action}")
        station.bus.publish("tracker", {})
        return {"ok": True, "robot_number": row.get("robot_number", "")}

    @app.post("/api/robots/retire")
    def api_robot_retire(body: RetireBody, user: Optional[dict] = Depends(session)):
        """Mark a robot retired (never flashed again), or bring it back to active."""
        status, action = ("retired", "retired") if body.retired else ("active", "reactivated")
        return _change_robot(action, body, user,
                             lambda: station.tracker.set_status(body.robot_number, body.mac, status))

    @app.post("/api/robots/delete")
    def api_robot_delete(body: RobotRef, user: Optional[dict] = Depends(supervisor_if_login)):
        """Remove a robot from the registry. Its flash history stays in the event log."""
        return _change_robot("deleted", body, user,
                             lambda: station.tracker.delete_robot(body.robot_number, body.mac))

    @app.get("/api/events")
    def api_events(robot_number: Optional[int] = None, mac: Optional[str] = None,
                   user: Optional[dict] = Depends(session)):
        """Flash history, optionally filtered to one robot."""
        return station.tracker.list_events(robot_number=robot_number, mac=mac)

    @app.get("/api/logs")
    def api_logs(user: Optional[dict] = Depends(session)):
        return station.bus.recent_logs()

    # ---- commands ------------------------------------------------------------
    @app.post("/api/respond")
    def api_respond(body: RespondBody, user: Optional[dict] = Depends(session)):
        """Operator clicked a button on an amber prompt."""
        ok = station.respond(body.prompt_id, body.choice)
        if not ok:
            # stale prompt id (already answered / timed out) or unknown choice
            raise HTTPException(status_code=409, detail="No matching open prompt")
        return {"ok": True}

    @app.post("/api/stop")
    def api_stop(user: Optional[dict] = Depends(session)):
        """Operator pressed the emergency STOP button."""
        stopped = station.emergency_stop()
        return {"ok": True, "stopped": stopped}

    def _require_simulator():
        if station.snapshot().get("flasher") != "simulated":
            raise HTTPException(status_code=400,
                                detail="Simulator is only available with flasher.type: simulated")

    @app.post("/api/sim/plug")
    def api_sim_plug(body: PlugBody, user: Optional[dict] = Depends(session)):
        _require_simulator()
        try:
            port = station.simulate_plug(mac=body.mac, flaky=body.flaky)
        except Exception as e:  # e.g. station is busy with another board
            raise HTTPException(status_code=409, detail=str(e))
        return {"ok": True, "port": port}

    @app.post("/api/sim/unplug")
    def api_sim_unplug(user: Optional[dict] = Depends(session)):
        _require_simulator()
        station.simulate_unplug()
        return {"ok": True}

    @app.post("/api/operator")
    def api_operator(body: OperatorBody):
        if station.auth_required:
            raise HTTPException(status_code=400, detail="The operator is whoever is logged in")
        name = body.name.strip()
        if not name or name[0] in "=+-@" or len(name) > 40:
            raise HTTPException(status_code=400, detail="Operator name is empty, too long, or starts with = + - @")
        station.set_operator(name)
        return {"ok": True, "operator": name}

    # ---- live updates --------------------------------------------------------
    @app.websocket("/ws")
    async def ws_events(ws: WebSocket):
        """Push every EventBus event to this browser as a JSON message.

        The bus calls our callback on the *publisher's thread* (the station
        worker), but WebSockets live on the asyncio loop. The bridge is
        ``loop.call_soon_threadsafe``: the callback hands the event to the loop,
        which puts it on a per-client asyncio.Queue that this coroutine drains.
        """
        if not _origin_ok(ws.headers.get("origin")):
            await ws.close(code=1008)                     # cross-site page: refuse
            return
        if station.auth_required and not station.shifts.valid(ws.cookies.get(SESSION_COOKIE)):
            await ws.close(code=1008)                     # not logged in: no live data
            return
        await ws.accept()
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=WS_QUEUE_SIZE)

        def _enqueue(event: dict) -> None:
            # Runs ON the event loop (scheduled below), so QueueFull handling is safe.
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass  # slow client: drop; it re-syncs on the next "state" event

        def on_event(event: dict) -> None:
            # Runs on the publisher's thread. Keep it tiny and non-blocking.
            try:
                loop.call_soon_threadsafe(_enqueue, event)
            except RuntimeError:
                pass  # loop already closed (server shutting down)

        unsubscribe = station.bus.subscribe(on_event)
        try:
            # Initial state so a freshly opened tab is correct immediately.
            snap = await asyncio.to_thread(station.snapshot)
            await ws.send_json({"type": "state", "ts": time.time(), "data": snap})
            while True:
                await ws.send_json(await queue.get())
        except (WebSocketDisconnect, RuntimeError):
            pass  # browser closed the tab / connection dropped
        finally:
            unsubscribe()  # always stop feeding a dead client

    @app.exception_handler(Exception)
    async def unhandled(_request, exc: Exception):
        # Keep the dashboard talking JSON even when something unexpected breaks. The
        # details (file paths, internals) stay in the station log, not in the browser.
        log.error("Unhandled error: %s", redact(f"{type(exc).__name__}: {exc}"), exc_info=exc)
        return JSONResponse(status_code=500, content={"detail": "Internal error. See the station log."})

    return app


def check_bind(cfg: dict) -> None:
    """Refuse to expose the dashboard to the network without operator login.

    The dashboard can flash robots and edit the registry. On 127.0.0.1 only this computer
    reaches it; on any other address anybody on the network would, so login is mandatory."""
    ui = cfg.get("ui", {}) or {}
    host = str(ui.get("host", "127.0.0.1"))
    if not is_loopback(host) and not (cfg.get("auth", {}) or {}).get("required"):
        raise RuntimeError(f"ui.host is {host!r} (reachable from the network) but auth.required is false. "
                           "Turn operator login on, or bind to 127.0.0.1.")


def serve(station) -> None:
    """Run the dashboard (blocking) on the host/port from the config."""
    import uvicorn

    ui_cfg = (station.cfg or {}).get("ui", {}) or {}
    host = ui_cfg.get("host", "127.0.0.1")
    port = int(ui_cfg.get("port", 8765))
    check_bind(station.cfg or {})
    uvicorn.run(create_app(station), host=host, port=port, log_level="warning", server_header=False)
