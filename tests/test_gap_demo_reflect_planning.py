"""Gap build part C: demonstration replay, reflection and
verification, and planning depth.  Every safety rule is checked
on the new paths too: replay confirms destructive and money
steps again, denied apps stay denied, and nothing auto-approves.
"""
import json
import os
import stat

import pytest

from deskdora.agent import Agent
from deskdora.audit import RunLog
from deskdora.autonomy import AutonomyPolicy
from deskdora.demo import (DemonstrationRecorder, DemoError,
                           ReceiptSigner, ReplayEngine, compile_script,
                           demonstration_from_events, load_script,
                           save_script, script_plan, verify_receipt)
from deskdora.drivers.base import DesktopDriver
from deskdora.perception import Element, Observation
from deskdora.planners import (BestOfNPlanner, BudgetedPlanner,
                               PlanError, best_of_n_plans)
from deskdora.planning import (AskUserQueue, BudgetExceeded,
                               CircuitOpen, ManagerWorkerRunner,
                               NoProgressBreaker, PlanningError,
                               SteerQueue, SubagentSpec, TaskDAG,
                               TokenBudget, compact_events,
                               compact_history, estimate_tokens,
                               run_subagents)
from deskdora.reflect import (IdempotencyLedger, LedgerConflict,
                              best_of_n, diff_snapshots, is_write_step,
                              run_with_critic, score_plan,
                              snapshot_observation, snapshot_state,
                              verify_step, write_key)
from deskdora.safety import (AllowList, ConfirmationGate, KillSwitch,
                             approve_all, deny_all)


def obs(elements=(), windows=(), texts=None):
    return Observation(elements=list(elements), windows=list(windows),
                       texts=dict(texts or {}))


def el(name, role="push button", app="editor", window="Doc", text=""):
    return Element(idx=0, app=app, window=window, role=role, name=name,
                   x=10, y=10, w=80, h=20, text=text)


# ----------------------------------------------------------------------
# demo: record, compile, replay
# ----------------------------------------------------------------------

def recorded_demo():
    recorder = DemonstrationRecorder("Save the note", source="run")
    recorder.record_step(
        {"action": "click",
         "target": {"role": "push button", "name_contains": "Save"}},
        ok=True, detail="clicked Save",
        after=obs([el("Saved")], ["Doc"], {"Doc": "Saved just now"}))
    recorder.record_step(
        {"action": "type", "text": "hello {{name}}"}, ok=True)
    return recorder.finish("success")


def test_compile_annotates_confirmation_and_variables():
    script = compile_script(recorded_demo())
    assert script["variables"] == ["name"]
    assert script["model_calls"] == 0
    # A named Save click is not destructive; typing is not either.
    assert script["steps"][0]["requires_confirmation"] is False
    assert script["steps"][0]["checks"]


def test_compile_refuses_failed_steps_and_bare_indexes():
    recorder = DemonstrationRecorder("goal")
    recorder.record_step({"action": "wait", "seconds": 1}, ok=False)
    with pytest.raises(DemoError, match="did not succeed"):
        compile_script(recorder.finish("failed"))

    recorder = DemonstrationRecorder("goal")
    recorder.record_step({"action": "click", "element": 4}, ok=True)
    with pytest.raises(DemoError, match="element index only"):
        compile_script(recorder.finish("success"))

    recorder = DemonstrationRecorder("goal")
    recorder.record_step(
        {"action": "click", "element": 4,
         "target": {"role": "push button", "exact_name": "Save"}},
        ok=True)
    script = compile_script(recorder.finish("success"))
    step = script["steps"][0]["step"]
    assert "element" not in step
    assert step["target"]["exact_name"] == "Save"


def test_script_round_trip_and_tamper_refusal(tmp_path):
    script = compile_script(recorded_demo())
    path = str(tmp_path / "script.json")
    save_script(script, path)
    assert load_script(path)["script_sha256"] == script["script_sha256"]
    data = json.loads(open(path).read())
    data["steps"][0]["step"]["target"]["name_contains"] = "Delete"
    open(path, "w").write(json.dumps(data))
    with pytest.raises(DemoError, match="altered"):
        load_script(path)


def test_missing_variable_refused_before_anything_runs():
    script = compile_script(recorded_demo())
    with pytest.raises(DemoError, match="not supplied"):
        script_plan(script, {})
    plan = script_plan(script, {"name": "Ada"})
    assert plan[1]["text"] == "hello Ada"


def money_script():
    recorder = DemonstrationRecorder("Buy the book")
    recorder.record_step(
        {"action": "click",
         "target": {"role": "push button", "name_contains": "Pay now"}},
        ok=True)
    return compile_script(recorder.finish("success"))


def test_replay_money_step_confirms_again_and_denial_blocks():
    script = money_script()
    assert script["steps"][0]["requires_confirmation"] is True
    assert script["steps"][0]["category"] == "money"
    ran = []
    # Even a free-run policy cannot waive the money floor, and
    # replay asks again on every run.
    policy = AutonomyPolicy({"apps": "free", "files": "free",
                             "web": "free", "messages": "free"})
    engine = ReplayEngine(lambda step: ran.append(step) or "paid",
                          gate=ConfirmationGate(deny_all),
                          autonomy=policy)
    receipt = engine.replay(script)
    assert receipt["status"] == "blocked"
    assert ran == []
    assert receipt["model_calls"] == 0

    engine = ReplayEngine(lambda step: ran.append(step) or "paid",
                          gate=ConfirmationGate(approve_all),
                          autonomy=policy)
    receipt = engine.replay(script)
    assert receipt["status"] == "success"
    assert len(ran) == 1
    assert receipt["steps"][0]["confirmed"] is True


def test_replay_without_gate_never_auto_approves():
    ran = []
    engine = ReplayEngine(lambda step: ran.append(step) or "x")
    receipt = engine.replay(money_script())
    assert receipt["status"] == "blocked"
    assert "does not approve its own steps" in receipt["reason"]
    assert ran == []


def test_replay_script_cannot_downgrade_confirmation():
    script = money_script()
    script["steps"][0]["requires_confirmation"] = False
    script["steps"][0]["category"] = "apps"
    ran = []
    engine = ReplayEngine(lambda step: ran.append(step) or "x",
                          gate=ConfirmationGate(deny_all))
    assert engine.replay(script)["status"] == "blocked"
    assert ran == []


def test_replay_denied_app_and_never_category_block():
    recorder = DemonstrationRecorder("Open vault")
    recorder.record_step({"action": "launch", "command": "keepassxc"},
                         ok=True)
    script = compile_script(recorder.finish("success"))
    ran = []
    engine = ReplayEngine(lambda step: ran.append(step) or "x",
                          gate=ConfirmationGate(approve_all),
                          denied_apps=["keepassxc"])
    receipt = engine.replay(script)
    assert receipt["status"] == "blocked"
    assert "deny list" in receipt["reason"]
    assert ran == []

    engine = ReplayEngine(lambda step: ran.append(step) or "x",
                          gate=ConfirmationGate(approve_all),
                          autonomy=AutonomyPolicy({"apps": "never"}))
    assert engine.replay(script)["status"] == "blocked"
    assert ran == []


def test_replay_readback_failure_stops_and_receipt_says_so():
    script = compile_script(recorded_demo())
    ran = []

    def executor(step):
        ran.append(step["action"])
        return "done step"

    engine = ReplayEngine(
        executor, gate=ConfirmationGate(approve_all),
        readback=lambda: obs([el("Other")], ["Doc"], {"Doc": "nope"}))
    receipt = engine.replay(script, variables={"name": "Ada"})
    assert receipt["status"] == "failed"
    assert "read-back verification failed" in receipt["reason"]
    assert ran == ["click"]  # the type step never ran


def test_replay_signed_receipt_hmac_and_tamper(tmp_path):
    signer = ReceiptSigner(str(tmp_path / "receipt.key"))
    assert signer.algorithm in ("HMAC-SHA256", "Ed25519")
    if os.name == "posix":
        # Windows has no POSIX mode bits (chmod there only toggles
        # read-only, and the file reports 0o666), so the owner-only
        # mode is only assertable where the OS carries it.
        mode = stat.S_IMODE(os.stat(tmp_path / "receipt.key").st_mode)
        assert mode == 0o600
    script = compile_script(recorded_demo())
    engine = ReplayEngine(
        lambda step: "ok", gate=ConfirmationGate(approve_all),
        readback=lambda: obs([el("Saved")], ["Doc"],
                             {"Doc": "Saved hello Ada"}),
        signer=signer)
    receipt = engine.replay(script, variables={"name": "Ada"})
    assert receipt["status"] == "success"
    assert receipt["signature"]["algorithm"] == signer.algorithm
    assert "tamper" in receipt["signature"]["note"] or \
        "altered" in receipt["signature"]["note"]
    assert verify_receipt(receipt, signer=signer)
    receipt["status"] = "failed"
    assert not verify_receipt(receipt, signer=signer)


def test_replay_ledger_makes_write_exactly_once(tmp_path):
    script = money_script()
    ledger = IdempotencyLedger(str(tmp_path / "ledger.json"))
    ran = []
    engine = ReplayEngine(lambda step: ran.append(step) or "paid",
                          gate=ConfirmationGate(approve_all),
                          ledger=ledger)
    first = engine.replay(script, replay_id="r1")
    second = engine.replay(script, replay_id="r1")
    assert first["status"] == second["status"] == "success"
    assert len(ran) == 1
    assert "not repeated" in second["steps"][0]["detail"]
    # A new replay id is a new intended purchase, and it still
    # confirms first.
    engine.replay(script, replay_id="r2")
    assert len(ran) == 2


def test_demonstration_from_audit_events():
    events = [
        {"kind": "run_start", "goal": "Save it"},
        {"kind": "plan", "steps": [
            {"action": "click",
             "target": {"name_contains": "Save"}},
            {"action": "wait", "seconds": 1},
            {"action": "done"}]},
        {"kind": "step_result", "index": 0, "ok": True,
         "detail": "clicked"},
        {"kind": "step_result", "index": 1, "ok": True,
         "skipped": True, "detail": "skipped by user"},
    ]
    demo = demonstration_from_events(events)
    script = compile_script(demo)
    assert len(script["steps"]) == 1
    with pytest.raises(DemoError):
        demonstration_from_events([{"kind": "run_start", "goal": "x"}])


# ----------------------------------------------------------------------
# reflect: verdicts, diff, critic, judge, ledger
# ----------------------------------------------------------------------

def test_verify_step_pass_fail_unknown():
    step = {"action": "click", "target": {"name_contains": "Save"},
            "expect_text": "Saved"}
    assert verify_step(step, after=obs(texts={"Doc": "Saved"})).ok
    failed = verify_step(step, after=obs(texts={"Doc": "Error"}))
    assert failed.status == "failed"
    assert failed.subscores["expectation"] == 0.0
    unknown = verify_step({"action": "wait", "seconds": 1})
    assert unknown.status == "unknown"
    assert not unknown.ok
    assert verify_step(step, error="boom").status == "failed"


def test_verify_typed_text_readback_and_password_exempt():
    step = {"action": "type", "text": "Ada"}
    assert verify_step(step, after=obs([el("Name", "text",
                                           text="Ada")])).ok
    assert verify_step(step, after=obs([el("Name", "text",
                                           text="")])).status == "failed"
    secret = {"action": "type", "text": "hunter2",
              "target": {"role": "password text"}}
    verdict = verify_step(secret, after=obs())
    assert verdict.status == "unknown"
    assert "never read" in verdict.reasons[0]


def test_diff_proves_nothing_else_changed():
    before = snapshot_state({"a.txt": "one", "b.txt": "two"})
    after = snapshot_state({"a.txt": "changed", "b.txt": "two"})
    report = diff_snapshots(before, after, allowed=("values.a.txt",))
    assert report.ok
    assert report.changed == ["values.a.txt"]
    report = diff_snapshots(before, after)
    assert not report.ok
    assert report.unexpected == ["values.a.txt"]

    before_obs = snapshot_observation(obs([el("Save")], ["Doc"]))
    after_obs = snapshot_observation(
        obs([el("Save"), el("Delete")], ["Doc", "Confirm"]))
    diff = diff_snapshots(before_obs, after_obs)
    assert diff.added and not diff.ok


def test_verify_step_scope_check():
    before = obs([el("Save")], ["Doc"], {"Doc": "draft"})
    after = obs([el("Save")], ["Doc"], {"Doc": "saved"})
    step = {"action": "click", "target": {"name_contains": "Save"}}
    verdict = verify_step(step, before=before, after=after,
                          allowed_changes=("texts.",))
    assert verdict.ok
    assert verdict.subscores["scope"] == 1.0
    verdict = verify_step(step, before=before, after=after,
                          allowed_changes=("windows",))
    assert verdict.status == "failed"


def test_critic_loop_is_bounded_and_feeds_back():
    calls = []

    def attempt(feedback, number):
        calls.append((feedback, number))
        return number

    from deskdora.reflect import Verdict
    result = run_with_critic(
        attempt,
        lambda value: Verdict("passed" if value >= 3 else "failed",
                              [f"try again after {value}"]),
        max_attempts=99)  # clamped, never unbounded
    assert result.ok and result.value == 3
    assert calls[1][0] == "try again after 1"

    calls.clear()
    result = run_with_critic(
        attempt, lambda value: Verdict("failed", ["no"]),
        max_attempts=99)
    assert not result.ok
    assert len(calls) == 5


def test_plan_judge_subscores_and_best_of_n():
    good = [{"action": "click",
             "target": {"name_contains": "Save"}},
            {"action": "done"}]
    risky = [{"action": "click_at", "x": 1, "y": 2},
             {"action": "click", "element": 3},
             {"action": "wait", "seconds": 5},
             {"action": "wait", "seconds": 5}]
    invalid = [{"action": "rm_rf"}]
    assert score_plan(good).total > score_plan(risky).total
    assert score_plan(invalid).total == 0.0
    denied = score_plan(
        [{"action": "launch", "command": "keepassxc"},
         {"action": "done"}], denied_apps=["keepassxc"])
    assert denied.total == 0.0

    best, ranked = best_of_n([risky, invalid, good, good])
    assert best == good
    assert len(ranked) == 3  # duplicate judged once
    assert ranked[0].subscores["validity"] == 1.0

    generated = []
    best, _ranked = best_of_n(
        lambda i: generated.append(i) or good, n=99)
    assert best == good
    assert len(generated) == 5  # hard cap


def test_ledger_exactly_once_and_unknown_blocks(tmp_path):
    path = str(tmp_path / "ledger.json")
    ledger = IdempotencyLedger(path)
    ran = []
    result, performed = ledger.execute_once(
        "k1", lambda: ran.append(1) or "sent")
    assert (result, performed) == ("sent", True)
    result, performed = ledger.execute_once(
        "k1", lambda: ran.append(2) or "sent again")
    assert (result, performed) == ("sent", False)
    assert ran == [1]
    # Persisted: a fresh ledger over the same file still refuses.
    ledger2 = IdempotencyLedger(path)
    assert ledger2.status("k1") == "completed"
    with pytest.raises(LedgerConflict):
        ledger2.release_unknown("k1", confirmed_not_applied=True)

    def boom():
        raise RuntimeError("connection lost after send")

    with pytest.raises(RuntimeError):
        ledger.execute_once("k2", boom)
    assert ledger.status("k2") == "unknown"
    with pytest.raises(LedgerConflict, match="refusing to repeat"):
        ledger.execute_once("k2", lambda: "retry")
    with pytest.raises(LedgerConflict, match="confirmation"):
        ledger.release_unknown("k2")
    assert ledger.release_unknown("k2", confirmed_not_applied=True)
    assert ledger.execute_once("k2", lambda: "sent")[1] is True
    # Payloads are hashed, never stored.
    ledger.execute_once("k3", lambda: "ok",
                        payload={"password": "hunter2"})
    assert "hunter2" not in open(path).read()


def test_is_write_step_and_key_stability():
    assert is_write_step({"action": "click",
                          "target": {"name_contains": "Send"}})
    assert is_write_step({"action": "launch", "command": "thunar"})
    assert not is_write_step({"action": "click",
                              "target": {"name_contains": "Open"}})
    assert not is_write_step({"action": "wait", "seconds": 1})
    step = {"action": "click", "target": {"name_contains": "Send"}}
    assert write_key("goal", step) == write_key("goal", dict(step))
    assert write_key("goal", step, 1) != write_key("goal", step)


# ----------------------------------------------------------------------
# planning: budget, compaction, breaker, cards, steering, DAG
# ----------------------------------------------------------------------

def test_budget_caps_refuse_before_recording():
    budget = TokenBudget(max_tokens=100, max_calls=2,
                         max_cost_usd=0.05,
                         prices={"m": {"input_per_1k": 1.0,
                                       "output_per_1k": 2.0}})
    charge = budget.charge(label="plan", model="m",
                           input_tokens=10, output_tokens=10)
    assert charge["cost_usd"] == pytest.approx(0.03)
    snap = budget.snapshot()
    assert snap["totals"]["tokens"] == 20
    assert snap["by_label"]["plan"]["calls"] == 1
    with pytest.raises(BudgetExceeded, match="token cap"):
        budget.charge(input_tokens=90, output_tokens=0)
    assert budget.totals()["calls"] == 1
    assert budget.totals()["refused"] == 1

    calls = TokenBudget(max_calls=1)
    calls.charge(prompt_text="hello world")
    with pytest.raises(BudgetExceeded, match="call cap"):
        calls.charge(prompt_text="again")
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1


def test_compaction_keeps_safety_events_and_says_what_dropped():
    events = [{"kind": "run_start", "goal": "Save the note"}]
    events += [{"kind": "step_result", "index": i, "ok": True,
                "detail": "x" * 50} for i in range(60)]
    events.append({"kind": "confirmation", "approved": True,
                   "detail": "Pay now"})
    events.append({"kind": "step_result", "index": 99, "ok": False,
                   "error": "element gone"})
    compacted = compact_events(events, max_chars=2000, keep_recent=3)
    assert compacted["chars"] <= 2000
    assert compacted["dropped"] > 0
    assert "Goal: Save the note" in compacted["text"]
    assert "confirmation" in compacted["text"]
    assert "compacted" in compacted["text"]
    history = compact_history("a" * 5000, max_chars=1000)
    assert len(history) <= 1000
    assert "omitted" in history


def test_no_progress_breaker():
    breaker = NoProgressBreaker(max_repeats=3, max_failures=2)
    state = {"window": "Doc", "text": "same"}
    breaker.observe(state=state, ok=True, action="click")
    breaker.observe(state=state, ok=True, action="click")
    with pytest.raises(CircuitOpen, match="repeated"):
        breaker.observe(state=state, ok=True, action="click")
    assert breaker.tripped

    breaker = NoProgressBreaker(max_failures=2)
    breaker.observe(ok=False)
    breaker.observe(ok=True)  # success resets the failure count
    breaker.observe(ok=False)
    with pytest.raises(CircuitOpen, match="failed steps"):
        breaker.observe(ok=False)


def test_ask_user_cards_are_structured():
    queue = AskUserQueue()
    card = queue.ask("Which folder?", [
        {"id": "docs", "label": "Documents"},
        {"id": "down", "label": "Downloads"}],
        context="Two folders match", risk="Files will move")
    assert queue.pending()[0]["id"] == card.id
    with pytest.raises(PlanningError, match="not on this card"):
        queue.answer(card.id, option_id="etc")
    answered = queue.answer(card.id, option_id="docs")
    assert answered["answer"] == {"option_id": "docs"}
    with pytest.raises(PlanningError, match="already answered"):
        queue.answer(card.id, option_id="down")
    with pytest.raises(PlanningError, match="at least two options"):
        queue.ask("Only one?", [{"id": "a", "label": "A"}])
    free = queue.ask("Name?", [], allow_free_text=True)
    assert queue.wait(free.id, timeout=0.01) is None  # no default
    queue.answer(free.id, free_text="report")
    assert queue.wait(free.id)["status"] == "answered"


def test_steer_queue():
    queue = SteerQueue()
    queue.push("Use the Downloads folder", kind="constraint")
    queue.push("", kind="abort")
    items = queue.drain()
    assert [i["kind"] for i in items] == ["constraint", "abort"]
    assert len(queue) == 0
    with pytest.raises(PlanningError):
        queue.push("x", kind="override-safety")


def test_task_dag_order_blocking_and_retries():
    dag = TaskDAG()
    dag.add("a", "First")
    dag.add("b", "Second", depends_on=["a"])
    dag.add("c", "Third", depends_on=["b"])
    dag.add("d", "Independent")
    assert dag.topological_order()[:1] in (["a"], ["d"])
    order = dag.topological_order()
    assert order.index("a") < order.index("b") < order.index("c")

    with pytest.raises(PlanningError, match="cycle"):
        bad = TaskDAG()
        bad.add("x", "X", depends_on=["y"])
        bad.add("y", "Y", depends_on=["x"])
    with pytest.raises(PlanningError, match="unknown"):
        orphan = TaskDAG()
        orphan.add("x", "X", depends_on=["ghost"])
        orphan.validate()

    attempts = {"a": 0}

    def worker(node, inputs):
        if node.id == "a":
            attempts["a"] += 1
            raise RuntimeError("nope")
        return node.id

    dag2 = TaskDAG()
    dag2.add("a", "First", max_attempts=2)
    dag2.add("b", "Second", depends_on=["a"])
    result = ManagerWorkerRunner({"default": worker}).run(dag2)
    assert not result["ok"]
    assert attempts["a"] == 2
    statuses = {n["id"]: n["status"] for n in result["nodes"]}
    assert statuses == {"a": "failed", "b": "blocked"}


def test_subagents_bounded_and_failures_stated():
    specs = [SubagentSpec("one", "goal one"),
             SubagentSpec("two", "goal two")]
    out = run_subagents(
        specs,
        lambda spec: spec.goal if spec.name == "one"
        else (_ for _ in ()).throw(RuntimeError("stuck")))
    assert not out["ok"]
    assert out["results"]["one"]["status"] == "done"
    assert "stuck" in out["results"]["two"]["error"]
    with pytest.raises(PlanningError, match="at most"):
        run_subagents([SubagentSpec(str(i), "g") for i in range(20)],
                      lambda spec: None)


# ----------------------------------------------------------------------
# agent and planner wiring
# ----------------------------------------------------------------------

class FakeDriver(DesktopDriver):
    id = "fake"
    implemented = frozenset()

    def __init__(self):
        self.elements = [el("Save")]
        self.texts = {"Doc": "Saved"}
        self.clicks = []
        self.typed = []

    def observe(self):
        return obs(self.elements, ["Doc"], self.texts)

    def refind(self, element):
        return element

    def click(self, x, y):
        self.clicks.append((x, y))

    def double_click(self, x, y):
        pass

    def type_text(self, text):
        self.typed.append(text)

    def key(self, combo):
        pass

    def scroll(self, x, y, direction="down"):
        pass

    def launch(self, command):
        return command

    def screenshot(self, path):
        return path

    def read_clipboard(self):
        return ""

    def active_window_title(self):
        return "Doc"

    def activate_window(self, title):
        return True


def make_agent(tmp_path, driver=None, events=None, **kw):
    return Agent(planner=kw.pop("planner", None),
                 planner_mode="builtin",
                 gate=kw.pop("gate", ConfirmationGate(approve_all)),
                 kill_switch=KillSwitch(stop_file=str(tmp_path / "STOP")), allow_list=AllowList(),
                 run_log=RunLog(str(tmp_path), "goal", "builtin"),
                 driver=driver or FakeDriver(), settle=0,
                 on_event=lambda kind, **f: (events if events is not None
                                             else []).append((kind, f)),
                 **kw)


def test_agent_records_demonstration_and_replays_it(tmp_path):
    driver, events = FakeDriver(), []
    recorder = DemonstrationRecorder("Save the note")
    agent = make_agent(tmp_path, driver, events,
                       demonstration_recorder=recorder,
                       reflect_enabled=True)
    agent.plan_observation = driver.observe()
    result = agent.execute_plan("Save the note", [
        {"action": "click", "element": 0, "expect_text": "Saved"},
        {"action": "done", "answer": "saved"}])
    assert result["status"] == "success"
    assert result["reflections"][0]["status"] == "passed"
    script = compile_script(result["demonstration"])
    assert script["steps"][0]["step"]["target"]["exact_name"] == "Save"

    driver2 = FakeDriver()
    agent2 = make_agent(tmp_path, driver2, [])
    receipt = agent2.replay_demonstration(script)
    assert receipt["status"] == "success"
    assert receipt["model_calls"] == 0
    assert driver2.clicks


def test_agent_steering_abort_and_notes(tmp_path):
    queue = SteerQueue()
    queue.push("stop please", kind="abort")
    agent = make_agent(tmp_path, steer_queue=queue)
    result = agent.execute_plan("goal", [
        {"action": "wait", "seconds": 0.01}, {"action": "done"}])
    assert result["status"] == "killed"
    assert result["steps_executed"] == 0

    queue = SteerQueue()
    queue.push("prefer Downloads", kind="constraint")
    agent = make_agent(tmp_path, steer_queue=queue)
    result = agent.execute_plan("goal", [
        {"action": "wait", "seconds": 0.01}, {"action": "done"}])
    assert result["status"] == "success"
    assert agent.steering_notes == ["prefer Downloads"]


def test_agent_ledger_prevents_duplicate_send_on_replan(tmp_path):
    driver = FakeDriver()
    driver.elements = [el("Send")]
    ledger = IdempotencyLedger(str(tmp_path / "ledger.json"))
    plan = [{"action": "click",
             "target": {"name_contains": "Send"}},
            {"action": "done"}]
    agent = make_agent(tmp_path, driver, [],
                       idempotency_ledger=ledger)
    assert agent.execute_plan("Send the mail", plan)["status"] == \
        "success"
    agent2 = make_agent(tmp_path, driver, [],
                        idempotency_ledger=ledger)
    result = agent2.execute_plan("Send the mail", plan)
    assert result["status"] == "success"
    assert len(driver.clicks) == 1  # second send never happened


def test_agent_circuit_breaker_stops_repeated_screen(tmp_path):
    agent = make_agent(
        tmp_path,
        circuit_breaker=NoProgressBreaker(max_repeats=2))
    plan = [{"action": "wait", "seconds": 0.01},
            {"action": "wait", "seconds": 0.01},
            {"action": "wait", "seconds": 0.01},
            {"action": "done"}]
    result = agent.execute_plan("goal", plan)
    assert result["status"] == "failed"
    assert "no-progress breaker" in result["reason"]
    assert result["steps_executed"] == 2


def test_agent_ask_card_and_task_graph(tmp_path):
    agent = make_agent(tmp_path)
    card = agent.ask_user("Which folder?", ["Documents", "Downloads"])
    assert agent.ask_cards.pending()[0]["id"] == card.id

    dag = TaskDAG()
    dag.add("a", "First", goal="wait a bit")
    dag.add("b", "Second", goal="wait again", depends_on=["a"])

    class WaitPlanner:
        name = "wait"

        def plan(self, goal, observation, history=None):
            return [{"action": "wait", "seconds": 0.01},
                    {"action": "done"}]

    def factory(node):
        return make_agent(tmp_path, planner=WaitPlanner())

    result = agent.run_task_graph(dag, factory)
    assert result["ok"]


class ModelPlanner:
    name = "fake-model"
    model = "fake-1"

    def __init__(self, plans):
        self.plans = list(plans)
        self.calls = 0

    def plan(self, goal, observation, history=None):
        self.calls += 1
        return self.plans[min(self.calls - 1, len(self.plans) - 1)]


def test_budgeted_planner_caps_and_builtin_not_charged():
    good = [{"action": "wait", "seconds": 1}, {"action": "done"}]
    budget = TokenBudget(max_calls=1)
    planner = BudgetedPlanner(ModelPlanner([good]), budget)
    assert planner.plan("goal", None) == good
    assert budget.totals()["calls"] == 1
    with pytest.raises(PlanError, match="call cap"):
        planner.plan("goal", None)

    class BuiltinLike:
        name = "builtin"

        def plan(self, goal, observation, history=None):
            return good

    budget2 = TokenBudget(max_calls=0)
    planner2 = BudgetedPlanner(BuiltinLike(), budget2)
    assert not hasattr(planner2, "model")
    assert planner2.plan("goal", None) == good
    assert budget2.totals()["calls"] == 0


def test_best_of_n_planner_picks_judged_best():
    risky = [{"action": "click_at", "x": 1, "y": 2},
             {"action": "click", "element": 3}]
    good = [{"action": "click", "target": {"name_contains": "Save"}},
            {"action": "done"}]
    planner = ModelPlanner([risky, good, risky])
    wrapped = BestOfNPlanner(planner, n=3)
    assert wrapped.plan("goal", None) == good
    assert wrapped.last_ranking
    assert wrapped.model == "fake-1"
    plan, ranked = best_of_n_plans(ModelPlanner([good]), "goal", None,
                                   n=1)
    assert plan == good and ranked
