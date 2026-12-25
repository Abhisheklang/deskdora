"""Integration gate for the gap build: the parts are wired into
the real run path, not just present as modules."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from deskdora import server, webhooks
from deskdora.agent import Agent
from deskdora.autonomy import AutonomyPolicy, evaluate
from deskdora.perception import Observation
from deskdora.planners import PlanError, _user_prompt, validate_plan
from deskdora.safety import ConfirmationGate, classify_step


def test_new_step_actions_validate_and_confirm():
    plan = [{"action": "mcp_tool", "server": "s", "tool": "t",
             "arguments": {"a": 1}},
            {"action": "browser_goto", "url": "https://example.com"},
            {"action": "done", "answer": "ok"}]
    assert validate_plan(plan) == plan
    for step in plan[:2]:
        assert classify_step(step) == "destructive"
        decision, _cat, significant = evaluate(
            AutonomyPolicy(), step)
        assert decision == "confirm" and significant
    # Money floor: a payment tool can never be free-run.
    money = {"action": "mcp_tool", "server": "s", "tool": "pay_invoice",
             "arguments": {}}
    decision, category, _ = evaluate(AutonomyPolicy(), money)
    assert category == "money" and decision == "confirm"
    with pytest.raises(PlanError):
        validate_plan([{"action": "browser_goto",
                        "url": "javascript:alert(1)"}])
    with pytest.raises(PlanError):
        validate_plan([{"action": "mcp_tool", "server": "s"}])


class FakeLog:
    dir = None

    def __init__(self):
        self.events = []

    def event(self, kind, **fields):
        self.events.append((kind, fields))

    def screenshot(self, tag="step"):
        return None

    def finish(self, status, **fields):
        self.events.append(("run_end", {"status": status}))


class FakeDriver:
    def observe(self):
        return Observation(elements=[], windows=[], texts={})

    def screenshot(self, path):
        with open(path, "wb") as fh:
            fh.write(b"png")


class FakeKill:
    def is_tripped(self):
        return False


class FakeAllow:
    def permits(self, command):
        return True


def make_agent(gate_policy, **kwargs):
    return Agent(object(), "builtin", ConfirmationGate(gate_policy),
                 FakeKill(), FakeAllow(), FakeLog(), settle=0,
                 driver=FakeDriver(), **kwargs)


def test_mcp_step_asks_once_through_real_gate():
    asked = []

    def policy(step, description=""):
        asked.append(step)
        return True

    class Manager:
        def call_tool(self, server_name, tool, arguments, gate=None,
                      **kw):
            # The MCP layer checks its own gate for mutating tools.
            step = {"action": "mcp_tool_call", "server": server_name,
                    "tool": tool, "arguments": arguments}
            assert gate.check(step, "call",
                              requires_confirmation=True)
            return {"text": "done", "is_error": False}

    agent = make_agent(policy, mcp_manager=Manager())
    result = agent.execute_plan("goal", [
        {"action": "mcp_tool", "server": "s", "tool": "send",
         "arguments": {"x": 1}},
        {"action": "done", "answer": "ok"}])
    assert result["status"] == "success"
    assert len(asked) == 1  # one confirmation, not two


def test_mcp_step_denied_never_calls_tool():
    class Manager:
        def call_tool(self, *a, **k):
            raise AssertionError("tool must not run")

    agent = make_agent(lambda step, description="": False,
                       mcp_manager=Manager())
    result = agent.execute_plan("goal", [
        {"action": "mcp_tool", "server": "s", "tool": "send",
         "arguments": {}},
        {"action": "done", "answer": "ok"}])
    assert result["status"] == "blocked"


def test_browser_goto_gated_in_agent_and_session():
    from deskdora.browser_dom import BrowserSession

    class FakePage:
        url = "about:blank"

        def goto(self, url, timeout=None):
            self.url = url

        def evaluate(self, script):
            return []

        def title(self):
            return "Example"

    session = BrowserSession()
    session._page = FakePage()
    gate = ConfirmationGate(lambda step, description="": False)
    declined = session.goto("https://example.com", gate=gate)
    assert declined["declined"] is True
    assert session._page.url == "about:blank"

    agent = make_agent(lambda step, description="": True,
                       browser_session=session)
    result = agent.execute_plan("goal", [
        {"action": "browser_goto", "url": "https://example.com"},
        {"action": "done", "answer": "ok"}])
    assert result["status"] == "success"
    assert session._page.url == "https://example.com"


def test_vision_fallback_when_tree_empty(monkeypatch, tmp_path):
    from deskdora import vision

    words = [vision.OcrWord("Save", 10, 10, 40, 12, 95.0, line=1),
             vision.OcrWord("Cancel", 70, 40, 50, 12, 93.0, line=2)]
    monkeypatch.setattr(vision, "run_ocr", lambda path: words)
    agent = make_agent(lambda s, description="": True)
    agent.log.dir = str(tmp_path)
    obs = agent._vision_fallback(
        Observation(elements=[], windows=[], texts={}))
    assert [m.label for m in obs.vision_marks] == ["Save", "Cancel"]
    summary = obs.summary_for_planner()
    assert "Save" in summary and "click_at" in summary
    # A non-empty tree never triggers OCR.
    from deskdora.perception import Element
    obs2 = Observation(
        elements=[Element(idx=0, app="a", window="w",
                          role="push button", name="OK",
                          x=0, y=0, w=10, h=10)],
        windows=[], texts={})
    assert not hasattr(agent._vision_fallback(obs2), "vision_marks")


def test_skill_instructions_reach_planner_prompt():
    class Registry:
        def skill_instructions(self, goal=""):
            return [{"name": "tidy", "instructions": "Sort by date.",
                     "matched": True}]

    agent = make_agent(lambda s, description="": True,
                       plugin_registry=Registry())
    context = agent._planner_extra_context("tidy downloads")
    assert "Sort by date." in context
    obs = Observation(elements=[], windows=[], texts={})
    prompt = _user_prompt("tidy downloads", obs,
                          extra_context=context)
    assert "Sort by date." in prompt


def _signed(secret, payload):
    body = json.dumps(payload).encode()
    ts = int(time.time())
    return body, {"X-DeskDora-Timestamp": str(ts),
                  "X-DeskDora-Signature": webhooks.sign(secret, body, ts),
                  "X-DeskDora-Delivery": os.urandom(8).hex(),
                  "Content-Type": "application/json"}


def test_inbound_webhook_endpoint(monkeypatch):
    monkeypatch.setenv("DESKDORA_WEBHOOK_SECRET", "test-secret-test-secret")
    server._inbound_trigger = None
    started = []
    monkeypatch.setattr(
        server.MANAGER, "start_run",
        lambda goal, planner=None, source="ui", dry_run=None:
        started.append((goal, source)) or {"ok": True, "goal": goal})
    client = TestClient(server.app)
    body, headers = _signed("test-secret-test-secret",
                            {"action": "run_task", "goal": "tidy up"})
    resp = client.post("/api/webhooks/inbound", content=body,
                       headers=headers)
    assert resp.status_code == 202
    assert started == [("tidy up", "webhook")]
    # Replay of the same delivery is refused.
    resp = client.post("/api/webhooks/inbound", content=body,
                       headers=headers)
    assert resp.status_code == 409
    # Bad signature is refused and starts nothing.
    body, headers = _signed("wrong", {"action": "kill"})
    resp = client.post("/api/webhooks/inbound", content=body,
                       headers=headers)
    assert resp.status_code == 401
    # Status action answers without starting a run.
    body, headers = _signed("test-secret-test-secret", {"action": "status"})
    resp = client.post("/api/webhooks/inbound", content=body,
                       headers=headers)
    assert resp.status_code == 202
    assert resp.json()["action"] == "status"
    server._inbound_trigger = None


def test_outbound_webhook_and_hook_delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DATA_DIR", str(tmp_path))
    received = []

    class Resp:
        status = 200

        def read(self, n=-1):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(req, timeout=None):
        received.append(req.full_url)
        return Resp()

    monkeypatch.setattr(webhooks, "_default_opener",
                        lambda: opener)
    (tmp_path / "webhooks.json").write_text(json.dumps({"targets": [
        {"url": "https://example.com/hook", "secret": "s"*20,
         "events": ["run_finished"], "enabled": True}]}))
    hook_dir = tmp_path / "plugins" / "log-runs"
    hook_dir.mkdir(parents=True)
    marker = tmp_path / "hook-ran.txt"
    (hook_dir / "manifest.json").write_text(json.dumps({
        "name": "log-runs", "version": "1.0.0", "type": "hook",
        "description": "record runs",
        "permissions": ["hook_command"], "event": "run_finished",
        "command": ["python3", "-c",
                    f"open({str(marker)!r}, 'w').write('ran')"]}))
    from deskdora.plugins import PluginRegistry
    PluginRegistry(str(tmp_path / "plugins")).enable(
        "log-runs", ["hook_command"])
    server.MANAGER._deliver_event(
        "run_finished", {"goal": "g", "status": "success"})
    assert received == ["https://example.com/hook"]
    assert marker.read_text() == "ran"


def test_pyproject_optional_extras():
    import tomllib
    root = os.path.join(os.path.dirname(__file__), "..")
    with open(os.path.join(root, "pyproject.toml"), "rb") as fh:
        data = tomllib.load(fh)
    extras = data["project"]["optional-dependencies"]
    assert any("playwright" in d for d in extras["browser"])
    assert any("comtypes" in d for d in extras["windows"])
    assert any("pyobjc" in d for d in extras["macos"])
    assert any("Pillow" in d for d in extras["vision"])
    assert data["project"]["version"] == "3.9.1"


def test_web_search_endpoint_must_be_http():
    from deskdora.knowledge import WebSearchTool
    tool = WebSearchTool({"provider": "custom_json",
                          "endpoint": "file:///etc/passwd#"})
    assert tool.status()["configured"] is False
    assert tool.search("q")["results"] == []
