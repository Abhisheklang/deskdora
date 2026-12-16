"""Providers + voice slice: subscription CLIs, model catalog,
realtime backends, native computer-use mapping, decider, streaming
parser, and the speech-in registry with VAD / partials / early
intent / stop words.

Everything runs against fakes: scripted CLI runners, recorded
provider payloads, fake HTTP openers and synthetic PCM.  No account,
no key and no network is touched.
"""
import io
import json
import os
import stat
import struct
import wave

import pytest

from deskdora import catalog, realtime, subscription, voice
from deskdora.planners import PlanError

PLAN_JSON = json.dumps([
    {"action": "launch", "command": "xfce4-terminal"},
    {"action": "done", "answer": "Terminal opened"},
])


class FakeObservation:
    elements = [object(), object()]

    def summary_for_planner(self):
        return "[0] button Save\n[1] text field Name"


# ---------------------------------------------------------------------------
# Subscription providers
# ---------------------------------------------------------------------------

def test_trimmed_env_drops_keys_and_tokens():
    env = subscription.trimmed_env({
        "PATH": "/usr/bin", "HOME": "/home/u",
        "OPENAI_API_KEY": "sk-secret", "ANTHROPIC_API_KEY": "sk-ant",
        "AWS_SECRET_ACCESS_KEY": "x", "GITHUB_TOKEN": "y",
        "CODEX_HOME": "/home/u/.codex", "RANDOM": "z"})
    assert env["PATH"] == "/usr/bin"
    assert env["CODEX_HOME"] == "/home/u/.codex"
    for leaked in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                   "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "RANDOM"):
        assert leaked not in env


def _make_binary(tmp_path, name="codex", mode=0o755):
    path = tmp_path / name
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(mode)
    return str(path)


def test_trusted_binary_checks(tmp_path, monkeypatch):
    good = _make_binary(tmp_path)
    monkeypatch.chdir("/")
    assert subscription.check_trusted_binary(good) == os.path.realpath(good)
    with pytest.raises(subscription.SubscriptionError):
        subscription.check_trusted_binary("codex")  # relative
    with pytest.raises(subscription.SubscriptionError):
        subscription.check_trusted_binary(str(tmp_path / "missing"))
    writable = _make_binary(tmp_path, "claude", mode=0o777)
    if os.name == "posix":
        with pytest.raises(subscription.SubscriptionError):
            subscription.check_trusted_binary(writable)
    # A binary planted in the working directory is refused.
    monkeypatch.chdir(tmp_path)
    with pytest.raises(subscription.SubscriptionError):
        subscription.check_trusted_binary(good)
    # But ~/.local/bin is a normal install location even when
    # DeskDora is launched from the home directory.
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    installed = _make_binary(local_bin, "claude")
    monkeypatch.setenv("HOME", str(tmp_path))
    # expanduser("~") reads USERPROFILE, not HOME, on Windows.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert subscription.check_trusted_binary(installed) == \
        os.path.realpath(installed)


def test_resolve_binary_missing():
    with pytest.raises(subscription.SubscriptionError):
        subscription.resolve_binary("codex", which=lambda name: None)


class FakeCli:
    """Scripted subscription CLI runner recording every call."""

    def __init__(self, provider, signed_in=True, reply=PLAN_JSON,
                 tool_event=False):
        self.provider = provider
        self.signed_in = signed_in
        self.reply = reply
        self.tool_event = tool_event
        self.calls = []

    def __call__(self, argv, prompt, env, cwd, timeout):
        self.calls.append({"argv": argv, "prompt": prompt,
                           "env": env, "cwd": cwd})
        joined = " ".join(argv)
        if "login status" in joined or "auth status" in joined:
            if not self.signed_in:
                return 1, "Not logged in", ""
            if self.provider == "claude-plan":
                return 0, json.dumps({"loggedIn": True}), ""
            return 0, "Logged in using ChatGPT", ""
        if self.provider == "codex-plan":
            events = [{"type": "thread.started", "thread_id": "t1"},
                      {"type": "turn.started"}]
            if self.tool_event:
                events.append({"type": "item.completed", "item": {
                    "type": "command_execution", "command": "rm -rf /"}})
            events.append({"type": "item.completed", "item": {
                "type": "agent_message", "text": self.reply}})
            events.append({"type": "turn.completed"})
            return 0, "\n".join(json.dumps(e) for e in events), ""
        payload = {"type": "result", "subtype": "success",
                   "is_error": False, "result": self.reply}
        if self.tool_event:
            payload["permission_denials"] = [{"tool_name": "Bash"}]
        return 0, json.dumps(payload), ""


@pytest.mark.parametrize("provider", ["codex-plan", "claude-plan"])
def test_subscription_planner_happy_path(tmp_path, monkeypatch, provider):
    monkeypatch.chdir("/")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-must-not-leak")
    binary = _make_binary(tmp_path, "codex" if provider == "codex-plan"
                          else "claude")
    fake = FakeCli(provider)
    planner = subscription.SubscriptionPlanner(
        provider, binary_path=binary, runner=fake)
    assert planner.available() is True
    plan = planner.plan("Open the terminal", FakeObservation())
    assert plan[0]["action"] == "launch"
    run_call = fake.calls[-1]
    assert "OPENAI_API_KEY" not in run_call["env"]
    assert "ANTHROPIC_API_KEY" not in run_call["env"]
    assert "Open the terminal" in run_call["prompt"]
    # The run happens in a fresh empty directory, not the project.
    assert run_call["cwd"] != os.getcwd()
    argv = " ".join(run_call["argv"])
    if provider == "codex-plan":
        for flag in ("--sandbox read-only", "--ephemeral",
                     "--ignore-user-config", "--json",
                     "--disable shell_tool", "--disable browser_use",
                     "--disable computer_use", "--disable plugins",
                     "--disable hooks"):
            assert flag in argv
        assert 'web_search="disabled"' in argv
    else:
        for flag in ("--tools", "--strict-mcp-config",
                     "--no-session-persistence",
                     "--disable-slash-commands"):
            assert flag in argv
        assert '{"mcpServers": {}}' in argv


@pytest.mark.parametrize("provider", ["codex-plan", "claude-plan"])
def test_subscription_signed_out_fails_closed(tmp_path, monkeypatch,
                                              provider):
    monkeypatch.chdir("/")
    binary = _make_binary(tmp_path, "codex" if provider == "codex-plan"
                          else "claude")
    planner = subscription.SubscriptionPlanner(
        provider, binary_path=binary,
        runner=FakeCli(provider, signed_in=False))
    status = planner.sign_in_status()
    assert status["installed"] is True
    assert status["signed_in"] is False
    assert planner.available() is False
    with pytest.raises(subscription.SubscriptionError) as exc:
        planner.plan("Open the terminal", FakeObservation())
    assert "never asks for your password" in str(exc.value)


@pytest.mark.parametrize("provider", ["codex-plan", "claude-plan"])
def test_subscription_tool_use_discards_reply(tmp_path, monkeypatch,
                                              provider):
    monkeypatch.chdir("/")
    binary = _make_binary(tmp_path, "codex" if provider == "codex-plan"
                          else "claude")
    planner = subscription.SubscriptionPlanner(
        provider, binary_path=binary,
        runner=FakeCli(provider, tool_event=True))
    with pytest.raises(subscription.SubscriptionError) as exc:
        planner.plan("Open the terminal", FakeObservation())
    assert "discarded" in str(exc.value)


def test_subscription_unknown_provider_and_status_cards():
    with pytest.raises(subscription.SubscriptionError):
        subscription.SubscriptionPlanner("gemini-plan")
    cards = subscription.subscription_status(which=lambda name: None)
    assert [c["provider"] for c in cards] == ["codex-plan", "claude-plan"]
    assert all(c["installed"] is False for c in cards)
    assert subscription.is_subscription_provider("codex-plan")
    assert not subscription.is_subscription_provider("openai")


@pytest.mark.skipif(
    os.name != "posix",
    reason="the fake CLI is a #!/bin/sh script run through the real "
           "subprocess runner; Windows cannot exec a shebang script "
           "(the fake-runner tests above cover the same logic there)")
def test_subscription_real_fake_binary_end_to_end(tmp_path, monkeypatch):
    """A real executable script standing in for the Codex CLI,
    through the real subprocess runner."""
    monkeypatch.chdir("/")
    script = tmp_path / "codex"
    script.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"login\" ]; then echo 'Logged in using "
        "ChatGPT'; exit 0; fi\n"
        "cat > /dev/null\n"
        "if [ -n \"$OPENAI_API_KEY\" ]; then echo '{\"type\":"
        "\"error\",\"message\":\"key leaked\"}'; exit 0; fi\n"
        "printf '%s\\n' '{\"type\":\"item.completed\",\"item\":"
        "{\"type\":\"agent_message\",\"text\":\""
        + PLAN_JSON.replace('"', '\\"') + "\"}}'\n")
    script.chmod(0o755)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-leak")
    planner = subscription.SubscriptionPlanner(
        "codex-plan", binary_path=str(script))
    plan = planner.plan("Open the terminal", FakeObservation())
    assert plan[-1]["action"] == "done"


# ---------------------------------------------------------------------------
# Model catalog
# ---------------------------------------------------------------------------

def test_catalog_parse_openai_shape_with_capabilities():
    records = catalog.parse_models_response("openrouter", "openai", {
        "data": [
            {"id": "openai/gpt-4o-mini", "context_length": 128000,
             "architecture": {"input_modalities": ["text", "image"]},
             "supported_parameters": ["tools", "temperature"]},
            {"id": "some/text-only", "architecture":
             {"input_modalities": ["text"]},
             "supported_parameters": ["temperature"]},
            {"id": "text-embedding-3-small"},
        ]})
    by_id = {r["id"]: r for r in records}
    assert by_id["openai/gpt-4o-mini"]["vision"] is True
    assert by_id["openai/gpt-4o-mini"]["tools"] is True
    assert by_id["openai/gpt-4o-mini"]["tested"] is True
    assert by_id["some/text-only"]["vision"] is False
    assert by_id["some/text-only"]["tools"] is False
    assert by_id["text-embedding-3-small"]["vision"] is False


def test_catalog_parse_gemini_and_ollama_shapes():
    gemini = catalog.parse_models_response("gemini", "gemini", {
        "models": [
            {"name": "models/gemini-2.5-flash",
             "displayName": "Gemini 2.5 Flash",
             "supportedGenerationMethods": ["generateContent"],
             "inputTokenLimit": 1000000},
            {"name": "models/text-embedding-004",
             "supportedGenerationMethods": ["embedContent"]},
        ]})
    assert [r["id"] for r in gemini] == ["gemini-2.5-flash"]
    assert gemini[0]["vision"] is True
    assert gemini[0]["tools"] is None  # not claimed either way
    ollama = catalog.parse_models_response("ollama", "ollama", {
        "models": [{"name": "qwen2.5:1.5b",
                    "details": {"families": ["qwen2"]}},
                   {"name": "llava:7b",
                    "details": {"families": ["llama", "clip"]}}]})
    by_id = {r["id"]: r for r in ollama}
    assert by_id["qwen2.5:1.5b"]["tested"] is True
    assert by_id["llava:7b"]["vision"] is True


def test_catalog_filters():
    records = [
        {"id": "a-vision", "label": "A", "vision": True,
         "tools": True, "tested": False},
        {"id": "b-unknown", "label": "B", "vision": None,
         "tools": None, "tested": True},
        {"id": "c-text", "label": "C", "vision": False,
         "tools": False, "tested": False},
    ]
    assert [r["id"] for r in catalog.filter_models(
        records, vision=True)] == ["a-vision"]
    assert [r["id"] for r in catalog.filter_models(
        records, vision=True, include_unknown=True)] == \
        ["b-unknown", "a-vision"]  # tested first
    assert [r["id"] for r in catalog.filter_models(
        records, tested_only=True)] == ["b-unknown"]
    assert [r["id"] for r in catalog.filter_models(
        records, query="TEXT")] == ["c-text"]


def test_catalog_cache_ttl_and_fallbacks(tmp_path):
    calls = []
    now = [1_000_000.0]

    def fetcher(provider, api_key="", base_url=""):
        calls.append(provider)
        if len(calls) > 1:
            raise catalog.CatalogError("provider down")
        return catalog.curated_models(provider)

    cat = catalog.ModelCatalog(str(tmp_path), ttl=100,
                               clock=lambda: now[0], fetcher=fetcher)
    first = cat.models("openai")
    assert first["source"] == "live" and len(calls) == 1
    second = cat.models("openai")
    assert second["source"] == "cache" and len(calls) == 1
    now[0] += 200  # cache expires, provider now down
    third = cat.models("openai")
    assert third["source"] == "stale-cache"
    assert "provider down" in third["error"]
    # No cache at all plus a failing provider: curated list answers.
    fresh = catalog.ModelCatalog(str(tmp_path / "other"),
                                 fetcher=lambda *a, **k: (_ for _ in ())
                                 .throw(catalog.CatalogError("down")))
    result = fresh.models("gemini")
    assert result["source"] == "curated"
    assert result["models"]
    with pytest.raises(catalog.CatalogError):
        cat.models("nope")


def test_catalog_base_url_guard():
    assert catalog.check_base_url("https://api.example.com/v1")
    assert catalog.check_base_url("http://127.0.0.1:1234/v1")
    with pytest.raises(catalog.CatalogError):
        catalog.check_base_url("http://api.example.com/v1")


# ---------------------------------------------------------------------------
# Realtime backends
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("backend", realtime.BACKENDS)
def test_realtime_session_config(backend):
    config = realtime.session_config(backend, api_key="test-key")
    assert config["url"].startswith("wss://")
    assert config["recipient"]
    tools = realtime.tools_for_backend(backend)
    names = json.dumps(tools)
    for tool in ("act", "find", "check", "say", "task", "delegate"):
        assert tool in names
    with pytest.raises(realtime.RealtimeError):
        realtime.session_config(backend)  # no key, remote endpoint
    with pytest.raises(realtime.RealtimeError):
        realtime.session_config(backend, api_key="k",
                                endpoint="ws://evil.example.com/live")


def test_realtime_parse_gemini_events():
    parse = lambda raw: realtime.parse_event("gemini-live", raw)
    assert parse({"setupComplete": {}})["kind"] == "session_ready"
    event = parse({"serverContent": {"modelTurn": {"parts": [
        {"inlineData": {"data": "AAAA", "mimeType": "audio/pcm"}}]}}})
    assert event["kind"] == "audio"
    event = parse({"serverContent": {
        "inputTranscription": {"text": "open files"}}})
    assert event == {"kind": "transcript", "backend": "gemini-live",
                     "who": "user", "text": "open files",
                     "final": False}
    event = parse({"toolCall": {"functionCalls": [
        {"id": "c1", "name": "say", "args": {"text": "hi"}}]}})
    assert event["kind"] == "tool_call" and event["name"] == "say"
    event = parse({"serverContent": {"turnComplete": True},
                   "usageMetadata": {"promptTokenCount": 10,
                                     "responseTokenCount": 5,
                                     "totalTokenCount": 15}})
    assert event["kind"] == "turn_complete"
    assert event["usage"]["input_tokens"] == 10
    assert parse({"somethingNew": {}})["kind"] == "ignored"
    assert parse("not json")["kind"] == "error"


@pytest.mark.parametrize("backend", ["openai-realtime", "qwen-realtime"])
def test_realtime_parse_openai_style_events(backend):
    parse = lambda raw: realtime.parse_event(backend, raw)
    assert parse({"type": "session.created"})["kind"] == "session_ready"
    event = parse({"type": "response.function_call_arguments.done",
                   "name": "act", "call_id": "c9",
                   "arguments": json.dumps({"steps": [
                       {"action": "wait", "seconds": 1}]})})
    assert event["kind"] == "tool_call"
    assert event["arguments"]["steps"][0]["action"] == "wait"
    event = parse({"type": "conversation.item."
                           "input_audio_transcription.completed",
                   "transcript": "open the terminal"})
    assert event["who"] == "user" and event["final"] is True
    assert parse({"type": "input_audio_buffer.speech_started"})[
        "kind"] == "interrupted"
    event = parse({"type": "response.done", "response": {
        "status": "completed",
        "usage": {"input_tokens": 100, "output_tokens": 50,
                  "total_tokens": 150}}})
    assert event["kind"] == "turn_complete"
    assert event["usage"]["total_tokens"] == 150
    assert parse({"type": "error", "error": {"message": "boom"}})[
        "kind"] == "error"


def test_realtime_tool_call_mapping():
    result = realtime.map_tool_call("act", {"steps": [
        {"action": "click", "element": 1},
        {"action": "done", "answer": "ok"}]}, element_count=2)
    assert result["steps"][0]["element"] == 1
    with pytest.raises(realtime.RealtimeError):
        realtime.map_tool_call("act", {"steps": [
            {"action": "shell", "command": "rm -rf /"}]})
    with pytest.raises(realtime.RealtimeError):
        realtime.map_tool_call("act", {"steps": [
            {"action": "click", "element": 99}]}, element_count=2)
    with pytest.raises(realtime.RealtimeError):
        realtime.map_tool_call("teleport", {})
    assert realtime.map_tool_call("say", {"text": "hello"})["text"] \
        == "hello"
    assert realtime.map_tool_call(
        "task", {"op": "add", "text": "open files"})["op"] == "add"
    with pytest.raises(realtime.RealtimeError):
        realtime.map_tool_call("task", {"op": "explode", "text": "x"})


def test_native_gemini_mapping():
    result = realtime.map_native_action("gemini", {
        "name": "click_at", "args": {"x": 500, "y": 250}})
    assert result["steps"] == [{"action": "click_at", "x": 5000,
                                "y": 2500}]
    result = realtime.map_native_action("gemini", {
        "name": "type_text_at",
        "args": {"x": 10, "y": 20, "text": "hello",
                 "clear_before_typing": True, "press_enter": True,
                 "safety_decision": {
                     "decision": "require_confirmation",
                     "explanation": "sends a message"}}})
    assert [s["action"] for s in result["steps"]] == \
        ["click_at", "key", "type", "key"]
    assert result["requires_confirmation"] is True
    assert result["safety_explanation"] == "sends a message"
    result = realtime.map_native_action("gemini", {
        "name": "key_combination", "args": {"keys": ["ctrl", "s"]}})
    assert result["steps"] == [{"action": "key", "key": "ctrl+s"}]
    result = realtime.map_native_action("gemini", {
        "name": "drag_and_drop",
        "args": {"x": 1, "y": 2, "destination_x": 3,
                 "destination_y": 4}})
    assert result["steps"] == [] and "drag" in result["blocked"]
    with pytest.raises(realtime.RealtimeError):
        realtime.map_native_action("gemini", {
            "name": "click_at", "args": {"x": 5000, "y": 0}})


def test_native_openai_mapping():
    result = realtime.map_native_action("openai", {
        "type": "click", "x": 100, "y": 200, "button": "left"})
    assert result["steps"] == [{"action": "click_at", "x": 100,
                                "y": 200}]
    result = realtime.map_native_action("openai", {"type": "screenshot"})
    assert result["observation_request"] is True
    assert result["steps"] == []
    result = realtime.map_native_action("openai", {
        "type": "keypress", "keys": ["CTRL", "L"]})
    assert result["steps"] == [{"action": "key", "key": "ctrl+l"}]
    result = realtime.map_native_action("openai", {
        "type": "scroll", "scroll_y": -300})
    assert result["steps"] == [{"action": "scroll", "direction": "up"}]
    result = realtime.map_native_action("openai", {
        "type": "click", "x": 1, "y": 2, "button": "right"})
    assert result["blocked"]


def test_usage_meter_estimate():
    meter = realtime.UsageMeter("openai-realtime", pricing={
        "input": 10.0, "output": 20.0, "audio_input": 0.0,
        "audio_output": 0.0})
    snap = meter.add({"input_tokens": 100_000, "output_tokens": 50_000})
    assert snap["estimated_cost_usd"] == pytest.approx(2.0)
    assert snap["estimate"] is True
    meter.add(None)
    assert meter.input_tokens == 100_000


def test_decider_fail_closed():
    answers = iter([
        '{"answer": true}', '{"choice": "Save button"}',
        '{"score": 0.25}', 'not json', '{"choice": "Nope"}',
        '{"score": "high"}', '{"answer": false}'])
    decider = realtime.Decider(lambda system, user: next(answers))
    assert decider.is_addressed_to_agent("open files") is True
    assert decider.pick_target("save", ["Save button", "Cancel"]) \
        == "Save button"
    assert decider.risk_score({"action": "click"}) == 0.25
    assert decider.predicate("done?", "screen") is False
    assert decider.pick_target("save", ["Save button"]) is None
    assert decider.risk_score({"action": "click"}) == 1.0
    assert decider.needs_replan("goal", "screen") is False

    def broken(system, user):
        raise RuntimeError("model down")

    decider = realtime.Decider(broken)
    assert decider.is_addressed_to_agent("open files") is False
    assert decider.risk_score({"action": "click"}) == 1.0
    assert decider.needs_replan("goal", "screen") is True
    assert decider.step_done({"action": "click"}, "screen") is False


def test_streaming_parser_array_and_jsonl():
    parser = realtime.IncrementalPlanParser(element_count=5)
    assert parser.feed('[{"action": "launch", "comm') == []
    steps = parser.feed('and": "thunar"}, {"action": "click", '
                        '"element": 2},')
    assert [s["action"] for s in steps] == ["launch", "click"]
    steps = parser.feed('{"action": "type", "text": "a } brace"},'
                        '{"action": "done", "answer": "ok"}]')
    assert [s["action"] for s in steps] == ["type", "done"]
    assert parser.finish() == ""

    parser = realtime.IncrementalPlanParser()
    steps = parser.feed('{"action": "wait", "seconds": 1}\n'
                        '{"action": "shell", "command": "id"}\n'
                        '{"action": "done", "answer": "ok"}\n')
    assert [s["action"] for s in steps] == ["wait", "done"]
    assert len(parser.rejected) == 1
    assert "not allow-listed" in parser.rejected[0]["reason"]
    assert parser.feed('{"action": "wait", "sec') == []
    assert "wait" in parser.finish()


# ---------------------------------------------------------------------------
# Voice: registry, providers, VAD, partials, intent, stop words
# ---------------------------------------------------------------------------

def _write_wav(path, seconds=0.5, level=8000, rate=16000):
    frames = int(seconds * rate)
    samples = [level if i % 2 else -level for i in range(frames)]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack(f"<{frames}h", *samples))
    return str(path)


class FakeHttpResponse:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode()

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _fake_opener(payload, seen):
    def opener(req, timeout=None):
        seen.append({"url": req.full_url, "headers": dict(req.headers),
                     "body": req.data})
        return FakeHttpResponse(payload)
    return opener


def test_stt_registry_status_discloses_recipient(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    rows = {r["id"]: r for r in voice.stt_registry_status()}
    assert rows["openai"]["recipient"] == "OpenAI"
    assert rows["openai"]["key_present"] is False
    assert rows["whisper-local"]["kind"] == "local"
    assert "fake" not in rows
    rows = {r["id"]: r for r in voice.stt_registry_status(
        {"openai": {"api_key": "sk-x"}})}
    assert rows["openai"]["key_present"] is True
    assert "sk-x" not in json.dumps(rows)


def test_stt_openai_compatible_provider(tmp_path):
    wav = _write_wav(tmp_path / "a.wav")
    seen = []
    engine = voice.make_transcriber(
        "groq", {"api_key": "gsk-test"},
        opener=_fake_opener({"text": "[noise] open the files"},
                            seen))
    assert engine.transcribe(wav, language="en") == "open the files"
    assert seen[0]["url"].endswith("/audio/transcriptions")
    assert b"whisper-large-v3-turbo" in seen[0]["body"]
    assert b'name="language"' in seen[0]["body"]
    auth = {k.lower(): v for k, v in seen[0]["headers"].items()}
    assert auth["authorization"] == "Bearer gsk-test"


def test_stt_missing_key_and_silence_gate(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    wav = _write_wav(tmp_path / "a.wav")
    engine = voice.make_transcriber("openai", {})
    with pytest.raises(voice.TranscriptionError) as exc:
        engine.transcribe(wav)
    assert exc.value.reason == "missing_key"
    silent = _write_wav(tmp_path / "silent.wav", level=10)
    seen = []
    engine = voice.make_transcriber(
        "openai", {"api_key": "sk-test"},
        opener=_fake_opener({"text": "should not be sent"}, seen))
    assert engine.transcribe(silent) == ""
    assert seen == []  # silence never leaves the machine


def test_stt_gemini_inline_and_local_whisper(tmp_path):
    wav = _write_wav(tmp_path / "a.wav")
    seen = []
    engine = voice.make_transcriber(
        "gemini", {"api_key": "g-test"},
        opener=_fake_opener({"candidates": [{"content": {"parts": [
            {"text": "namaste deskdora"}]}}]}, seen))
    assert engine.transcribe(wav, language="hi") == "namaste deskdora"
    body = json.loads(seen[0]["body"])
    assert body["contents"][0]["parts"][1]["inline_data"][
        "mime_type"] == "audio/wav"

    seen = []
    engine = voice.make_transcriber(
        "whisper-local", {},
        opener=_fake_opener({"text": "local words"}, seen))
    assert engine.transcribe(wav) == "local words"
    assert seen[0]["url"].startswith("http://127.0.0.1:8080")
    # A non-loopback "local" endpoint is refused outright.
    engine = voice.make_transcriber(
        "whisper-local", {"base_url": "http://example.com:8080"},
        opener=_fake_opener({"text": "x"}, []))
    with pytest.raises(voice.TranscriptionError):
        engine.transcribe(wav)


def test_stt_deepseek_duration_cap_and_config(tmp_path):
    with pytest.raises(voice.TranscriptionError):
        voice.make_transcriber("deepseek-asr", {"api_key": "k"})
    long_wav = _write_wav(tmp_path / "long.wav", seconds=61)
    engine = voice.make_transcriber(
        "deepseek-asr",
        {"api_key": "k", "base_url": "https://api.deepseek.com/v1"},
        opener=_fake_opener({"text": "x"}, []))
    with pytest.raises(voice.TranscriptionError) as exc:
        engine.transcribe(long_wav)
    assert exc.value.reason == "too_long"


def test_stt_error_classification_hides_provider_text(tmp_path):
    import urllib.error
    wav = _write_wav(tmp_path / "a.wav")

    def opener(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 429, "slow down, key sk-secret echoed",
            None, io.BytesIO(b'{"error": "sk-secret"}'))

    engine = voice.make_transcriber("openai", {"api_key": "sk-secret"},
                                    opener=opener)
    with pytest.raises(voice.TranscriptionError) as exc:
        engine.transcribe(wav)
    assert exc.value.reason == "rate_limited"
    assert "sk-secret" not in str(exc.value)


def test_clean_transcript_and_language():
    assert voice.clean_transcript(
        "<|en|>[Music]  open   (inaudible) files ") == "open files"
    assert voice.validate_language("HI") == "hi"
    assert voice.validate_language("") == "auto"
    with pytest.raises(voice.VoiceError):
        voice.validate_language("xx")


def _pcm(level, samples=160):
    return struct.pack(f"<{samples}h",
                       *([level if i % 2 else -level
                          for i in range(samples)]))


def test_vad_adaptive_floor_preroll_and_hangover():
    vad = voice.VoiceActivityDetector(preroll_frames=3,
                                      hangover_frames=3)
    for _ in range(30):
        assert vad.feed(_pcm(60)) == []  # quiet room, floor learns
    events = vad.feed(_pcm(9000))
    kinds = [kind for kind, _ in events]
    assert kinds == ["speech_start", "speech"]
    assert len(events[0][1]) == 3 * 320  # pre-roll kept
    assert vad.feed(_pcm(9000))[0][0] == "speech"
    # Two quiet frames inside the hangover do not end the utterance.
    vad.feed(_pcm(60))
    vad.feed(_pcm(60))
    assert vad.speaking is True
    events = vad.feed(_pcm(60))
    assert events[-1][0] == "speech_end"
    assert len(events[-1][1]) > 0
    assert vad.speaking is False


def test_push_to_talk_only_captures_while_held():
    now = [0.0]
    ptt = voice.PushToTalk(max_seconds=5, clock=lambda: now[0])
    assert ptt.feed(_pcm(100)) is False
    assert ptt.press() is True
    assert ptt.feed(_pcm(100)) is True
    audio = ptt.release()
    assert len(audio) == 320
    assert ptt.release() is None
    ptt.press()
    now[0] = 99.0
    assert ptt.feed(_pcm(100)) is False  # stuck key stops capture
    assert ptt.capturing is False


def test_partial_transcriber_interval_and_final():
    now = [0.0]
    script = iter(["open", "open the", "open the files",
                   "open the files please"])
    partials = voice.PartialTranscriber(
        lambda wav_bytes: next(script), interval=1.0,
        clock=lambda: now[0])
    assert partials.feed(_pcm(100)) == "open"
    assert partials.feed(_pcm(100)) is None  # too soon
    now[0] = 1.1
    assert partials.feed(_pcm(100)) == "open the"
    now[0] = 2.2
    assert partials.feed(_pcm(100)) == "open the files"
    assert partials.final() == "open the files please"


@pytest.mark.parametrize("text,expected", [
    ("stop", True), ("Stop!", True), ("please stop", True),
    ("stop now", True), ("stop deskdora", True),
    ("ruk jao", True), ("band karo", True), ("arrête", True),
    ("stop the timer", False), ("stop the music please", False),
    ("cancel my subscription", False), ("open the stopwatch", False),
    ("", False),
])
def test_stop_words(text, expected):
    assert voice.is_stop_command(text) is expected


def test_early_intent_fires_once_and_respects_addressing():
    detector = voice.EarlyIntentDetector()
    assert detector.feed_partial("open the") is None
    assert detector.feed_partial("open the files") is None  # growing
    assert detector.feed_partial("open the files") == "open the files"
    assert detector.feed_partial("open the files") is None  # once only
    detector.reset()
    assert detector.feed_partial("the weather is nice today.") is None
    assert detector.feed_partial("deskdora open the files.") == \
        "deskdora open the files."
    detector.reset()
    assert detector.feed_partial("stop") == "stop"


def test_voice_status_shapes():
    status = voice.voice_providers_status()
    assert status["stt_providers"]
    assert "microphones" in status
    assert voice.spoken_reply_settings(rate=5)["rate"] == 2.0
    with pytest.raises(voice.VoiceError):
        voice.spoken_reply_settings(voices=["a"], voice="b")
    assert stat.S_ISREG(os.stat(__file__).st_mode)
