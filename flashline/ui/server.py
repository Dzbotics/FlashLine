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
    station.target_version           firmware version the station builds
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from flashline.versioning import Version

# The HTML/CSS/JS live next to this file. No build step, no CDN.
STATIC_DIR = Path(__file__).parent / "static"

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


def create_app(station) -> FastAPI:
    """Build the FastAPI app bound to one Station instance."""
    app = FastAPI(title="FlashLine dashboard", docs_url=None, redoc_url=None)

    # ---- pages & static files ------------------------------------------------
    @app.get("/", include_in_schema=False)
    def index():
        # no-cache so edits to the HTML/JS show up on a plain refresh
        return FileResponse(STATIC_DIR / "index.html",
                            headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    # ---- read-only JSON ------------------------------------------------------
    # Plain `def` endpoints run in a worker thread, so slow tracker I/O
    # (CSV today, Google Sheets tomorrow) never blocks the event loop.
    @app.get("/api/state")
    def api_state():
        return station.snapshot()

    @app.get("/api/robots")
    def api_robots():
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

    @app.get("/api/events")
    def api_events(robot_number: Optional[int] = None, mac: Optional[str] = None):
        """Flash history, optionally filtered to one robot."""
        return station.tracker.list_events(robot_number=robot_number, mac=mac)

    @app.get("/api/logs")
    def api_logs():
        return station.bus.recent_logs()

    # ---- commands ------------------------------------------------------------
    @app.post("/api/respond")
    def api_respond(body: RespondBody):
        """Operator clicked a button on an amber prompt."""
        ok = station.respond(body.prompt_id, body.choice)
        if not ok:
            # stale prompt id (already answered / timed out) or unknown choice
            raise HTTPException(status_code=409, detail="No matching open prompt")
        return {"ok": True}

    def _require_simulator():
        if station.snapshot().get("flasher") != "simulated":
            raise HTTPException(status_code=400,
                                detail="Simulator is only available with flasher.type: simulated")

    @app.post("/api/sim/plug")
    def api_sim_plug(body: PlugBody):
        _require_simulator()
        try:
            port = station.simulate_plug(mac=body.mac, flaky=body.flaky)
        except Exception as e:  # e.g. station is busy with another board
            raise HTTPException(status_code=409, detail=str(e))
        return {"ok": True, "port": port}

    @app.post("/api/sim/unplug")
    def api_sim_unplug():
        _require_simulator()
        station.simulate_unplug()
        return {"ok": True}

    @app.post("/api/operator")
    def api_operator(body: OperatorBody):
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Operator name is empty")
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
        # Keep the dashboard talking JSON even when something unexpected breaks.
        return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {exc}"})

    return app


def serve(station) -> None:
    """Run the dashboard (blocking) on the host/port from the config."""
    import uvicorn

    ui_cfg = (station.cfg or {}).get("ui", {}) or {}
    host = ui_cfg.get("host", "127.0.0.1")
    port = int(ui_cfg.get("port", 8765))
    uvicorn.run(create_app(station), host=host, port=port, log_level="warning")
