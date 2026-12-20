"""USB watcher: polls the flasher's port list and emits connect / remove events.

Only calls `flasher.list_ports()` (never identify), so it can never fight the
orchestrator for the serial port.

    w = Watcher(flasher, on_connect=..., on_remove=...)
    w.start()
    ...
    w.pause()    # orchestrator is flashing/verifying: the board will vanish and
    w.resume()   # re-appear on its own, so suppress events and resync afterwards
    w.stop()
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional


class Watcher:
    def __init__(self, flasher, on_connect: Callable[[str], None], on_remove: Callable[[str], None],
                 interval: float = 1.0, debounce: float = 1.0):
        self.flasher = flasher
        self.on_connect = on_connect
        self.on_remove = on_remove
        self.interval = interval
        self.debounce = debounce
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._lock = threading.Lock()
        self._first_seen: dict[str, float] = {}   # port -> when it first appeared (not yet announced)
        self._announced: set[str] = set()         # ports we told the orchestrator about

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="flashline-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=self.interval + 2)

    def pause(self) -> None:
        """Suppress events (call while flashing/verifying; the board re-enumerates by itself)."""
        self._paused.set()

    def resume(self) -> None:
        """Resume events and resync with the ports present right now.

        - A port announced before the pause and still present stays "known", so the board
          that was just flashed does not trigger a second `on_connect`.
        - A port announced before the pause that is gone now triggers `on_remove`.
        - A port that appeared during the pause restarts its debounce timer.
        """
        gone: list[str] = []
        with self._lock:
            try:
                present = set(self.flasher.list_ports())
            except Exception:
                present = set()
            gone = sorted(self._announced - present)
            self._announced &= present
            self._first_seen = {p: t for p, t in self._first_seen.items() if p in present}
            now = time.monotonic()
            for p in present - self._announced:
                self._first_seen.setdefault(p, now)
        self._paused.clear()
        for port in gone:
            self.on_remove(port)

    # ----------------------------------------------------------------- loop
    def _run(self) -> None:
        while not self._stop.is_set():
            if not self._paused.is_set():
                try:
                    self._poll_once()
                except Exception:
                    pass          # a flaky serial enumeration must never kill the watcher
            self._stop.wait(self.interval)

    def _poll_once(self) -> None:
        present = set(self.flasher.list_ports())
        now = time.monotonic()
        to_connect: list[str] = []
        to_remove: list[str] = []
        with self._lock:
            if self._paused.is_set():
                return
            for port in present:
                if port in self._announced:
                    continue
                first = self._first_seen.setdefault(port, now)
                if now - first >= self.debounce:
                    self._announced.add(port)
                    self._first_seen.pop(port, None)
                    to_connect.append(port)
            for port in list(self._first_seen):          # flickered away before debounce: forget
                if port not in present:
                    del self._first_seen[port]
            for port in list(self._announced):
                if port not in present:
                    self._announced.discard(port)
                    to_remove.append(port)
        for port in to_connect:
            self.on_connect(port)
        for port in to_remove:
            self.on_remove(port)
