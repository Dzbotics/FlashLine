"""Tiny thread-safe publish/subscribe bus.

The orchestrator publishes events; the dashboard (WebSocket) subscribes.
Event shape: {"type": str, "ts": float, "data": dict}

Types published by the orchestrator:
  "state"    data = Station.snapshot()          (full status, every transition)
  "log"      data = {"level": "info|warn|error", "msg": str, "run_id": str}
  "tracker"  data = {}                          (robot table changed; re-fetch)
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable

from .credentials import redact

Subscriber = Callable[[dict], None]


class EventBus:
    def __init__(self, history: int = 300):
        self._subs: list[Subscriber] = []
        self._lock = threading.Lock()
        self.history: deque = deque(maxlen=history)

    def subscribe(self, fn: Subscriber) -> Callable[[], None]:
        """Register a callback. Returns an unsubscribe function.
        Callbacks run on the publisher's thread: keep them fast and non-blocking
        (e.g. loop.call_soon_threadsafe(queue.put_nowait, event))."""
        with self._lock:
            self._subs.append(fn)

        def _unsub():
            with self._lock:
                if fn in self._subs:
                    self._subs.remove(fn)
        return _unsub

    def publish(self, type_: str, data: dict | None = None) -> dict:
        data = data or {}
        if type_ == "log" and isinstance(data.get("msg"), str):
            data = {**data, "msg": redact(data["msg"])}     # secrets never reach the screen or history
        event = {"type": type_, "ts": time.time(), "data": data}
        with self._lock:
            if type_ == "log":
                self.history.append(event)
            subs = list(self._subs)
        for fn in subs:
            try:
                fn(event)
            except Exception:  # a broken subscriber must never stop the station
                pass
        return event

    def recent_logs(self) -> list[dict]:
        with self._lock:
            return list(self.history)
