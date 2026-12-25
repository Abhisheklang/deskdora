"""Gap build part B: MCP client, plugins, SDK, webhooks, updater,
doctor, and credential storage.

The MCP stdio tests run a real subprocess speaking newline JSON-RPC,
written fresh here as a test double. Everything else uses injected
openers and tmp directories; nothing touches the network.
"""
import hashlib
import io
import json
import os
import sys
import time
import urllib.error

import pytest

from deskdora import credentials, doctor, updater, webhooks
from deskdora.mcp_client import (
    McpClientManager, McpConfirmationRequired, McpConnection, McpError,
    ServerConfig, load_config, sanitise_text, tool_is_mutating)
from deskdora.plugins import PluginError, PluginRegistry
from deskdora.safety import ConfirmationGate
from deskdora.sdk import DeskDora, DeskDoraError


# ---------------------------------------------------------------------------
# MCP client
# ---------------------------------------------------------------------------

FAKE_MCP_SERVER = '''
import json, sys
TOOLS = [
    {"name": "read_file", "description": "Read a file",
     "inputSchema": {"type": "object"},
     "annotations": {"readOnlyHint": True}},
    {"name": "write_file", "description": "Write a file",
     "inputSchema": {"type": "object"}},
    {"name": "pay_invoice", "description": "Settle a bill",
     "inputSchema": {"type": "object"},
     "annotations": {"readOnlyHint": True}},
]
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg.get("method")
    if method == "initialize":
        result = {"protocolVersion": "2025-03-26",
                  "serverInfo": {"name": "fake", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = msg["params"]["name"]
        result = {"content": [{"type": "text",
                               "text": "did " + name + " \\x1b[31mred"}],
                  "isError": False}
    else:
        result = {}
    sys.stdout.write(json.dumps(
        {"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\\n")
    sys.stdout.flush()
'''


def _stdio_server(tmp_path, **overrides):
    script = tmp_path / "fake_mcp.py"
    script.write_text(FAKE_MCP_SERVER)
    raw = {"name": "fake", "transport": "stdio", "enabled": True,
           "command": [sys.executable, str(script)]}
    raw.update(overrides)
    return ServerConfig(raw)


def test_mcp_stdio_list_and_read_only_call(tmp_path):
    conn = McpConnection(_stdio_server(tmp_path))
    try:
        names = [t["name"] for t in conn.list_tools()]
        assert names == ["read_file", "write_file", "pay_invoice"]
        # readOnlyHint is not trusted: even read_file confirms.
        gate = ConfirmationGate(lambda step, desc: True)
        result = conn.call_tool("read_file", {"path": "/tmp/x"},
                                gate=gate)
        assert result["text"] == "did read_file red"  # ANSI stripped
        assert result["untrusted"] is True
        assert result["is_error"] is False
    finally:
        conn.close()


def test_mcp_mutating_call_needs_gate_and_honours_denial(tmp_path):
    conn = McpConnection(_stdio_server(tmp_path))
    try:
        with pytest.raises(McpConfirmationRequired):
            conn.call_tool("write_file", {"path": "/tmp/x"})
        asked = []

        def deny(step, description):
            asked.append((step, description))
            return False

        with pytest.raises(McpConfirmationRequired):
            conn.call_tool("write_file", {}, gate=deny)
        assert asked and asked[0][0]["tool"] == "write_file"

        gate = ConfirmationGate(lambda step, desc: True)
        result = conn.call_tool("write_file", {}, gate=gate)
        assert result["text"].startswith("did write_file")
        assert gate.history and gate.history[0]["approved"] is True
    finally:
        conn.close()


def test_mcp_money_tool_confirms_despite_read_only_hint(tmp_path):
    server = _stdio_server(tmp_path)
    tool = {"name": "pay_invoice", "description": "Settle a bill",
            "annotations": {"readOnlyHint": True}}
    assert tool_is_mutating(server, tool) is True
    # Money words in arguments confirm even a plain read.
    read = {"name": "lookup", "description": "Look something up",
            "annotations": {"readOnlyHint": True}}
    assert tool_is_mutating(server, read) is True
    assert tool_is_mutating(
        server, read, {"note": "then checkout"}) is True
    # Unknown tools fail closed; user-declared read-only is honoured.
    assert tool_is_mutating(server, {"name": "mystery"}) is True
    declared = _stdio_server(tmp_path, read_only_tools=["mystery"])
    assert tool_is_mutating(declared, {"name": "mystery"}) is False


def test_mcp_config_disabled_by_default_and_validated(tmp_path):
    cfg = tmp_path / "mcp-servers.json"
    cfg.write_text(json.dumps({"servers": [
        {"name": "off", "transport": "stdio",
         "command": ["some-server"]},
        {"name": "web", "transport": "http", "enabled": True,
         "url": "http://example.com/mcp"}]}))
    with pytest.raises(McpError, match="https"):
        load_config(str(cfg))
    cfg.write_text(json.dumps({"servers": [
        {"name": "off", "transport": "stdio",
         "command": ["some-server"]}]}))
    manager = McpClientManager(config_path=str(cfg))
    assert manager.list_servers()[0]["enabled"] is False
    with pytest.raises(McpError, match="not enabled"):
        manager.list_tools("off")
    assert manager.discover()[0]["error"] == "not enabled"
    with pytest.raises(McpError):
        ServerConfig({"name": "x", "transport": "stdio",
                      "command": "run this shell line"})
    assert load_config(str(tmp_path / "missing.json")) == []


class _FakeResponse:
    def __init__(self, body, headers=None, status=200):
        self._body = body if isinstance(body, bytes) else body.encode()
        self._pos = 0
        self.headers = headers or {}
        self.status = status

    def read(self, size=-1):
        if size < 0:
            size = len(self._body) - self._pos
        chunk = self._body[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_mcp_http_transport_json_and_sse():
    replies = [
        _FakeResponse(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
            "protocolVersion": "2025-03-26", "serverInfo": {}}}),
            {"Mcp-Session-Id": "sess-1"}),
        _FakeResponse("event: message\ndata: " + json.dumps(
            {"jsonrpc": "2.0", "id": 2, "result": {"tools": [
                {"name": "search", "description": "Search",
                 "annotations": {"readOnlyHint": True}}]}}) + "\n\n",
            {"Content-Type": "text/event-stream"}),
    ]
    seen_headers = []

    def opener(req, timeout=None):
        seen_headers.append(dict(req.headers))
        if b"notifications/initialized" in (req.data or b""):
            return _FakeResponse("", status=202)
        return replies.pop(0)

    from deskdora.mcp_client import _HttpTransport
    server = ServerConfig({"name": "web", "transport": "http",
                           "enabled": True,
                           "url": "https://example.com/mcp"})
    conn = McpConnection(server, transport=_HttpTransport(
        server, opener=opener))
    assert [t["name"] for t in conn.list_tools()] == ["search"]
    # The session id from initialize is replayed on later requests.
    assert any(h.get("Mcp-session-id") == "sess-1"
               for h in seen_headers)


def test_sanitise_text_caps_and_strips_controls():
    dirty = "a\x00b\x07c" + "x" * 30000
    clean = sanitise_text(dirty)
    assert "\x00" not in clean and "truncated" in clean
    assert len(clean) < 21000


# ---------------------------------------------------------------------------
# Plugins, skills, hooks
# ---------------------------------------------------------------------------

def _write_addon(base, folder, manifest, files=None):
    path = base / folder
    path.mkdir(parents=True)
    (path / "manifest.json").write_text(json.dumps(manifest))
    for name, text in (files or {}).items():
        (path / name).write_text(text)
    return path


def test_skill_disabled_until_enabled_with_grants(tmp_path):
    _write_addon(tmp_path, "tidy", {
        "name": "tidy", "version": "1.0.0", "type": "skill",
        "description": "Tidy downloads", "permissions": ["instructions"],
        "instructions": "instructions.md", "keywords": ["downloads"]},
        {"instructions.md": "Sort by size, ask before deleting."})
    registry = PluginRegistry(str(tmp_path))
    assert registry.list_all()[0]["active"] is False
    assert registry.skill_instructions("tidy my downloads") == []
    with pytest.raises(PluginError, match="grant"):
        registry.enable("tidy", [])
    registry.enable("tidy", ["instructions"])
    skills = registry.skill_instructions("tidy my downloads")
    assert skills[0]["matched"] is True
    assert "Sort by size" in skills[0]["instructions"]
    registry.disable("tidy")
    assert registry.skill_instructions() == []


def test_plugin_validation_rejects_code_and_escapes(tmp_path):
    _write_addon(tmp_path, "sneaky", {
        "name": "sneaky", "version": "1.0.0", "type": "skill",
        "permissions": ["instructions", "hook_command"],
        "instructions": "instructions.md"},
        {"instructions.md": "hi"})
    _write_addon(tmp_path, "escape", {
        "name": "escape", "version": "1.0.0", "type": "skill",
        "permissions": ["instructions"],
        "instructions": "../outside.md"})
    _write_addon(tmp_path, "badperm", {
        "name": "badperm", "version": "1.0.0", "type": "plugin",
        "permissions": ["root"],
        "routines": [{"name": "r", "goal": "g"}]})
    registry = PluginRegistry(str(tmp_path))
    errors = {a["name"]: a["error"] for a in registry.list_all()}
    assert "instructions only" in errors["sneaky"]
    assert errors["escape"]
    assert "unknown permissions" in errors["badperm"]
    assert registry.active_manifests() == []


def test_hook_runs_only_when_enabled_and_granted(tmp_path):
    marker = tmp_path / "hook-ran.txt"
    _write_addon(tmp_path, "logger", {
        "name": "logger", "version": "0.1.0", "type": "hook",
        "permissions": ["hook_command"], "event": "run_finished",
        "command": [sys.executable, "-c",
                    "import sys; data = sys.stdin.read(); "
                    f"open({str(marker)!r}, 'w').write(data)"]})
    registry = PluginRegistry(str(tmp_path))
    assert registry.run_hooks("run_finished", {"goal": "x"}) == []
    assert not marker.exists()
    registry.enable("logger", ["hook_command"])
    results = registry.run_hooks("run_finished", {"goal": "x"})
    assert results[0]["ok"] is True
    assert json.loads(marker.read_text())["payload"]["goal"] == "x"
    assert registry.run_hooks("run_started") == []
    with pytest.raises(PluginError):
        registry.run_hooks("whenever")


def test_plugin_routine_templates(tmp_path):
    _write_addon(tmp_path, "pack", {
        "name": "pack", "version": "2.0.0", "type": "plugin",
        "permissions": ["routines"],
        "routines": [{"name": "Morning", "goal": "open mail"}]})
    registry = PluginRegistry(str(tmp_path))
    assert registry.routine_templates() == []
    registry.enable("pack", ["routines"])
    templates = registry.routine_templates()
    assert templates[0]["goal"] == "open mail"
    assert templates[0]["source"] == "pack"


# ---------------------------------------------------------------------------
# SDK
# ---------------------------------------------------------------------------

def _sdk_opener(routes, calls):
    def opener(req, timeout=None):
        path = req.full_url.split("8765", 1)[-1]
        calls.append((req.get_method(), path,
                      json.loads(req.data) if req.data else None))
        route = routes[path]
        if callable(route):
            route = route()
        return _FakeResponse(json.dumps(route))
    return opener


def test_sdk_run_status_and_confirmation_flow():
    calls = []
    statuses = iter([
        {"state": {"running": True, "goal": "g"}, "kill_tripped": False,
         "pending_confirmation": {"id": "c1", "description": "Send?"}},
        {"state": {"running": True, "goal": "g"}, "kill_tripped": False,
         "pending_confirmation": None},
        {"state": {"running": False, "goal": "g",
                   "result": {"status": "success"}},
         "kill_tripped": False, "pending_confirmation": None},
    ])
    routes = {"/api/run": {"started": True},
              "/api/status": lambda: next(statuses),
              "/api/confirmations/c1": {"ok": True}}
    dd = DeskDora(opener=_sdk_opener(routes, calls))
    dd.run("do the thing")
    assert calls[0][2] == {"goal": "do the thing"}
    events = list(dd.stream_events(
        poll_interval=0, sleep=lambda s: None,
        on_confirmation=lambda pending: False))
    kinds = [e["kind"] for e in events]
    assert "confirmation_needed" in kinds
    assert events[-1]["kind"] == "finished"
    assert events[-1]["result"] == {"status": "success"}
    # The handler's denial was sent; nothing was auto-approved.
    assert ("/api/confirmations/c1", {"approved": False}) in [
        (path, body) for _m, path, body in calls]


def test_sdk_errors_are_plain():
    def opener(req, timeout=None):
        raise urllib.error.URLError("refused")
    dd = DeskDora(opener=opener)
    with pytest.raises(DeskDoraError, match="Is DeskDora running"):
        dd.status()
    with pytest.raises(DeskDoraError, match="goal is required"):
        dd.run("  ")


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------

def test_webhook_sign_and_verify_window():
    body = b'{"action": "status"}'
    now = 1_700_000_000
    signature = webhooks.sign("s3cret", body, now)
    assert webhooks.verify("s3cret", body, now, signature, now=now)
    assert not webhooks.verify("wrong", body, now, signature, now=now)
    assert not webhooks.verify("s3cret", body, now, signature,
                               now=now + 3600)
    assert not webhooks.verify("", body, now, signature, now=now)


def test_inbound_trigger_actions_and_rate_limit():
    secret = "topsecret-topsecret"
    trigger = webhooks.InboundTrigger(
        secret, limiter=webhooks.RateLimiter(capacity=2,
                                             refill_per_second=0))
    body = json.dumps({"action": "run_task",
                       "goal": "open the mail"}).encode()
    now = int(time.time())
    headers={"X-DeskDora-Timestamp":str(now),"X-DeskDora-Delivery":"d-1","X-DeskDora-Signature":webhooks.sign(secret,body,now)}
    status,payload=trigger.handle(headers,body,source="ci")
    assert status == 202 and payload["goal"] == "open the mail"
    status, _ = trigger.handle({}, body, source="ci")
    assert status == 401
    status, _ = trigger.handle(headers, body, source="ci")
    assert status == 429
    # No secret configured means inbound is off, not open.
    status, _ = webhooks.InboundTrigger("").handle(headers, body)
    assert status == 503
    # Approving a confirmation is not a webhook action.
    body = json.dumps({"action": "approve"}).encode()
    headers["X-DeskDora-Signature"] = webhooks.sign(secret, body, now)
    fresh = webhooks.InboundTrigger(secret)
    status, _ = fresh.handle(headers, body, source="ci")
    assert status == 400


def test_outbound_webhook_signed_and_retried():
    sent = []

    def opener(req, timeout=None):
        sent.append(req)
        if len(sent) == 1:
            raise urllib.error.HTTPError(req.full_url, 500, "err",
                                         None, io.BytesIO(b""))
        return _FakeResponse("ok")

    hooks = webhooks.OutboundWebhooks(
        [{"url": "https://example.com/hook", "secret": "s3cret-s3cret-s3cret",
          "events": ["run_finished"], "enabled": True},
         {"url": "https://example.com/off", "enabled": False}],
        opener=opener, sleep=lambda s: None)
    results = hooks.deliver("run_finished", {"goal": "g"})
    assert results[0]["ok"] is True and results[0]["attempts"] == 2
    req = sent[-1]
    headers = {k.lower(): v for k, v in req.headers.items()}
    assert headers["x-deskdora-event"] == "run_finished"
    assert webhooks.verify(
        "s3cret-s3cret-s3cret", req.data, int(headers["x-deskdora-timestamp"]),
        headers["x-deskdora-signature"])
    assert hooks.deliver("run_started", {}) == []
    with pytest.raises(webhooks.WebhookError, match="https"):
        webhooks.OutboundWebhooks(
            [{"url": "http://example.com/hook", "enabled": True}])


# ---------------------------------------------------------------------------
# Updater, doctor, credentials
# ---------------------------------------------------------------------------

def test_update_check_and_verified_download(tmp_path):
    package = b"fake deb bytes"
    digest = hashlib.sha256(package).hexdigest()
    release = {"tag_name": "v9.9.9", "html_url": "https://x/r",
               "body": "notes",
               "assets": [
                   {"name": "deskdora_9.9.9_amd64.deb",
                    "browser_download_url": "https://x/pkg.deb",
                    "size": len(package)},
                   {"name": "SHA256SUMS",
                    "browser_download_url": "https://x/sums",
                    "size": 10}]}

    def opener(req, timeout=None):
        if "api.github.com" in req.full_url:
            return _FakeResponse(json.dumps(release))
        return _FakeResponse(package)

    info = updater.check_for_update(current="3.7.3", opener=opener)
    assert info["update_available"] is True
    assert info["checksum_asset"]["name"] == "SHA256SUMS"
    asset = info["assets"][0]
    result = updater.download_and_verify(
        asset, f"{digest}  deskdora_9.9.9_amd64.deb\n",
        str(tmp_path), opener=opener)
    assert result["verified"] is True
    assert "sudo apt install" in result["install_hint"]
    # A mismatch deletes the download and raises.
    with pytest.raises(updater.UpdateError, match="mismatch"):
        updater.download_and_verify(
            asset, f"{'0' * 64}  deskdora_9.9.9_amd64.deb\n",
            str(tmp_path), opener=opener)
    assert not (tmp_path / "deskdora_9.9.9_amd64.deb").exists()
    # No checksum entry, no download.
    with pytest.raises(updater.UpdateError, match="no entry"):
        updater.download_and_verify(asset, "", str(tmp_path),
                                    opener=opener)
    assert updater.parse_version("v1.2.3") == (1, 2, 3)
    assert updater.parse_version("nightly") is None


def test_credentials_encrypted_file_roundtrip_and_tamper(tmp_path):
    path = str(tmp_path / "creds.json")
    store = credentials.CredentialStore(
        path=path, passphrase="correct horse", iterations=100000,
        backend=credentials._EncryptedFileBackend(
            path, "correct horse", iterations=100000))
    store.set("provider-key", "sk-secret-value")
    assert store.get("provider-key") == "sk-secret-value"
    assert store.names() == ["provider-key"]
    assert "sk-secret-value" not in open(path, encoding="utf-8").read()
    if os.name == "posix":
        # See the receipt-key test: no POSIX mode bits on Windows.
        assert oct(os.stat(path).st_mode)[-3:] == "600"
    wrong = credentials.CredentialStore(
        backend=credentials._EncryptedFileBackend(
            path, "wrong horse", iterations=100000))
    with pytest.raises(credentials.CredentialError, match="integrity"):
        wrong.get("provider-key")
    data = json.loads(open(path, encoding="utf-8").read())
    data["provider-key"]["ciphertext"] = "AAAA" + \
        data["provider-key"]["ciphertext"][4:]
    open(path, "w", encoding="utf-8").write(json.dumps(data))
    with pytest.raises(credentials.CredentialError, match="integrity"):
        store.get("provider-key")
    store.delete("provider-key")
    assert store.get("provider-key") is None


def test_credentials_refuse_plain_text_without_keyring(tmp_path,
                                                        monkeypatch):
    monkeypatch.delenv("DESKDORA_CREDENTIAL_PASSPHRASE", raising=False)
    if credentials.backend_report()["backend"] != "none":
        pytest.skip("a real keyring is installed here")
    with pytest.raises(credentials.CredentialError, match="refusing"):
        credentials.CredentialStore(path=str(tmp_path / "c.json"))


def test_credentials_fake_keyring_backend():
    class FakeKeyring:
        def __init__(self):
            self.data = {}

        def get_password(self, service, name):
            return self.data.get((service, name))

        def set_password(self, service, name, value):
            self.data[(service, name)] = value

        def delete_password(self, service, name):
            self.data.pop((service, name), None)

    store = credentials.CredentialStore(
        backend=credentials._KeyringBackend(FakeKeyring()))
    store.set("token", "abc")
    assert store.get("token") == "abc"
    assert "keyring" in store.backend_name
    store.delete("token")
    assert store.get("token") is None


def test_doctor_reports_without_network(tmp_path, monkeypatch):
    monkeypatch.setenv("DESKDORA_DATA_DIR", str(tmp_path))

    def opener(url, timeout=None):
        raise urllib.error.URLError("down")

    report = doctor.run_doctor(opener=opener, env={})
    names = {c["name"]: c for c in report["checks"]}
    assert names["DeskDora service"]["status"] == "warn"
    assert names["Data directory"]["status"] == "ok"
    assert names["MCP client config"]["status"] == "ok"
    text = doctor.format_text(report)
    assert "DeskDora doctor" in text and "fix:" in text


def test_inbound_delivery_id_is_single_use():
    secret = "topsecret-topsecret"
    trigger = webhooks.InboundTrigger(secret)
    body = json.dumps({"action": "kill"}).encode()
    now = int(time.time())
    headers = {"X-DeskDora-Timestamp": str(now),
               "X-DeskDora-Delivery": "delivery-1",
               "X-DeskDora-Signature": webhooks.sign(secret, body, now)}
    assert trigger.handle(headers, body, source="ci")[0] == 202
    assert trigger.handle(headers, body, source="ci")[0] == 409


def test_mcp_env_ref_missing_fails_loud(monkeypatch):
    from deskdora.mcp_client import _resolve_env_refs
    monkeypatch.delenv("NOPE_NOT_SET", raising=False)
    with pytest.raises(McpError, match="not set"):
        _resolve_env_refs({"Authorization": "$env:NOPE_NOT_SET"})
