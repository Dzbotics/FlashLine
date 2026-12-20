"""Tracker factory. Add new backends here."""
from __future__ import annotations

from .base import Tracker, ROBOT_COLUMNS, EVENT_COLUMNS  # noqa: F401
from .local_csv import LocalCsvTracker


def make_tracker(cfg) -> Tracker:
    backend = cfg["tracker"]["backend"]
    if backend == "local_csv":
        c = cfg["tracker"]["csv"]
        seed = c.get("seed_dir") or None
        return LocalCsvTracker(
            data_dir=cfg.path(c["data_dir"]),
            seed_dir=cfg.path(seed) if seed else None,
            extra_columns=c.get("extra_columns") or {},
        )
    # To add a backend (Google Sheets, Firestore, ...):
    #   1. create flashline/tracker/<name>.py with a class subclassing Tracker
    #   2. add an `elif backend == "<name>":` branch here
    raise ValueError(f"Unknown tracker backend: {backend!r} (only 'local_csv' ships today)")
