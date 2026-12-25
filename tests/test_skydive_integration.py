"""Integration wiring: modes, guide, disclosure, subscription
registry, catalog, voice settings, compact surface, confirmation
pill timing, history copy-log, instant grammar, streaming, risk
floor, takeover/Esc, clipboard scrubbing."""
import json
import os

import pytest

from deskdora import server
from deskdora.agent import Agent, StepFailure
from deskdora.audit import RunLog
from deskdora.drivers.base import DesktopDriver
from deskdora.perception import Element, Observation
from deskdora.planners import SUBSCRIPTION_REGISTRY, get_planner
from deskdora.safety import AllowList, ConfirmationGate, KillSwitch


class FakeDriver(DesktopDriver):
    id = "fake"
    implemented = frozenset()

    def __init__(self):
        self.elements = []
        self.clicks = []
        self.launched = []
        self.pressed = []
        self.clipboard = ""
        self.pointer = (100, 100)

    def observe(self):
        return Observation(elements=list(self.elements),
                           windows=[], texts={})

    def refind(self, element):
        return element

    def click(self, x, y):
        self.clicks.append((x, y))
        self.pointer = (x, y)

    def double_click(self, x, y):
        pass

    def type_text(self, text):
        pass

    def key(self, combo):
        pass

    def scroll(self, x, y, direction="down"):
        pass

    def launch(self, command):
        self.launched.append(command)
        return command

    def screenshot(self, path):
        return path

    def read_clipboard(self):
        return self.clipboard

    def active_window_title(self):
        return ""

    def activate_window(self, title):
        return True

    def press_element(self, element):
        self.pressed.append(element.name)
        return True

    def set_value(self, element, text):
        self.pressed.append((element.name, text))
        return True

    def focus_element(self, element):
        return True

    def pointer_position(self):
        return self.pointer


def el(app="thunar", name="Open"):
    return Element(idx=0, app=app, window="Files", role="button",
                   name=name, label=name, x=10, y=10, w=80, h=20)


def make_agent(tmp_path, driver, planner=None, **kw):
    events = []
    agent = Agent(
        planner=planner, planner_mode="builtin",
        gate=ConfirmationGate(lambda step, desc="": True),
        kill_switch=KillSwitch(
            stop_file=str(tmp_path / "STOP")),
        allow_list=AllowList(),
        run_log=RunLog(str(tmp_path), "goal", "builtin"),
        driver=driver, settle=0,
        on_event=lambda kind, **f: events.append((kind, f)), **kw)
    return agent, events


def test_subscription_registry_in_planners():
    assert set(SUBSCRIPTION_REGISTRY) == {"codex-plan", "claude-plan"}
    planner, label = get_planner("claude-plan")
    assert type(planner).__name__ == "SubscriptionPlanner"
    assert label == "claude-plan"


def test_guide_mode_draws_and_refuses_acting(tmp_path):
    driver = FakeDriver()
    agent, _events = make_agent(tmp_path, driver, mode="guide")
    result = agent.execute_plan("show me", [
        {"action": "draw", "shape": "box", "x": 10, "y": 10,
         "w": 80, "h": 30, "text": "Here"},
        {"action": "answer", "text": "This is the button."},
        {"action": "done", "answer": "shown"}])
    assert result["status"] == "success"
    assert driver.clicks == []
    assert result["guide"]["drawings"]
    agent, _events = make_agent(tmp_path, driver, mode="guide")
    result = agent.execute_plan("click it", [
        {"action": "click_at", "x": 5, "y": 5},
        {"action": "done", "answer": "x"}])
    assert result["status"] == "blocked"
    assert driver.clicks == []


def test_background_mode_element_only(tmp_path):
    driver = FakeDriver()
    driver.elements = [el()]
    agent, _ = make_agent(tmp_path, driver, mode="background",
                          bound_app="thunar")
    agent.plan_observation = driver.observe()
    result = agent.execute_plan("press", [
        {"action": "press_element", "element": 0},
        {"action": "done", "answer": "ok"}])
    assert result["status"] == "success"
    assert driver.pressed == ["Open"]
    assert driver.clicks == []
    agent, _ = make_agent(tmp_path, driver, mode="background",
                          bound_app="thunar")
    agent.plan_observation = driver.observe()
    result = agent.execute_plan("click point", [
        {"action": "click_at", "x": 5, "y": 5},
        {"action": "done", "answer": "x"}])
    assert result["status"] == "blocked"
    assert driver.clicks == []


def test_instant_grammar_runs_without_planner(tmp_path):
    driver = FakeDriver()
    agent, events = make_agent(tmp_path, driver, planner=None)
    result = agent.run("scroll down")
    assert result["status"] == "success"
    assert any(k == "instant_command" for k, _ in events)
    last, last_at = agent._last_instant, agent._last_instant_at
    agent, events = make_agent(tmp_path, driver, planner=None)
    agent._last_instant, agent._last_instant_at = last, last_at
    result = agent.run("again")
    assert result["status"] == "success"


def test_streaming_steps_execute_as_they_arrive(tmp_path):
    driver = FakeDriver()
    order = []

    class StreamPlanner:
        name = "stream"
        model = "fake"

        def plan_stream(self, goal, observation, history=None):
            order.append("yield-wait")
            yield {"action": "wait", "seconds": 0}
            order.append("after-wait-executed-check")
            yield {"action": "done", "answer": "streamed"}

        def plan(self, goal, observation, history=None):
            raise AssertionError("whole-plan path must not run")

    agent, _ = make_agent(tmp_path, driver, planner=StreamPlanner())
    result = agent.run("do it")
    assert result["status"] == "success"
    assert result["answer"] == "streamed"


def test_risk_floor_forces_confirmation(tmp_path):
    driver = FakeDriver()
    driver.elements = [el(name="Delete")]
    asked = []
    agent, _ = make_agent(tmp_path, driver)
    agent.gate = ConfirmationGate(
        lambda step, desc="": asked.append(step) or False)
    agent.plan_observation = driver.observe()
    result = agent.execute_plan("delete", [
        {"action": "click", "element": 0},
        {"action": "done", "answer": "x"}])
    assert asked, "risky target must confirm"
    assert result["status"] == "blocked"
    assert driver.clicks == []


def test_takeover_and_escape(tmp_path):
    driver = FakeDriver()
    agent, _ = make_agent(tmp_path, driver)
    agent.takeover.note_synthetic(100, 100)
    snap = agent.feed_takeover_mouse(300, 100)
    assert snap["paused"] is True
    snap = agent.resume_takeover()
    assert snap["paused"] is False
    agent.guide_board.apply(
        {"action": "draw", "shape": "point", "x": 5, "y": 5})
    first = agent.press_escape()
    assert first["action"] == "dismiss"
    second = agent.press_escape()
    assert second["action"] == "stop_all"
    assert agent.kill.is_tripped()


def test_clipboard_scrubbed_and_bounded(tmp_path):
    driver = FakeDriver()
    driver.clipboard = "token=supersecretvalue " + "x" * 30000
    agent, _ = make_agent(tmp_path, driver)
    detail = agent._exec_primitive(
        {"action": "read_clipboard", "name": "clipboard"})
    # Clipboard content is memory-only, never in answers.
    assert "clipboard" not in agent.answers
    assert "supersecretvalue" not in detail
    assert len(agent._clipboard_memory) <= 20000


@pytest.fixture()
def config_env(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(server, "CONFIG_PATH",
                        str(tmp_path / "config.json"))
    monkeypatch.setattr(server, "RUNS_DIR", str(tmp_path / "runs"))
    server._config_cache.update(key=None, data=None)
    server._subscription_cache.update(ts=0.0, value=None)
    return tmp_path


def test_disclosure_gate_blocks_remote_without_consent(config_env):
    cfg = server.load_config()
    cfg["planner"] = "openai"
    server.save_config(cfg)
    gate = server.disclosure_gate(server.load_config())
    assert gate["allowed"] is False
    assert "OpenAI" in gate["recipient"]["indicator"]
    server.disclosure_accept()
    gate = server.disclosure_gate(server.load_config())
    assert gate["allowed"] is True
    server.disclosure_withdraw()
    gate = server.disclosure_gate(server.load_config())
    assert gate["allowed"] is False
    assert gate["withdrawn"] is True


def test_mode_endpoint_and_config_validation(config_env):
    out = server.mode_set(server.ModeRequest(
        mode="background", bound_app="Files"))
    assert out["mode"] == "background"
    with pytest.raises(server.HTTPException):
        server.mode_set(server.ModeRequest(mode="background",
                                          bound_app=""))
    with pytest.raises(server.HTTPException):
        server.config_post({"disclosure_consent": {"accepted": True}})
    with pytest.raises(server.HTTPException):
        server.config_post({"confirmation_countdown": 999})


def test_guide_endpoints(config_env):
    server.MANAGER.guide_board.clear()
    out = server.guide_draw(server.GuideCommandRequest(command={
        "action": "draw", "shape": "circle", "cx": 50, "cy": 50,
        "r": 20, "text": "Look"}))
    assert out["board"]["drawings"]
    out = server.guide_clear()
    assert out["board"]["drawings"] == []


def test_catalog_and_subscription_endpoints(config_env):
    out = server.catalog_get("codex-plan")
    assert out["source"] == "plan"
    out = server.catalog_get("openai", tested_only=True)
    assert out["provider"] == "openai"
    assert all(m.get("tested") for m in out["models"])
    subs = server.subscriptions_get()
    assert {p["provider"] for p in subs["providers"]} == {
        "codex-plan", "claude-plan"}


def test_voice_settings_round_trip(config_env):
    out = server.voice_settings_save(server.VoiceSettingsRequest(
        stt_provider="local", language="hi", tts_rate=1.25))
    assert out["settings"]["language"] == "hi"
    status = server.voice_settings_get()
    assert status["settings"]["tts_rate"] == 1.25
    assert status["status"]["stt_providers"]


def test_compact_endpoint(config_env):
    out = server.compact_get()
    assert out["surface"] in ("tray", "menu_bar", "compact_window")
    assert out["modes"]


def test_history_copy_log_and_timing(config_env):
    run_dir = os.path.join(server.RUNS_DIR, "20261216-120000-test")
    os.makedirs(run_dir)
    events = [
        {"kind": "run_start", "goal": "tidy", "planner_mode": "builtin",
         "source": "ui"},
        {"kind": "step_result", "index": 0, "ok": True,
         "detail": "clicked token=supersecretvalue"},
        {"kind": "timing", "index": 0, "act_ms": 12.5},
        {"kind": "run_end", "status": "success", "answer": "done"},
    ]
    with open(os.path.join(run_dir, "log.jsonl"), "w") as fh:
        for event in events:
            fh.write(json.dumps(event) + "\n")
    out = server.run_copy_log("20261216-120000-test")
    assert "supersecretvalue" not in out["text"]
    assert "Timing:" in out["text"]
    detail = server.run_detail("20261216-120000-test")
    assert detail["timing_table"]
