"""In-process tests for the MCP tools (no network, no API key, temp data dirs)."""
import asyncio
import json
import shutil
from pathlib import Path

import pytest

from flashline.config import REPO_ROOT, load_config
from flashline.mcp_server import build_server


@pytest.fixture()
def server(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = load_config(REPO_ROOT / "config" / "demo.yaml")
    cfg["runtime_dir"] = str(tmp_path / "rt")
    cfg["tracker"]["csv"]["data_dir"] = str(tmp_path / "data")
    shutil.copytree(REPO_ROOT / "data_demo", tmp_path / "data")
    return build_server(cfg), cfg, tmp_path


def call(srv, name, **args):
    async def _go():
        res = await srv.call_tool(name, args)
        return res
    res = asyncio.run(_go())
    # v1 returns (content, structured); v2 returns a result object. Normalise to text.
    content = res[0] if isinstance(res, tuple) else getattr(res, "content", res)
    return content[0].text if content else ""


def test_lists_all_tools(server):
    srv, *_ = server
    names = {t.name for t in asyncio.run(srv.list_tools())}
    assert names == {"list_robots", "get_robot_by_mac", "list_outdated", "get_flash_history",
                     "integrity_report", "register_robot", "start_release", "explain_failure"}


def test_bad_mac_is_friendly(server):
    assert "valid MAC" in call(server[0], "get_robot_by_mac", mac="nope")


def test_register_is_dry_run_by_default_then_reserves(server):
    srv, cfg, _ = server
    assert json.loads(call(srv, "register_robot", mac="AA:BB:CC:00:11:22"))["dry_run"] is True
    out = json.loads(call(srv, "register_robot", mac="aabbcc001122", confirm=True))
    assert out["reserved"] and out["run_id"].startswith("MCP-")


def test_start_release_is_dry_run_and_writes_plan_only_with_confirm(server):
    srv, cfg, tmp = server
    out = json.loads(call(srv, "start_release", target_version="9.0.0"))
    assert out["dry_run"] is True and not (tmp / "rt" / "releases").exists()
    out = json.loads(call(srv, "start_release", target_version="9.0.0", confirm=True))
    assert out["dry_run"] is True and Path(out["plan_file"]).exists()


def test_explain_failure_without_key_returns_raw_summary(server):
    srv, cfg, tmp = server
    j = tmp / "rt" / "journal"
    j.mkdir(parents=True)
    (j / "RUN1.jsonl").write_text(
        json.dumps({"ts": 1, "state": "BUILD", "event": "build_failed",
                    "data": {"reason_code": "COMPILE_ERROR", "category": "build",
                             "log_tail": "main.c:1: error: boom"}}) + "\nnot json\n", encoding="utf-8")
    out = json.loads(call(srv, "explain_failure", run_id="RUN1"))
    assert out["reason_code"] == "COMPILE_ERROR" and "ANTHROPIC_API_KEY" in out["note"]
    assert "Invalid run id" in call(srv, "explain_failure", run_id="../../x")
    assert "No journal" in call(srv, "explain_failure", run_id="NOPE")
