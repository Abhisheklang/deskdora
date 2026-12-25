"""Capture stream, wire protocol, MCP additions and CLI additions.

Everything here runs on fakes: a scripted capture source, a fake
service client, a fake MCP backend and a fake provider pinger. No
desktop, no network beyond a loopback HTTP server on an ephemeral
port, no real keys.
"""
import json
import os
import threading
import urllib.error
import urllib.request

import pytest

from deskdora import cli
from deskdora.mcp_server import McpServer, ServiceError, make_http_server
from deskdora.protocol import (
    EXAMPLES, EVENT_SCHEMAS, ElementTable, ProtocolError,
    StaleTargetError, TimingBreakdown, decode_message, encode_message,
    json_schema, load_toml_config, make_message, pack_media,
    parse_command_line, parse_command_lines, parse_toml_config,
    read_timing_jsonl, run_conformance, unpack_media,
    validate_message)
from deskdora.stream import (
    PrivateCaptureError, PrivateTarget, RawCapture, ScreenStream,
    StaleFrameError, downscale_dimensions)


# ---------------------------------------------------------------------------
# Stream: change gate, ring, heartbeat, stale, private one-app
# ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def scripted_source(frames):
    queue = list(frames)

    def source():
        return queue.pop(0) if len(queue) > 1 else queue[0]
    return source


def raw(byte, app_id="", pid=0, start=0.0, size=64):
    return RawCapture(data=bytes([byte]) * size, width=800,
                      height=600, thumbnail=bytes([byte]) * size,
                      app_id=app_id, pid=pid, process_start=start)


def test_change_gate_keeps_only_changed_frames():
    clock = FakeClock()
    stream = ScreenStream(
        scripted_source([raw(1), raw(1), raw(1), raw(200)]),
        heartbeat_s=60, clock=clock)
    first = stream.poll_once()
    assert first.seq == 1 and first.changed
    clock.advance(0.25)
    assert stream.poll_once() is None
    clock.advance(0.25)
    assert stream.poll_once() is None
    # Unchanged polls still verify the kept frame is current.
    assert stream.latest(max_age_s=1).seq == 1
    clock.advance(0.25)
    changed = stream.poll_once()
    assert changed.seq == 2 and changed.changed
    assert stream.stats["unchanged"] == 2
    assert stream.stats["changed_count"] == 2


def test_heartbeat_frame_when_nothing_moves():
    clock = FakeClock()
    stream = ScreenStream(scripted_source([raw(7)]),
                          heartbeat_s=2.0, clock=clock)
    stream.poll_once()
    clock.advance(1.0)
    assert stream.poll_once() is None
    clock.advance(1.5)
    beat = stream.poll_once()
    assert beat is not None and beat.heartbeat and not beat.changed
    assert stream.stats["heartbeats"] == 1


def test_ring_drops_old_frames_and_stale_is_refused():
    clock = FakeClock()
    stream = ScreenStream(
        scripted_source([raw(i * 30) for i in range(1, 8)]),
        heartbeat_s=60, ring_size=3, clock=clock)
    for _ in range(6):
        stream.poll_once()
        clock.advance(0.25)
    assert stream.latest().seq == 6
    with pytest.raises(StaleFrameError):
        stream.frame(1)
    clock.advance(30)
    with pytest.raises(StaleFrameError):
        stream.latest(max_age_s=5)
    with pytest.raises(StaleFrameError):
        stream.wait_for_change(after_seq=6, timeout=0.05)


def test_wait_for_first_and_change():
    stream = ScreenStream(scripted_source([raw(1), raw(90)]),
                          heartbeat_s=60, fps=50)
    with stream:
        first = stream.wait_for_first(timeout=2)
        assert first.seq == 1
        nxt = stream.wait_for_change(after_seq=1, timeout=2)
        assert nxt.seq > 1 and nxt.changed


def test_private_capture_fails_closed():
    target = PrivateTarget(app_id="files", pid=42,
                           process_start=123.0)
    good = raw(1, app_id="files", pid=42, start=123.0)
    wrong_app = raw(2, app_id="browser", pid=99, start=5.0)
    anonymous = raw(3)  # no identity at all
    restarted = raw(4, app_id="files", pid=42, start=999.0)
    stream = ScreenStream(
        scripted_source([good, wrong_app, anonymous, restarted]),
        private_target=target, heartbeat_s=60)
    assert stream.poll_once().app_id == "files"
    for _ in range(3):
        with pytest.raises(PrivateCaptureError):
            stream.poll_once()
    # Nothing from the wrong app was kept, and there was no
    # full-screen fallback frame.
    assert stream.latest().seq == 1
    assert stream.stats["kept"] == 1


def test_excluded_app_frame_is_dropped():
    stream = ScreenStream(
        scripted_source([raw(1, app_id="password-manager")]),
        exclude_apps=["password-manager"])
    with pytest.raises(PrivateCaptureError):
        stream.poll_once()


def test_downscale_dimensions_keep_aspect():
    assert downscale_dimensions(3840, 2160, 1600) == (1600, 900)
    assert downscale_dimensions(800, 600, 1600) == (800, 600)
    assert downscale_dimensions(600, 1200, 600) == (300, 600)


# ---------------------------------------------------------------------------
# Element table versioning
# ---------------------------------------------------------------------------

ELEMENTS = [
    {"role": "push button", "name": "Save", "app": "Editor",
     "x": 10, "y": 10, "w": 80, "h": 30, "sensitive": True},
    {"role": "password text", "name": "Password", "app": "Editor",
     "x": 10, "y": 50, "w": 200, "h": 30, "text": "hunter2"},
    {"role": "push button", "name": "Delete", "app": "Editor",
     "x": 10, "y": 90, "w": 80, "h": 30, "sensitive": False},
]


def test_element_table_redacts_passwords_and_versions():
    table = ElementTable(ELEMENTS, frame_seq=7)
    names = [e["name"] for e in table.elements]
    assert names == ["Save", "Delete"]
    assert table.redacted == 1
    assert "hunter2" not in json.dumps(table.to_payload())
    assert table.resolve(1, table_version=table.version,
                         frame_seq=7)["name"] == "Save"
    with pytest.raises(StaleTargetError):
        table.resolve(1, table_version=table.version + 1)
    with pytest.raises(StaleTargetError):
        table.resolve(1, frame_seq=8)
    with pytest.raises(StaleTargetError):
        table.resolve(99)
    with pytest.raises(ProtocolError):
        table.resolve(2)  # disabled
    newer = ElementTable(ELEMENTS, frame_seq=8)
    assert newer.version > table.version


def test_element_table_payload_round_trip_rejects_unknown():
    table = ElementTable(ELEMENTS, frame_seq=3)
    clone = ElementTable.from_payload(table.to_payload())
    assert clone.version == table.version
    assert clone.resolve(1, table_version=clone.version,
                         frame_seq=3)["name"] == "Save"
    bad = table.to_payload()
    bad["surprise"] = True
    with pytest.raises(ProtocolError):
        ElementTable.from_payload(bad)


# ---------------------------------------------------------------------------
# Wire protocol
# ---------------------------------------------------------------------------

def test_protocol_examples_and_conformance():
    assert set(EXAMPLES) == set(EVENT_SCHEMAS)
    report = run_conformance()
    assert report["ok"] and report["checked"] == len(EVENT_SCHEMAS)
    schema = json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["$defs"]) == set(EVENT_SCHEMAS)
    for definition in schema["$defs"].values():
        assert definition["additionalProperties"] is False


def test_unknown_fields_types_and_versions_are_rejected():
    good = make_message("say", {"text": "hi"})
    assert decode_message(encode_message(good))["payload"]["text"] \
        == "hi"
    with pytest.raises(ProtocolError):
        validate_message({**good, "extra": 1})
    with pytest.raises(ProtocolError):
        make_message("say", {"text": "hi", "volume": 11})
    with pytest.raises(ProtocolError):
        make_message("say", {})
    with pytest.raises(ProtocolError):
        make_message("say", {"text": 3})
    with pytest.raises(ProtocolError):
        make_message("no.such.event", {})
    with pytest.raises(ProtocolError):
        validate_message({"protocol": "2.0", "type": "say",
                          "payload": {"text": "hi"}})
    with pytest.raises(ProtocolError):
        decode_message("not json")


def test_media_header_round_trip():
    blob = pack_media("screen", 12, b"frame-bytes", ts=10.5)
    out = unpack_media(blob)
    assert out["kind"] == "screen" and out["seq"] == 12
    assert out["payload"] == b"frame-bytes"
    with pytest.raises(ProtocolError):
        unpack_media(blob[:-2])
    with pytest.raises(ProtocolError):
        pack_media("hologram", 1, b"x")


def test_command_grammar_validation():
    click = parse_command_line("- `click 100 200 right 2`",
                               screen=(800, 600))
    assert click["verb"] == "click" and click["button"] == "right"
    assert parse_command_line("doubleclick 5 5")["verb"] \
        == "double_click"
    assert parse_command_line('type "hello world"')["args"] \
        == ["hello world"]
    assert parse_command_line("click_element 3")["element"] == 3
    commands = parse_command_lines("```\nwait 0\npoint 1 2 Here\n```")
    assert [c["verb"] for c in commands] == ["wait", "point"]
    for bad in ("click 900 200", "click one two", "explode 1 2",
                "wait 999", "click 1", "type_element x hi"):
        with pytest.raises(ProtocolError):
            parse_command_line(bad, screen=(800, 600))


# ---------------------------------------------------------------------------
# Timing breakdown JSONL
# ---------------------------------------------------------------------------

def test_timing_breakdown_jsonl_and_table(tmp_path):
    path = str(tmp_path / "timing.jsonl")
    timing = TimingBreakdown(path=path)
    timing.record("click Save", see=40, send=5, think=900, act=12,
                  app=120, check=30)
    timing.record("type", see=35, think=400, act=80)
    assert timing.summary()["actions"] == 2
    assert timing.summary()["phases_ms"]["think"] == 1300
    table = timing.format_table()
    assert "see" in table and "click Save" in table
    again = read_timing_jsonl(path)
    assert again.summary() == timing.summary()
    with pytest.raises(ProtocolError):
        timing.record("x", nap=5)
    with pytest.raises(ProtocolError):
        timing.record("x", act=-1)


# ---------------------------------------------------------------------------
# TOML config restrictions, keys env only
# ---------------------------------------------------------------------------

def test_toml_config_keys_are_env_names_only():
    config = parse_toml_config(
        '[brain]\nprovider = "openai"\nmodel = "gpt-4o-mini"\n'
        '[keys]\nopenai = "OPENAI_API_KEY"\n'
        '[capture]\nfps = 4\n')
    assert config.get("brain", "provider") == "openai"
    assert config.resolve_key(
        "openai", environ={"OPENAI_API_KEY": "sk-test"}) == "sk-test"
    assert "sk-test" not in repr(config)
    with pytest.raises(ProtocolError):
        parse_toml_config('[brain]\napi_key = "sk-real"\n')
    with pytest.raises(ProtocolError):
        parse_toml_config('[keys]\nopenai = "sk-real-key-value"\n')
    with pytest.raises(ProtocolError):
        parse_toml_config('[mcp]\ntoken = "abc"\n')
    with pytest.raises(ProtocolError):
        parse_toml_config('[unknown]\nx = 1\n')
    with pytest.raises(ProtocolError):
        parse_toml_config('[capture]\nfps = 500\n')
    with pytest.raises(ProtocolError):
        parse_toml_config(
            '[brain]\nbase_url = "http://evil.example/v1"\n')


def test_untrusted_cwd_config_restrictions(tmp_path):
    (tmp_path / "deskdora.toml").write_text(
        '[brain]\nprovider = "openai"\n')
    config = load_toml_config(cwd=str(tmp_path),
                              home=str(tmp_path / "home"),
                              environ={})
    assert config.trusted is False
    assert config.get("brain", "provider") == "openai"
    for text in ('[keys]\nopenai = "OPENAI_API_KEY"\n',
                 '[brain]\nbase_url = "https://api.openai.com/v1"\n',
                 '[mcp]\nhost = "0.0.0.0"\n',
                 '[serve]\nport = 9999\n'):
        (tmp_path / "deskdora.toml").write_text(text)
        with pytest.raises(ProtocolError):
            load_toml_config(cwd=str(tmp_path),
                             home=str(tmp_path / "home"), environ={})


def test_config_lookup_order(tmp_path):
    home = tmp_path / "home"
    cfg_dir = home / ".config" / "deskdora"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.toml").write_text(
        '[brain]\nprovider = "gemini"\n')
    (tmp_path / "deskdora.toml").write_text(
        '[brain]\nprovider = "openai"\n')
    config = load_toml_config(cwd=str(tmp_path), home=str(home),
                              environ={})
    assert config.get("brain", "provider") == "gemini"
    assert config.trusted is True
    with pytest.raises(ProtocolError):
        load_toml_config(explicit=str(tmp_path / "missing.toml"))


# ---------------------------------------------------------------------------
# MCP: observe / act / point / decide / set-mode / approve stance
# ---------------------------------------------------------------------------

class FakeClient:
    def __init__(self):
        self.calls = []

    def call(self, method, path, body=None, timeout=30):
        self.calls.append((method, path, body))
        if path == "/api/status":
            return {"state": {"running": True, "goal": "g",
                              "planner_mode": "builtin",
                              "result": None},
                    "kill_tripped": False,
                    "pending_confirmation": {"id": "c1"}}
        return {"ok": True}


class FakeBackend:
    def __init__(self):
        self.acted = []
        self.pointed = []
        self.mode = None

    def observe(self, args):
        return {"image": b"png-bytes", "mime": "image/png",
                "elements": ELEMENTS, "frame_seq": 7}

    def act(self, commands, mode=None):
        self.acted.extend(commands)
        return [{"verb": c["verb"], "ok": True} for c in commands]

    def point(self, x, y, label):
        self.pointed.append((x, y, label))

    def set_mode(self, mode, target):
        self.mode = (mode, target)


def call_tool(server, name, arguments=None):
    res = server.handle({"jsonrpc": "2.0", "id": 1,
                         "method": "tools/call",
                         "params": {"name": name,
                                    "arguments": arguments or {}}})
    return res["result"]


def tool_text(result):
    return result["content"][-1]["text"]


def test_mcp_observe_act_point_decide_set_mode():
    backend = FakeBackend()
    server = McpServer(FakeClient(), backend=backend,
                       allow_observe=True,
                       human_authorized_modes={"background"})
    result = call_tool(server, "observe")
    assert result["content"][0]["type"] == "image"
    meta = json.loads(tool_text(result))
    assert meta["frame_seq"] == 7
    assert [e["name"] for e in meta["elements"]] == ["Save", "Delete"]

    # Guide mode refuses to act, and the backend never sees it.
    result = call_tool(server, "act",
                       {"commands": ["click_element 1"],
                        "table_version": meta["table_version"],
                        "frame_seq": 7})
    assert result["isError"] and "guide mode" in tool_text(result)
    assert backend.acted == []

    result = call_tool(server, "point", {"element": 1})
    point = json.loads(tool_text(result))
    assert (point["x"], point["y"]) == (50, 25)
    assert backend.pointed

    result = call_tool(server, "decide",
                       {"question": "Is there a Save button?",
                        "kind": "predicate"})
    decision = json.loads(tool_text(result))
    assert decision["answer"] is True
    assert "Save" in decision["evidence"]

    result = call_tool(server, "set_mode", {"mode": "background"})
    assert result["isError"]  # unbound background fails closed
    result = call_tool(server, "set_mode",
                       {"mode": "background", "app_id": "editor",
                        "pid": 42, "process_start": 1.5})
    assert json.loads(tool_text(result))["mode"] == "background"
    assert backend.mode[1]["app_id"] == "editor"

    result = call_tool(server, "act",
                       {"commands": ["click_element 1"],
                        "table_version": meta["table_version"],
                        "frame_seq": 7})
    assert not result.get("isError")
    assert backend.acted[0]["target"]["name"] == "Save"

    # Stale numbers are refused before the backend sees them.
    result = call_tool(server, "act",
                       {"commands": ["click_element 1"],
                        "table_version": meta["table_version"] + 9,
                        "frame_seq": 7})
    assert result["isError"] and "stale" in tool_text(result)


def test_mcp_approve_refuses_deny_still_works():
    client = FakeClient()
    server = McpServer(client)
    result = call_tool(server, "approve_confirmation")
    assert result["isError"]
    assert "cannot approve" in tool_text(result)
    assert not any(path.startswith("/api/confirmations")
                   for _, path, _ in client.calls)
    result = call_tool(server, "deny_confirmation",
                       {"confirmation_id": "c1"})
    assert not result.get("isError")
    assert ("POST", "/api/confirmations/c1",
            {"approved": False}) in client.calls


def test_mcp_act_without_backend_submits_through_safety():
    client = FakeClient()
    server = McpServer(client, mode="drive")
    result = call_tool(server, "act",
                       {"commands": "click 10 10\nwait 0"})
    assert "confirmation" in tool_text(result)
    assert any(path == "/api/run" for _, path, _ in client.calls)
    result = call_tool(server, "act", {"commands": ["nonsense 1"]})
    assert result["isError"]


def test_mcp_http_bearer():
    server = McpServer(FakeClient())
    with pytest.raises(ServiceError):
        make_http_server(server, port=0, token="")
    httpd = make_http_server(server, port=0,
                             token="test-token-0123456789")
    thread = threading.Thread(target=httpd.serve_forever,
                              daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        req = urllib.request.Request(
            base + "/mcp", method="POST",
            data=json.dumps({"jsonrpc": "2.0", "id": 1,
                             "method": "tools/list"}).encode(),
            headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=5)
        assert exc.value.code == 401
        req.add_header("Authorization",
                       "Bearer test-token-0123456789")
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.load(resp)
        names = {t["name"] for t in payload["result"]["tools"]}
        assert {"observe", "act", "point", "decide",
                "set_mode"} <= names
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---------------------------------------------------------------------------
# CLI: flags, models, replay, doctor ping
# ---------------------------------------------------------------------------

def test_cli_key_env_names_only():
    assert cli.parse_key_env(["openai=OPENAI_API_KEY"]) == {
        "openai": "OPENAI_API_KEY"}
    with pytest.raises(ProtocolError):
        cli.parse_key_env(["openai=sk-a-real-key"])


def test_cli_models_filters_and_refresh_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("DESKDORA_DATA_DIR", str(tmp_path))
    rows = cli.list_models(provider="openai", vision=True,
                           cache_path=str(tmp_path / "cache.json"))
    assert rows and all(r["vision"] for r in rows)
    rows = cli.list_models(
        provider="deepseek", tools=True,
        cache_path=str(tmp_path / "cache.json"))
    assert all(r["tools"] for r in rows)
    assert "deepseek-reasoner" not in [r["model"] for r in rows]
    cache = str(tmp_path / "cache.json")
    rows = cli.list_models(provider="openai", refresh=True,
                           fetcher=lambda pid: ["live-model"],
                           cache_path=cache, now=1000.0)
    assert rows[0]["model"] == "live-model"
    assert rows[0]["source"] == "live"
    rows = cli.list_models(provider="openai", cache_path=cache,
                           now=1000.0 + 3600)
    assert rows[0]["source"] == "cache"
    rows = cli.list_models(provider="openai", refresh=True,
                           fetcher=lambda pid: None,
                           cache_path=cache, now=2000.0)
    assert "refresh failed" in rows[0]["source"]


def test_cli_models_and_replay_commands(tmp_path, capsys,
                                        monkeypatch):
    monkeypatch.setenv("DESKDORA_DATA_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["models", "--provider", "gemini",
                     "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows and rows[0]["provider"] == "gemini"

    run_dir = tmp_path / "run1"
    run_dir.mkdir()
    log = run_dir / "log.jsonl"
    log.write_text(
        json.dumps({"kind": "run_start", "goal": "Save the file"})
        + "\n"
        + json.dumps({"kind": "timing", "action": "click",
                      "phases_ms": {"see": 40, "think": 900,
                                    "act": 12}})
        + "\n"
        + json.dumps({"kind": "run_end", "status": "success"})
        + "\n")
    assert cli.main(["replay", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "click" in out and "no input was posted" in out
    assert cli.main(["replay", str(log), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["summary"]["phases_ms"]["think"] == 900


def test_cli_doctor_ping_marks_tested(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DESKDORA_DATA_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli, "ping_provider",
        lambda spec, key_env=None: (True, "answered"))
    assert cli.main(["doctor", "--ping", "openai:gpt-4o-mini",
                     "--key-env", "openai=OPENAI_API_KEY"]) in (0, 1)
    out = capsys.readouterr().out
    assert "ping openai:gpt-4o-mini: answered" in out
    assert "openai:gpt-4o-mini" in cli.load_tested_models()


def test_cli_config_flag_and_bad_key_env(tmp_path, capsys,
                                         monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "mine.toml"
    config.write_text('[brain]\nprovider = "openai"\n'
                      '[keys]\nopenai = "OPENAI_API_KEY"\n')
    assert cli.main(["models", "--config", str(config),
                     "--provider", "openai"]) == 0
    capsys.readouterr()
    with pytest.raises(SystemExit):
        cli.main(["models", "--key-env", "openai=sk-pasted-key"])
