"""FlashLine MCP server: lets Claude (Desktop / Code) answer questions about the
robot fleet and plan releases, over stdio.

    python -m flashline.mcp_server --config config/demo.yaml

Safety model (plan section 9):
  * Read tools are free.
  * Nothing here touches hardware or bypasses a gate. Flashing only ever happens
    at the station, through the pipeline.
  * `register_robot` only reserves a number when confirm=True.
  * `start_release` is DRY-RUN ONLY. Even with confirm=True it merely writes a
    release-plan JSON file for the station operator.
  * `explain_failure` runs the debugger agent in READ-ONLY mode (diagnosis, no patch).

IMPORTANT: this is a stdio server - never print() to stdout (it would corrupt the
protocol). Use `logging` (stderr) if you need diagnostics.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

try:                                    # mcp >= 2.0 renamed FastMCP to MCPServer
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:                     # mcp 1.x
    from mcp.server.fastmcp import FastMCP

from . import registry
from .agents.debugger import DebuggerAgent, trim_log
from .config import Config, load_config
from .models import DecisionKind, normalize_mac
from .tracker import make_tracker
from .versioning import Version, is_valid_version, read_version_file

log = logging.getLogger("flashline.mcp")

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")   # run ids become file names: no slashes
_MAX_FILE_BYTES = 40_000                              # per firmware file sent to the agent


# =============================================================================
# Server construction (a function so tests / other code can build one)
# =============================================================================
def build_server(cfg: Config) -> FastMCP:
    mcp = FastMCP("flashline")
    tracker = make_tracker(cfg)

    # ---- small helpers ---------------------------------------------------------
    def latest_version() -> str:
        return read_version_file(cfg.path(cfg["firmware"]["version_file"]))

    def mac_or_error(mac: str) -> tuple[Optional[str], Optional[str]]:
        try:
            return normalize_mac(mac), None
        except ValueError as e:
            return None, f"That doesn't look like a valid MAC address ({e}). Expected AA:BB:CC:DD:EE:FF."

    def version_or_error(v: str) -> Optional[str]:
        return None if is_valid_version(v) else f"{v!r} is not a valid semantic version (e.g. 1.2.0)."

    # ---- read tools ---------------------------------------------------------------
    @mcp.tool()
    def list_robots(filter: str = "") -> Any:
        """List robots with their firmware version and status.

        `filter` is optional free text; a robot is kept if ANY column contains it
        (case-insensitive), e.g. "failed_flash", "v1.0", "AA:BB", "batch-3".
        """
        rows = tracker.list_robots()
        needle = (filter or "").strip().lower()
        if needle:
            rows = [r for r in rows if any(needle in str(v).lower() for v in r.values())]
        return {"count": len(rows), "robots": rows}

    @mcp.tool()
    def get_robot_by_mac(mac: str) -> Any:
        """Look up a robot by its MAC address (any common format is accepted)."""
        norm, err = mac_or_error(mac)
        if err:
            return err
        rows = tracker.get_by_mac(norm)
        if not rows:
            return f"No robot is registered with MAC {norm}."
        if len(rows) > 1:
            return {"warning": "DUPLICATE MAC in the tracker - this is an integrity problem "
                               "that needs a human; the station will refuse to flash it.",
                    "robots": rows}
        return rows[0]

    @mcp.tool()
    def list_outdated(latest_version: str = "") -> Any:
        """Which robots are behind? Compares each robot's recorded firmware version
        with `latest_version` (default: the version in the firmware's version file)."""
        try:
            target = latest_version.strip() or read_version_file(cfg.path(cfg["firmware"]["version_file"]))
        except (OSError, ValueError) as e:
            return f"Could not determine the latest version: {e}"
        bad = version_or_error(target)
        if bad:
            return bad
        tv = Version(target)
        outdated, current, ahead, unknown = [], [], [], []
        for r in tracker.list_robots():
            fv = (r.get("firmware_version") or "").strip()
            try:
                v = Version(fv)
            except ValueError:
                unknown.append(r)
                continue
            (outdated if v < tv else ahead if v > tv else current).append(r)
        return {"latest_version": str(tv),
                "outdated": outdated,
                "up_to_date_count": len(current),
                "newer_than_latest": ahead,
                "no_valid_version_recorded": unknown}

    @mcp.tool()
    def get_flash_history(robot_number: int) -> Any:
        """Every flash attempt recorded for a robot number, oldest first."""
        if not tracker.get_by_number(robot_number):
            return f"There is no robot #{robot_number} in the tracker."
        events = tracker.list_events(robot_number=robot_number)
        return {"robot_number": robot_number, "count": len(events), "events": events}

    @mcp.tool()
    def integrity_report() -> Any:
        """Check the tracker for problems (duplicate MACs, duplicate robot numbers).
        The station refuses to flash robots with integrity problems."""
        issues = tracker.validate()
        return {"ok": not issues, "issues": issues, "robot_count": len(tracker.list_robots())}

    # ---- write-ish tools (confirmation gated) ---------------------------------------
    @mcp.tool()
    def register_robot(mac: str, confirm: bool = False) -> Any:
        """Reserve a robot number for a new board.

        Without confirm=True this is a DRY RUN that only says what would happen.
        With confirm=True a number is reserved. The robot is NOT recorded until the
        board is actually flashed at the station - reservations expire if unused.
        """
        norm, err = mac_or_error(mac)
        if err:
            return err
        try:
            decision = registry.decide(tracker, norm, latest_version())
        except (OSError, ValueError) as e:
            return f"Could not evaluate this board: {e}"
        if decision.kind != DecisionKind.NEW_UNIT:
            return {"would_reserve": False, "decision": decision.kind.value,
                    "robot_number": decision.robot_number, "reason": decision.reason}
        if not confirm:
            return {"dry_run": True, "would_reserve": True, "mac": norm,
                    "message": "This MAC is new. Call again with confirm=True to reserve the next "
                               "robot number. The board still has to be flashed at the station "
                               "before the record is committed."}
        run_id = "MCP-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        try:
            number = tracker.reserve(norm, run_id, int(cfg["tracker"].get("reservation_ttl_seconds", 900)))
        except Exception as e:
            return f"Could not reserve a number: {e}"
        return {"reserved": True, "robot_number": number, "mac": norm, "run_id": run_id,
                "message": f"Reserved robot #{number} for {norm}. Plug the board into the station "
                           "and flash it to commit the record; an unused reservation expires "
                           f"after {cfg['tracker'].get('reservation_ttl_seconds', 900)} s."}

    @mcp.tool()
    def start_release(target_version: str, robots: Optional[list[int]] = None, confirm: bool = False) -> Any:
        """Plan a firmware release. DRY RUN ONLY: nothing is flashed.

        Lists which robots would be upgraded, skipped (already on the version) or
        blocked (downgrade / integrity problem). Flashing happens physically at the
        station. With confirm=True a release-plan JSON is saved to runtime/releases/
        for the station operator - still no hardware is touched and no gate is bypassed.
        `robots` optionally restricts the plan to those robot numbers.
        """
        bad = version_or_error(target_version)
        if bad:
            return bad
        rows = tracker.list_robots()
        wanted = set(robots) if robots else None
        if wanted:
            missing = sorted(wanted - {int(r["robot_number"]) for r in rows if str(r.get("robot_number", "")).isdigit()})
            if missing:
                return f"Unknown robot number(s): {', '.join('#' + str(m) for m in missing)}."
        plan: dict[str, list] = {"upgrade": [], "skip": [], "blocked": []}
        for r in rows:
            num = r.get("robot_number")
            if wanted and (not str(num).isdigit() or int(num) not in wanted):
                continue
            try:
                d = registry.decide(tracker, normalize_mac(r.get("mac", "")), target_version)
            except ValueError as e:
                plan["blocked"].append({"robot_number": num, "reason": f"unusable MAC: {e}"})
                continue
            entry = {"robot_number": num, "mac": r.get("mac"), "from": r.get("firmware_version"),
                     "reason": d.reason}
            if d.kind == DecisionKind.UPGRADE:
                plan["upgrade"].append(entry)
            elif d.kind == DecisionKind.SKIP:
                plan["skip"].append(entry)
            else:
                plan["blocked"].append({**entry, "kind": d.kind.value})
        out: dict[str, Any] = {
            "dry_run": True, "target_version": target_version,
            "summary": {k: len(v) for k, v in plan.items()}, **plan,
            "note": "Nothing was flashed. Boards are flashed one at a time, in person, at the "
                    "FlashLine station; every gate still runs for each one.",
        }
        if confirm:
            now = datetime.now(timezone.utc)
            rel_dir = cfg.runtime_dir / "releases"
            rel_dir.mkdir(parents=True, exist_ok=True)
            path = rel_dir / f"release-{now.strftime('%Y%m%dT%H%M%SZ')}-v{target_version.lstrip('v')}.json"
            path.write_text(json.dumps({"created_at": now.isoformat(), "created_by": "mcp",
                                        "target_version": target_version, "plan": plan}, indent=2),
                            encoding="utf-8")
            out["plan_file"] = str(path)
            out["note"] += f" Release plan saved for the operator: {path.name}"
        return out

    # ---- failure explanation ------------------------------------------------------------
    @mcp.tool()
    def explain_failure(run_id: str) -> Any:
        """Explain why a station run failed, using the run journal and flash history.

        Runs the debugger agent in read-only mode (diagnosis only, never a patch).
        Needs ANTHROPIC_API_KEY; without it you get the raw failure summary instead.
        """
        if not _RUN_ID_RE.match(run_id or ""):
            return "Invalid run id (use letters, digits, '.', '_' or '-')."
        journal_file = cfg.runtime_dir / "journal" / f"{run_id}.jsonl"
        entries = _read_journal(journal_file)
        events = [e for e in tracker.list_events() if e.get("run_id") == run_id]
        if not entries and not events:
            return f"No journal or flash events found for run {run_id!r} (looked in {journal_file})."

        summary = _failure_summary(entries, events)
        summary["run_id"] = run_id
        if not DebuggerAgent.available():
            summary["note"] = ("Set ANTHROPIC_API_KEY in the environment of this MCP server to get an "
                               "AI diagnosis. Here is the raw failure summary.")
            return summary

        allow = list(cfg["firmware"].get("agent_allowlist") or [])
        ctx = {
            "reason_code": summary.get("reason_code") or "UNKNOWN",
            "category": summary.get("category") or "unknown",
            "log": trim_log(summary.pop("_log", "")),
            "files": _read_allowed_files(cfg.firmware_dir, allow),
            "allowlist": allow,
            "denylist": list(cfg["firmware"].get("agent_denylist") or []),
            "diff": "", "previous_attempts": [],
            "toolchain": f"ESP-IDF, target {cfg['firmware'].get('target', 'esp32c3')}",
            "read_only": True,
        }
        summary.pop("_log", None)
        summary["diagnosis"] = DebuggerAgent(cfg).diagnose(ctx)
        return summary

    return mcp


# =============================================================================
# explain_failure helpers (read defensively: the journal format is owned by the
# orchestrator and may gain fields)
# =============================================================================
def _read_journal(path: Path) -> list[dict]:
    entries: list[dict] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return entries
    for line in text.splitlines():
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def _failure_summary(entries: list[dict], events: list[dict]) -> dict:
    """Pull reason_code / category / message / log out of the journal, wherever the
    orchestrator put them (top level or inside `data`)."""
    out: dict[str, Any] = {"states": [e.get("state") for e in entries if e.get("state")][-12:]}
    log_parts: list[str] = []
    for e in entries:
        d = e.get("data") if isinstance(e.get("data"), dict) else {}
        for key in ("reason_code", "category", "message"):
            val = d.get(key) or e.get(key)
            if val and (str(e.get("event", "")).lower().find("fail") >= 0 or key not in out):
                out[key] = val
        for lk in ("log_tail", "log", "build_log", "output"):
            if isinstance(d.get(lk), str) and d[lk].strip():
                log_parts.append(d[lk])
    if events:
        out["flash_events"] = [{k: ev.get(k) for k in ("timestamp", "result", "reason_code", "to_version")}
                               for ev in events]
        last = events[-1]
        out.setdefault("reason_code", last.get("reason_code"))
    out["_log"] = "\n".join(log_parts)
    out["has_log"] = bool(log_parts)
    return out


def _read_allowed_files(firmware_dir: Path, allowlist: list[str]) -> dict[str, str]:
    files: dict[str, str] = {}
    if not firmware_dir.is_dir():
        return files
    for p in sorted(firmware_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(firmware_dir).as_posix()
        if rel.startswith(("build/", ".git/")):
            continue
        if any(fnmatch.fnmatchcase(rel, pat) for pat in allowlist):
            try:
                files[rel] = p.read_bytes()[:_MAX_FILE_BYTES].decode("utf-8", "replace")
            except OSError:
                pass
    return files


# =============================================================================
def main(argv: Optional[list[str]] = None) -> None:
    ap = argparse.ArgumentParser(description="FlashLine MCP server (stdio)")
    ap.add_argument("--config", default="config/demo.yaml", help="FlashLine YAML config")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    cfg = load_config(args.config)
    build_server(cfg).run(transport="stdio")


if __name__ == "__main__":
    main()
