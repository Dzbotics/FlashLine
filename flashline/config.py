"""Load a FlashLine YAML config and resolve paths relative to the repo root."""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

# Defaults used when a key is missing from the YAML file.
DEFAULTS: dict[str, Any] = {
    "mode": "demo",
    "station_id": "STATION-01",
    "operator": "operator",
    "tracker": {
        "backend": "local_csv",
        "csv": {"data_dir": "runtime/data", "seed_dir": "data_demo", "extra_columns": {}},
        "reservation_ttl_seconds": 900,
        "pending_queue_limit": 5,
    },
    "firmware": {
        "path": "firmware_demo",
        "version_file": "firmware_demo/version.txt",
        "robot_id_header": "main/robot_id.h",
        "target": "esp32c3",
        "agent_allowlist": ["main/*.c", "main/*.h"],
        "agent_denylist": ["main/robot_id.h", "version.txt", "sdkconfig*", "partitions*.csv",
                           "*CMakeLists.txt"],
    },
    "builder": {"mode": "auto", "idf_path": "", "idf_activate_script": "", "timeout_seconds": 900},
    "gates": {
        "warnings_as_errors": False,
        "require_clean_tree": False,
        "require_version_bump": True,
        "size_headroom_percent": 10,
        "host_test_command": [],
        "forbidden_sdkconfig": ["CONFIG_LOG_DEFAULT_LEVEL_VERBOSE", "CONFIG_LOG_DEFAULT_LEVEL_DEBUG"],
        "claude_review": False,
    },
    "flasher": {
        "type": "simulated",
        "port": "",
        "baud": 460800,
        "fallback_baud": 115200,
        "verify_timeout_seconds": 12,
        "flash_timeout_seconds": 180,
        "after_flash_reset": "watchdog-reset",
        "erase_before_flash": False,
        "simulated": {"fail_first_flash_attempt": False},
    },
    "agents": {"enabled": True, "model": "claude-sonnet-5-5", "max_attempts": 3,
               "auto_approve_patches": False},
    # Operator login + shift tracking. required=false keeps the old behaviour (one fixed
    # operator name, no login) for scripts and tests.
    "auth": {"required": False, "data_dir": "", "idle_timeout_minutes": 30},
    "ui": {"host": "127.0.0.1", "port": 8765},
    "runtime_dir": "runtime",
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Config(dict):
    """A dict with helpers. Access like cfg["tracker"]["csv"]["data_dir"]."""

    def path(self, rel: str | os.PathLike) -> Path:
        """Resolve a config path relative to the repo root (absolute paths kept)."""
        p = Path(os.path.expandvars(os.path.expanduser(str(rel))))
        return p if p.is_absolute() else (REPO_ROOT / p)

    @property
    def is_production(self) -> bool:
        return self.get("mode") == "production"

    @property
    def runtime_dir(self) -> Path:
        d = self.path(self.get("runtime_dir", "runtime"))
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def auth_dir(self) -> Path:
        """Operator accounts + shift log. Defaults to <runtime_dir>/auth."""
        configured = (self.get("auth") or {}).get("data_dir")
        return self.path(configured) if configured else self.runtime_dir / "auth"

    @property
    def firmware_dir(self) -> Path:
        return self.path(self["firmware"]["path"])


def load_config(path: str | os.PathLike) -> Config:
    p = Path(path)
    if not p.is_absolute() and not p.exists():
        p = REPO_ROOT / p
    with open(p, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    cfg = Config(_merge(DEFAULTS, data))
    cfg["_config_file"] = str(p)
    return cfg
