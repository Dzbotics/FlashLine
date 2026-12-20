"""Unit tests for the pure helpers in flashline.agents (no network, no API key)."""
import json
import subprocess
from pathlib import Path

import pytest

from flashline.agents import debugger
from flashline.agents.debugger import apply_patch, trim_log, validate_patch
from flashline.agents.reviewer import ReviewerAgent

ALLOW = ["main/*.c", "main/*.h", "main/CMakeLists.txt"]
DENY = ["main/robot_id.h", "version.txt", "sdkconfig*", "partitions*.csv"]


def diff_for(path_a, path_b=None, body="@@ -1 +1 @@\n-old\n+new\n"):
    path_b = path_b or path_a
    return f"--- a/{path_a}\n+++ b/{path_b}\n{body}"


# ------------------------------------------------------------------ trim_log
def test_trim_log_short_log_untouched():
    assert trim_log("a\nb\nc") == "a\nb\nc"
    assert trim_log("") == ""


def test_trim_log_keeps_error_region_and_tail():
    lines = [f"[{i}/300] compiling file{i}.c" for i in range(300)]
    lines[150] = "main/main.c:12:5: error: expected ';' before '}' token"
    lines[-1] = "ninja: build stopped: subcommand failed."
    out = trim_log("\n".join(lines), max_lines=60)
    assert "expected ';'" in out
    assert "ninja: build stopped" in out
    assert "omitted" in out
    assert len(out.splitlines()) <= 62


def test_trim_log_no_error_keeps_tail():
    out = trim_log("\n".join(f"line {i}" for i in range(500)), max_lines=50)
    assert "line 499" in out and "line 0" not in out


def test_trim_log_cuts_huge_lines():
    out = trim_log("x" * 5000)
    assert len(out) < 1000


# ------------------------------------------------------------- validate_patch
def test_validate_ok():
    assert validate_patch(diff_for("main/main.c"), ALLOW, DENY) == (True, "ok")


@pytest.mark.parametrize("patch", [
    diff_for("../etc/passwd"),
    diff_for("main/../../x.c"),
    diff_for("main/../version.txt"),
    "--- a//etc/passwd\n+++ b//etc/passwd\n@@ -1 +1 @@\n-a\n+b\n",
    "--- a/C:/Windows/x.c\n+++ b/C:/Windows/x.c\n@@ -1 +1 @@\n-a\n+b\n",
    "--- a/main\\main.c\n+++ b/main\\main.c\n@@ -1 +1 @@\n-a\n+b\n",
])
def test_validate_rejects_traversal_and_absolute(patch):
    ok, why = validate_patch(patch, ALLOW, DENY)
    assert not ok, why


def test_validate_rejects_not_in_allowlist():
    ok, why = validate_patch(diff_for("components/foo/foo.c"), ALLOW, DENY)
    assert not ok and "allow-list" in why


def test_validate_deny_wins_over_allow():
    ok, why = validate_patch(diff_for("main/robot_id.h"), ALLOW, DENY)
    assert not ok and "denied" in why


def test_validate_deny_matches_basename_anywhere():
    ok, _ = validate_patch(diff_for("main/version.txt"), ["main/*"], DENY)
    assert not ok


def test_validate_rejects_denied_file_hidden_in_second_hunk_file():
    patch = diff_for("main/main.c") + diff_for("version.txt")
    assert not validate_patch(patch, ALLOW + ["version.txt"], DENY)[0]


def test_validate_checks_rename_new_and_deleted():
    rename = ("diff --git a/main/a.c b/main/b.c\nsimilarity index 100%\n"
              "rename from main/a.c\nrename to main/robot_id.h\n")
    assert not validate_patch(rename, ALLOW, DENY)[0]
    rename_out = ("diff --git a/main/a.c b/main/b.c\nsimilarity index 100%\n"
                  "rename from main/a.c\nrename to ../b.c\n")
    assert not validate_patch(rename_out, ALLOW, DENY)[0]
    new = ("diff --git a/main/new.c b/main/new.c\nnew file mode 100644\n--- /dev/null\n"
           "+++ b/main/new.c\n@@ -0,0 +1 @@\n+int x;\n")
    assert validate_patch(new, ALLOW, DENY)[0]
    new_bad = new.replace("main/new.c", "sdkconfig.defaults")
    assert not validate_patch(new_bad, ALLOW, DENY)[0]
    deleted = ("diff --git a/version.txt b/version.txt\ndeleted file mode 100644\n"
               "--- a/version.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-1.0.0\n")
    assert not validate_patch(deleted, ALLOW + ["version.txt"], DENY)[0]


def test_validate_requires_ab_prefix():
    # Without a/ b/ git would strip "main/" and touch a different file than we checked.
    assert not validate_patch("--- main/main.c\n+++ main/main.c\n@@ -1 +1 @@\n-a\n+b\n", ALLOW, DENY)[0]


def test_validate_rejects_empty_garbage_binary_symlink():
    assert not validate_patch("", ALLOW, DENY)[0]
    assert not validate_patch("just some prose", ALLOW, DENY)[0]
    assert not validate_patch("diff --git a/main/x.c b/main/x.c\nBinary files a/main/x.c and b/main/x.c differ\n", ALLOW, DENY)[0]
    assert not validate_patch("diff --git a/main/x.c b/main/x.c\nnew file mode 120000\n--- /dev/null\n+++ b/main/x.c\n@@ -0,0 +1 @@\n+/etc/passwd\n", ALLOW, DENY)[0]


# ---------------------------------------------------------------- apply_patch
def _git_available():
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True)
        return True
    except Exception:
        return False


needs_git = pytest.mark.skipif(not _git_available(), reason="git not installed")


@needs_git
def test_apply_patch_outside_git_repo(tmp_path: Path):
    (tmp_path / "main").mkdir()
    f = tmp_path / "main" / "main.c"
    f.write_text("int a;\nint b = 1\nint c;\n", encoding="utf-8")
    patch = ("--- a/main/main.c\n+++ b/main/main.c\n@@ -1,3 +1,3 @@\n int a;\n-int b = 1\n+int b = 1;\n int c;\n")
    ok, out = apply_patch(patch, tmp_path)
    assert ok, out
    assert "int b = 1;" in f.read_text(encoding="utf-8")


@needs_git
def test_apply_patch_tolerates_wrong_hunk_counts(tmp_path: Path):
    (tmp_path / "main").mkdir()
    f = tmp_path / "main" / "main.c"
    f.write_text("int a;\nint b = 1\nint c;\n", encoding="utf-8")
    patch = ("--- a/main/main.c\n+++ b/main/main.c\n@@ -1,9 +1,9 @@\n int a;\n-int b = 1\n+int b = 1;\n int c;\n")
    ok, out = apply_patch(patch, tmp_path)
    assert ok, out


@needs_git
def test_apply_patch_bad_context_leaves_file_untouched(tmp_path: Path):
    (tmp_path / "main").mkdir()
    f = tmp_path / "main" / "main.c"
    f.write_text("int a;\n", encoding="utf-8")
    patch = "--- a/main/main.c\n+++ b/main/main.c\n@@ -1 +1 @@\n-nothing like it\n+x\n"
    ok, out = apply_patch(patch, tmp_path)
    assert not ok and "does not apply" in out
    assert f.read_text(encoding="utf-8") == "int a;\n"


@needs_git
def test_apply_patch_inside_parent_git_repo_subdir(tmp_path: Path):
    """target_dir nested in some other git repo must still be patched in place."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    sub = tmp_path / "runtime" / "case"
    (sub / "main").mkdir(parents=True)
    f = sub / "main" / "main.c"
    f.write_text("x\n", encoding="utf-8")
    ok, out = apply_patch("--- a/main/main.c\n+++ b/main/main.c\n@@ -1 +1 @@\n-x\n+y\n", sub)
    assert ok, out
    assert f.read_text(encoding="utf-8") == "y\n"


def test_apply_patch_errors_are_returned_not_raised(tmp_path: Path):
    assert apply_patch("", tmp_path)[0] is False
    assert apply_patch("x", tmp_path / "missing")[0] is False


# ------------------------------------------------- output validation (no network)
def test_debugger_output_validation():
    good = {"diagnosis": "d", "root_cause_category": "code", "confidence": "high",
            "patch": "", "needs_human": False}
    out = debugger.DebuggerAgent._validate_output(good)
    assert out["patch"] is None
    for bad in ({**good, "confidence": "certain"}, {**good, "needs_human": "no"},
                {**good, "extra": 1}, {k: v for k, v in good.items() if k != "patch"},
                {**good, "diagnosis": "  "}):
        with pytest.raises(debugger.LLMError):
            debugger.DebuggerAgent._validate_output(bad)


def test_diagnose_without_key_escalates_and_never_raises(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    agent = debugger.DebuggerAgent({"agents": {}})
    assert agent.available() is False
    res = agent.diagnose({"log": "x", "files": {}, "allowlist": ALLOW, "denylist": DENY})
    assert res["needs_human"] is True and res["patch"] is None
    assert set(res) == {"diagnosis", "root_cause_category", "confidence", "patch", "needs_human"}


def test_diagnose_rejects_patch_touching_denied_file(monkeypatch):
    monkeypatch.setattr(debugger._llm, "call_json", lambda *a, **k: {
        "diagnosis": "fix", "root_cause_category": "code", "confidence": "high",
        "patch": diff_for("version.txt"), "needs_human": False})
    res, meta = debugger.DebuggerAgent({}).diagnose_detailed(
        {"log": "", "files": {}, "allowlist": ALLOW + ["version.txt"], "denylist": DENY})
    assert res["patch"] is None and res["needs_human"] is True
    assert meta["rejected_patch"] and "denied" in meta["rejection_reason"]


def test_diagnose_read_only_drops_patch(monkeypatch):
    monkeypatch.setattr(debugger._llm, "call_json", lambda *a, **k: {
        "diagnosis": "fix", "root_cause_category": "code", "confidence": "high",
        "patch": diff_for("main/main.c"), "needs_human": False})
    res = debugger.DebuggerAgent({}).diagnose(
        {"log": "", "files": {}, "allowlist": ALLOW, "denylist": DENY, "read_only": True})
    assert res["patch"] is None


def test_diagnose_valid_patch_passes_through(monkeypatch):
    monkeypatch.setattr(debugger._llm, "call_json", lambda *a, **k: {
        "diagnosis": "fix", "root_cause_category": "code", "confidence": "high",
        "patch": diff_for("main/main.c"), "needs_human": False})
    res = debugger.DebuggerAgent({}).diagnose(
        {"log": "", "files": {}, "allowlist": ALLOW, "denylist": DENY})
    assert res["patch"] and res["needs_human"] is False


def test_reviewer_without_key_never_raises(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    r = ReviewerAgent({}).review("diff", "1.0.0", "1.1.0")
    assert r["request_human_review"] is True and set(r) == {
        "summary", "risk", "flags", "changelog", "request_human_review"}


# ------------------------------- full diagnose() path against a mocked HTTP transport
def test_diagnose_end_to_end_with_mock_http(monkeypatch):
    """Exercises the real Anthropic SDK request building/parsing, but with a fake server."""
    import anthropic
    httpx = _httpx()

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        answer = {"diagnosis": "Missing semicolon on line 3.", "root_cause_category": "code",
                  "confidence": "high", "patch": diff_for("main/main.c"), "needs_human": False}
        return httpx.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
            "content": [{"type": "text", "text": json.dumps(answer)}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 10}})

    real = anthropic.Anthropic
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: real(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)), **kw))

    res = debugger.DebuggerAgent({"agents": {"model": "claude-sonnet-5-5", "max_tokens": 1234}}).diagnose(
        {"reason_code": "COMPILE_ERROR", "category": "build", "log": "boom", "files": {"main/main.c": "int x\n"},
         "allowlist": ALLOW, "denylist": DENY})
    assert res["patch"] and not res["needs_human"] and res["confidence"] == "high"
    body = seen["body"]
    assert body["model"] == "claude-sonnet-5-5" and body["max_tokens"] == 1234
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert "temperature" not in body and "tool_choice" not in body       # rejected by Claude 5 models


@pytest.mark.parametrize("payload", [
    {"content": [{"type": "text", "text": "not json at all"}], "stop_reason": "end_turn"},
    {"content": [{"type": "text", "text": "{}"}], "stop_reason": "end_turn"},
    {"content": [], "stop_reason": "refusal"},
    {"content": [{"type": "text", "text": "{\"diagnosis\": \"cut"}], "stop_reason": "max_tokens"},
])
def test_diagnose_bad_model_output_escalates(monkeypatch, payload):
    import anthropic
    httpx = _httpx()
    body = {"id": "m", "type": "message", "role": "assistant", "model": "x", "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}, **payload}
    real = anthropic.Anthropic
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: real(
        http_client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))), **kw))
    res = debugger.DebuggerAgent({}).diagnose({"log": "", "files": {}, "allowlist": ALLOW, "denylist": DENY})
    assert res["needs_human"] is True and res["patch"] is None


def _httpx():
    """anthropic >= 2 uses `httpx2`; older versions use `httpx`."""
    try:
        import httpx2 as h
    except ImportError:
        import httpx as h
    return h
