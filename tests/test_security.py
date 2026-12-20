"""Secrets handling and the dashboard's defences."""
import os
import sys

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from flashline import credentials
from flashline.agents import debugger
from flashline.config import DEFAULTS, REPO_ROOT, Config, _merge
from flashline.events import EventBus
from flashline.flasher.simulated import SimulatedFlasher
from flashline.orchestrator import Station
from flashline.shifts import AuthError, OperatorStore, ShiftManager
from flashline.tracker.local_csv import LocalCsvTracker
from flashline.ui.server import check_bind, create_app, is_loopback
from test_orchestrator import FakeBuilder

FAKE_KEY = "sk-ant-api03-" + "A1b2C3d4" * 6
# Built in pieces so the repo secret scan does not flag this test fixture.
FAKE_PEM = "-----BEGIN " + "PRIVATE KEY-----\nMIIB\n-----END " + "PRIVATE KEY-----"


# ---------------------------------------------------------------- key lookup
class FakeKeyring:
    def __init__(self, stored=None):
        self.stored = stored

    def get_password(self, service, name):
        assert (service, name) == (credentials.SERVICE, credentials.KEY_NAME)
        return self.stored

    def set_password(self, service, name, value):
        self.stored = value

    def delete_password(self, service, name):
        self.stored = None


def test_key_comes_from_credential_store_when_env_is_empty(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    kr = FakeKeyring(FAKE_KEY)
    monkeypatch.setattr(credentials, "_keyring", lambda: kr)
    assert credentials.get_api_key() == FAKE_KEY
    assert credentials.key_source() == "credential store"


def test_environment_wins_over_credential_store(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    monkeypatch.setattr(credentials, "_keyring", lambda: FakeKeyring("from-store"))
    assert credentials.get_api_key() == "from-env" and credentials.key_source() == "environment"


def test_no_key_anywhere_and_locked_store_never_crash(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert credentials.get_api_key() is None and credentials.key_source() == "none"

    class Broken:
        def get_password(self, *a):
            raise RuntimeError("store is locked")
    monkeypatch.setattr(credentials, "_keyring", lambda: Broken())
    assert credentials.get_api_key() is None


def test_set_and_delete_roundtrip(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    kr = FakeKeyring()
    monkeypatch.setattr(credentials, "_keyring", lambda: kr)
    credentials.set_api_key("  " + FAKE_KEY + "  ")
    assert credentials.get_api_key() == FAKE_KEY
    assert credentials.delete_api_key() and credentials.get_api_key() is None
    with pytest.raises(ValueError):
        credentials.set_api_key("   ")


def test_mask_never_reveals_the_whole_key():
    m = credentials.mask(FAKE_KEY)
    assert FAKE_KEY not in m and m.startswith("sk-ant-a") and len(m) < len(FAKE_KEY)


# ------------------------------------------------------------------ redaction
def test_redact_masks_keys_tokens_and_assignments(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "custom-key-value-123")
    text = (f"key {FAKE_KEY} and custom-key-value-123 and ghp_{'x' * 36}\n"
            'wifi_password = "hunter2hunter2"\n#define API_KEY "abcd1234efgh5678"\n'
            + FAKE_PEM)
    out = credentials.redact(text)
    for secret in (FAKE_KEY, "custom-key-value-123", "ghp_", "hunter2hunter2", "abcd1234efgh5678", "MIIB"):
        assert secret not in out
    assert "wifi_password" in out                     # the name stays, so the code is still readable


def test_redact_leaves_normal_code_alone():
    code = "gpio_set_level(LED_GPIO, 1);\nint token_count = 3;\nvTaskDelay(100);"
    assert credentials.redact(code) == code


def test_log_events_are_redacted_before_the_dashboard_sees_them():
    bus = EventBus()
    seen = []
    bus.subscribe(seen.append)
    bus.publish("log", {"level": "error", "msg": f"boom {FAKE_KEY}"})
    assert FAKE_KEY not in seen[0]["data"]["msg"] and FAKE_KEY not in str(bus.recent_logs())


def test_text_sent_to_the_model_is_redacted():
    msg = debugger._build_user_message({
        "log": f"error near {FAKE_KEY}", "files": {"main/main.c": '#define WIFI_PASSWORD "supersecret99"\n'}})
    assert FAKE_KEY not in msg and "supersecret99" not in msg


# ------------------------------------------------------------ child processes
def test_scrubbed_env_drops_secrets_but_keeps_the_rest(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("MY_SERVICE_TOKEN", "t")
    monkeypatch.setenv("DB_PASSWORD", "p")
    monkeypatch.setenv("IDF_PATH", "C:/idf")
    env = credentials.scrubbed_env()
    assert not {"ANTHROPIC_API_KEY", "MY_SERVICE_TOKEN", "DB_PASSWORD"} & set(env)
    assert env["IDF_PATH"] == "C:/idf" and "PATH" in {k.upper() for k in env}


def test_host_tests_do_not_inherit_the_key(monkeypatch):
    from flashline.gates import host_tests

    class Ctx:
        cfg = {"gates": {"host_test_command": ["{python}", "-c",
                                               "import os,sys; sys.exit(1 if os.environ.get('ANTHROPIC_API_KEY') else 0)"]}}
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    assert host_tests.run(Ctx()).status.value in ("pass", "PASS")


# -------------------------------------------------------------- operator names
def test_formula_names_are_refused_and_csv_cells_are_neutralised(tmp_path):
    store = OperatorStore(tmp_path)
    with pytest.raises(AuthError):
        store.add("=HYPERLINK(1)", "1234")
    assert ShiftManager._csv_safe("=1+1") == "'=1+1" and ShiftManager._csv_safe("Sam") == "Sam"
    assert ShiftManager._csv_safe(None) == "" and ShiftManager._csv_safe(5) == "5"


# ------------------------------------------------------------------ dashboard
def _station(tmp_path, auth=True, ui=None):
    cfg = Config(_merge(DEFAULTS, {
        "runtime_dir": str(tmp_path / "runtime"), "auth": {"required": auth}, "ui": ui or {},
        "firmware": {"path": str(REPO_ROOT / "firmware_demo"),
                     "version_file": str(REPO_ROOT / "firmware_demo" / "version.txt")},
        "gates": {"host_test_command": []}}))
    return Station(cfg, flasher=SimulatedFlasher(cfg, speed=0), builder=FakeBuilder(),
                   tracker=LocalCsvTracker(tmp_path / "data", seed_dir=REPO_ROOT / "data_demo"),
                   start_watcher=False)


READ_ENDPOINTS = ["/api/state", "/api/robots", "/api/events", "/api/logs"]


def test_read_endpoints_and_websocket_need_login(tmp_path):
    st = _station(tmp_path)
    c = TestClient(create_app(st))
    for path in READ_ENDPOINTS:
        assert c.get(path).status_code == 401, path
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws"):
            pass
    c.post("/api/auth/setup", json={"name": "Boss", "pin": "9999"})
    for path in READ_ENDPOINTS:
        assert c.get(path).status_code == 200, path
    with c.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "state"


def test_login_screen_still_loads_without_a_session(tmp_path):
    c = TestClient(create_app(_station(tmp_path)))
    assert c.get("/").status_code == 200
    assert c.get("/static/app.js").status_code == 200
    assert c.get("/api/auth/status").status_code == 200


def test_dns_rebinding_host_header_is_refused(tmp_path):
    c = TestClient(create_app(_station(tmp_path, auth=False)))
    assert c.get("/api/state", headers={"host": "evil.example.com"}).status_code == 400
    assert c.get("/api/state", headers={"host": "127.0.0.1:8765"}).status_code == 200
    assert c.get("/api/state", headers={"host": "localhost:8765"}).status_code == 200


def test_extra_allowed_host_can_be_configured(tmp_path):
    c = TestClient(create_app(_station(tmp_path, auth=False, ui={"allowed_hosts": ["flashline.local"]})))
    assert c.get("/api/state", headers={"host": "flashline.local"}).status_code == 200


def test_cross_site_post_and_websocket_are_refused(tmp_path):
    c = TestClient(create_app(_station(tmp_path, auth=False)))
    assert c.post("/api/stop", headers={"origin": "https://evil.example.com"}).status_code == 403
    assert c.post("/api/stop", headers={"origin": "http://127.0.0.1:8765"}).status_code == 200
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws", headers={"origin": "https://evil.example.com"}):
            pass


def test_security_headers_present(tmp_path):
    r = TestClient(create_app(_station(tmp_path, auth=False))).get("/")
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"


def test_unexpected_errors_do_not_leak_internals(tmp_path):
    st = _station(tmp_path, auth=False)
    st.snapshot = lambda: (_ for _ in ()).throw(RuntimeError(r"C:\secret\path\leak.py exploded"))
    c = TestClient(create_app(st), raise_server_exceptions=False)
    r = c.get("/api/state")
    assert r.status_code == 500 and "secret" not in r.text and "RuntimeError" not in r.text


def test_dashboard_cannot_be_exposed_without_login():
    assert is_loopback("127.0.0.1") and is_loopback("::1") and is_loopback("localhost")
    assert not is_loopback("0.0.0.0") and not is_loopback("192.168.1.20")
    check_bind({"ui": {"host": "127.0.0.1"}, "auth": {"required": False}})
    check_bind({"ui": {"host": "0.0.0.0"}, "auth": {"required": True}})
    with pytest.raises(RuntimeError):
        check_bind({"ui": {"host": "0.0.0.0"}, "auth": {"required": False}})
