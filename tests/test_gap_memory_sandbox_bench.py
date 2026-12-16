"""Gap build D: knowledge, sandbox desktop, benchmark harness,
and the server surface over them."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from deskdora import benchmark as bench
from deskdora.knowledge import KnowledgeStore, WebSearchTool, chunk_text
from deskdora.memory import MemoryStore
from deskdora.sandbox import SandboxDesktop, SandboxError, takeover_active
from deskdora.server import app

client = TestClient(app)


@pytest.fixture
def store(tmp_path):
    return KnowledgeStore(str(tmp_path / "knowledge.json"))


# ------------------------------------------------------------- knowledge

def test_document_search_with_citations(store):
    store.index_text(
        "Invoices",
        "Invoice 42 total is 900 rupees.\n\nPayment is due in March.",
        source="/docs/invoices.txt")
    store.index_text("Recipes", "Boil pasta in salted water.",
                     source="/docs/recipes.txt")
    result = store.search("invoice total rupees")
    assert result["method"] == "tfidf"
    hit = result["hits"][0]
    assert hit["kind"] == "document"
    assert hit["citation"]["source"] == "/docs/invoices.txt"
    assert hit["citation"]["line_start"] >= 1
    assert "900" in hit["citation"]["quote"]


def test_index_file_and_folder(store, tmp_path):
    (tmp_path / "a.md").write_text("# Alpha\nThe alpha project ships.")
    (tmp_path / "b.txt").write_text("Beta notes about gardening.")
    (tmp_path / "c.bin").write_bytes(b"\x00\x01")
    out = store.index_folder(str(tmp_path))
    assert len(out["indexed"]) == 2
    assert store.search("alpha project")["hits"]
    with pytest.raises(ValueError):
        store.index_file(str(tmp_path / "c.bin"))
    with pytest.raises(ValueError):
        store.index_file(str(tmp_path / "missing.txt"))


def test_answer_is_extractive_and_cited(store):
    store.index_text("Policy", "Refunds are issued within 30 days.",
                     source="policy.txt")
    answer = store.answer("how fast are refunds issued")
    assert "30 days" in answer["answer"]
    assert answer["citations"][0]["n"] == 1
    empty = store.answer("quantum chromodynamics lattice")
    assert empty["citations"] == []
    assert "Nothing" in empty["answer"]


def test_help_retrieval(store):
    hits = store.search_help("can money be set to free-run")
    assert hits
    assert hits[0]["citation"]["help_section"] in (
        "Confirmations", "Autonomy categories")


def test_episodes_and_narrative(store):
    store.add_episode("Tidy downloads", "success",
                      summary="Moved 12 files")
    store.add_episode("Tidy downloads", "failed",
                      summary="Folder was busy")
    hits = store.search_episodes("tidy downloads moved files")
    assert hits and hits[0]["kind"] == "episode"
    narrative = store.narrative(days=7)
    assert narrative["episodes"] == 2
    assert narrative["by_status"] == {"success": 1, "failed": 1}
    assert "Tidy downloads" in narrative["text"]


def test_element_docs(store):
    store.record_element("Files", "button", "New Folder",
                         "Creates a folder here")
    store.record_element("Files", "button", "New Folder")
    rows = store.elements(query="create folder")
    assert rows and rows[0]["name"] == "New Folder"
    assert rows[0]["seen"] == 2
    assert store.ingest_observation(
        "Editor", [{"role": "button", "name": "Save"},
                   {"role": "label", "name": ""}]) == 1


def test_embedding_honesty(store, tmp_path):
    status = store.embedding_status()
    assert status["available"] is False
    assert status["method"] == "tfidf"
    store.embedding_model_dir = str(tmp_path / "nope")
    assert "does not exist" in store.embedding_status()["reason"]
    store.embedding_model_dir = str(tmp_path)
    # Library absent in the test env, or present: either way the
    # status must name the real method and never claim downloads.
    status = store.embedding_status()
    assert status["method"] in ("tfidf", "embeddings")


def test_chunk_line_ranges():
    chunks = chunk_text("one\ntwo\n\n" + "word " * 300)
    assert chunks[0]["line_start"] == 1
    assert all(c["line_end"] >= c["line_start"] for c in chunks)


def test_web_search_unconfigured_is_honest():
    tool = WebSearchTool({})
    assert tool.status()["configured"] is False
    out = tool.search("anything")
    assert out["configured"] is False
    assert out["results"] == []
    assert "not configured" in out["error"]


def test_web_search_searxng_with_fake_opener():
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"results": [
                {"title": "Example", "url": "https://example.org",
                 "content": "A result"}]}).encode()

    def opener(req, timeout=None):
        seen["url"] = req.full_url
        return Resp()

    tool = WebSearchTool(
        {"provider": "searxng", "endpoint": "http://127.0.0.1:8888"},
        opener=opener)
    out = tool.search("desk dora")
    assert out["configured"] is True
    assert out["results"][0]["url"] == "https://example.org"
    assert "format=json" in seen["url"]


def test_web_search_provider_failure_is_reported():
    def opener(req, timeout=None):
        raise OSError("connection refused")

    tool = WebSearchTool(
        {"provider": "custom_json",
         "endpoint": "https://search.example.org/q"},
        opener=opener)
    out = tool.search("x")
    assert out["results"] == []
    assert "failed" in out["error"]


def test_memory_episodes_record_failures(tmp_path):
    mem = MemoryStore(str(tmp_path / "memory.json"))
    mem.learn_from_run("Tidy downloads", [], "failed")
    mem.learn_from_run("Tidy downloads", [], "success")
    snap = mem.snapshot()
    assert snap["episode_count"] == 2
    # Only the success became a habit.
    assert snap["habits"]["goals"] == {"tidy downloads": 1}
    assert "2 run(s)" in mem.narrative()["text"]
    reloaded = MemoryStore(str(tmp_path / "memory.json"))
    assert reloaded.snapshot()["episode_count"] == 2


# --------------------------------------------------------------- sandbox

def _no_tools(name):
    return None


def test_sandbox_unavailable_is_honest(tmp_path):
    box = SandboxDesktop(str(tmp_path / "sb"), which=_no_tools,
                         environ={})
    status = box.status()
    assert status["available"] is False
    assert status["running"] is False
    assert status["missing"]
    assert "needs one more tool" in status["note"]
    with pytest.raises(SandboxError):
        box.start()


def test_sandbox_checkpoints_and_restore(tmp_path):
    box = SandboxDesktop(str(tmp_path / "sb"), which=_no_tools,
                         environ={})
    os.makedirs(box.home)
    (tmp_path / "sb" / "home" / "a.txt").write_text("hello")
    made = box.checkpoint("before")
    assert made["file_count"] == 1
    with pytest.raises(SandboxError):
        box.checkpoint("before")
    (tmp_path / "sb" / "home" / "a.txt").write_text("changed")
    (tmp_path / "sb" / "home" / "b.txt").write_text("extra")
    out = box.restore("before")
    assert out["restored"] == "before"
    assert (tmp_path / "sb" / "home" / "a.txt").read_text() == "hello"
    assert not (tmp_path / "sb" / "home" / "b.txt").exists()
    # The replaced home was kept aside, not deleted.
    assert out["previous_home_kept_at"]
    assert os.path.isdir(out["previous_home_kept_at"])
    assert box.delete_checkpoint("before") == {"deleted": "before"}
    with pytest.raises(SandboxError):
        box.restore("../escape")


def test_sandbox_checkpoint_tamper_refused(tmp_path):
    box = SandboxDesktop(str(tmp_path / "sb"), which=_no_tools,
                         environ={})
    os.makedirs(box.home)
    (tmp_path / "sb" / "home" / "a.txt").write_text("hello")
    box.checkpoint("snap")
    target = tmp_path / "sb" / "checkpoints" / "snap" / "home" / "a.txt"
    target.write_text("tampered")
    with pytest.raises(SandboxError, match="changed"):
        box.restore("snap")


@pytest.mark.skipif(
    os.name != "posix",
    reason="the fake Xvfb is a #!/bin/sh script and Xvfb itself is "
           "a Linux display server; Windows cannot exec either")
def test_sandbox_fake_server_lifecycle(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "Xvfb"
    fake.write_text("#!/bin/sh\nsleep 30\n")
    fake.chmod(0o755)
    box = SandboxDesktop(
        str(tmp_path / "sb"),
        which=lambda name: str(fake) if name == "Xvfb" else None,
        environ={})
    status = box.start()
    try:
        assert status["running"] is True
        assert status["backend"] == "xvfb"
        assert status["display"].startswith(":")
        assert box.env_for_agent()["DISPLAY"] == status["display"]
        box.set_takeover(True)
        assert box.agent_should_pause() is True
        assert takeover_active(box.state_dir) is True
        with pytest.raises(SandboxError, match="stop the sandbox"):
            box.checkpoint("x")
            box.restore("x")
    finally:
        stopped = box.stop()
    assert stopped["running"] is False
    assert takeover_active(box.state_dir) is False


def test_sandbox_dead_process_not_running(tmp_path):
    box = SandboxDesktop(str(tmp_path / "sb"), which=_no_tools,
                         environ={})
    os.makedirs(box.state_dir)
    with open(box.session_path, "w") as fh:
        json.dump({"pid": 999999, "display": ":99",
                   "takeover": True}, fh)
    status = box.status()
    assert status["running"] is False
    assert status["display"] == ""


# ------------------------------------------------------------- benchmark

def test_harness_specs_export_and_validate(tmp_path):
    specs = bench.benchmark_specs()
    assert len(specs) == 25
    for spec in specs:
        assert bench.validate_spec(spec) == []
        assert spec["evaluator"]["type"] == "end_state_assertion"
    path = str(tmp_path / "specs.json")
    bench.save_specs(bench.fixture_tasks(), path)
    loaded = bench.load_specs(path)
    assert len(loaded) == len(bench.fixture_tasks())
    bad = dict(bench.fixture_tasks()[0])
    bad["evaluator"] = {"type": "checks",
                        "checks": [{"type": "telepathy",
                                    "path": "x"}]}
    assert bench.validate_spec(bad)


def test_fixture_tasks_score_every_check(tmp_path):
    results = bench.run_fixture_tasks(str(tmp_path / "fix"))
    summary = bench.score_results(results)
    assert summary["passed"] == summary["total"] == 8
    assert summary["mean_partial_score"] == 1.0
    assert all(r["executor"] == "fixture_executor" for r in results)
    report = bench.render_report(results)
    assert "8/8" in report
    assert "\u2014" not in report
    paths = bench.write_report(results, str(tmp_path / "out"))
    assert os.path.isfile(paths["markdown"])
    assert os.path.isfile(paths["json"])


def test_fixture_partial_credit_and_runner_failure(tmp_path):
    def lazy(spec, workdir):
        return {"status": "success"}  # does nothing

    results = bench.run_fixture_tasks(
        str(tmp_path / "fix"), runner=lazy,
        specs=bench.fixture_tasks()[:1])
    assert results[0]["verdict"] == "FAIL"
    assert 0 < results[0]["score"] < 1  # notes.txt check passes

    def boom(spec, workdir):
        raise RuntimeError("runner exploded")

    results = bench.run_fixture_tasks(
        str(tmp_path / "fix2"), runner=boom,
        specs=bench.fixture_tasks()[:2])
    assert len(results) == 2
    assert all("exploded" in r["error"] for r in results)


def test_fixture_path_escape_refused(tmp_path):
    spec = bench.fixture_tasks()[0]
    spec = json.loads(json.dumps(spec))
    spec["operations"] = [{"op": "write", "path": "../escape.txt",
                           "content": "x"}]
    results = bench.run_fixture_tasks(
        str(tmp_path / "fix"), specs=[spec])
    assert results[0]["verdict"] == "FAIL"
    assert not (tmp_path / "escape.txt").exists()


def test_compare_results():
    old = [{"id": "a", "verdict": "PASS"},
           {"id": "b", "verdict": "FAIL"}]
    new = [{"id": "a", "verdict": "FAIL"},
           {"id": "b", "verdict": "PASS"},
           {"id": "c", "verdict": "PASS"}]
    diff = bench.compare_results(old, new)
    assert diff["regressions"] == ["a"]
    assert diff["improvements"] == ["b"]
    assert diff["new_tasks"] == ["c"]


# ---------------------------------------------------------------- server

@pytest.fixture
def server_tmp(tmp_path, monkeypatch):
    from deskdora import server
    monkeypatch.setattr(server, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(server, "RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr(server, "CONFIG_PATH",
                        str(tmp_path / "config.json"))
    server._config_cache.update({"key": None, "data": None})
    for name in ("_KNOWLEDGE", "_SANDBOX", "_CONVERSATIONS"):
        if hasattr(server, name):
            monkeypatch.delattr(server, name)
    monkeypatch.setattr(
        server.MANAGER, "memory",
        MemoryStore(str(tmp_path / "memory.json")))
    return tmp_path


def _seed_run(tmp_path, run_id="20261215-100000-tidy-downloads"):
    run_dir = tmp_path / "runs" / run_id
    run_dir.mkdir(parents=True)
    events = [
        {"ts": time.time(), "kind": "run_start",
         "goal": "Tidy downloads", "planner_mode": "builtin",
         "source": "ui"},
        {"ts": time.time(), "kind": "plan", "steps": [
            {"action": "launch", "command": "thunar /tmp"},
            {"action": "done"}]},
        {"ts": time.time(), "kind": "step_result", "index": 0,
         "ok": True, "detail": "opened"},
        {"ts": time.time(), "kind": "confirmation",
         "approved": True},
        {"ts": time.time(), "kind": "run_end", "status": "success",
         "answer": "Downloads tidied"},
    ]
    with open(run_dir / "log.jsonl", "w") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")
    return run_id


def test_knowledge_api(server_tmp):
    res = client.post("/api/knowledge/documents", json={
        "title": "Invoices",
        "text": "Invoice total is 900 rupees, due in March."})
    assert res.status_code == 200
    res = client.get("/api/knowledge/search",
                     params={"q": "invoice total"})
    hit = res.json()["hits"][0]
    assert hit["citation"]["title"] == "Invoices"
    res = client.get("/api/knowledge/answer",
                     params={"q": "invoice total"})
    assert res.json()["citations"]
    res = client.get("/api/knowledge/help",
                     params={"q": "sandbox desktop checkpoints"})
    assert res.json()["hits"]
    res = client.post("/api/knowledge/web-search",
                      json={"query": "anything"})
    assert res.json()["configured"] is False
    res = client.post("/api/knowledge/episodes", json={
        "goal": "Tidy downloads", "status": "success",
        "summary": "Moved files"})
    assert res.status_code == 200
    res = client.get("/api/knowledge/narrative")
    assert res.json()["episodes"] >= 1
    res = client.post("/api/knowledge/elements", json={
        "app": "Files", "role": "button", "name": "New Folder",
        "description": "Creates a folder"})
    assert res.status_code == 200
    res = client.get("/api/knowledge/elements",
                     params={"q": "create folder"})
    assert res.json()[0]["name"] == "New Folder"
    status = client.get("/api/knowledge/status").json()
    assert status["documents"] == 1
    assert status["web_search"]["configured"] is False


def test_sandbox_api(server_tmp):
    status = client.get("/api/sandbox/status").json()
    assert "available" in status and "running" in status
    # Start and stop need explicit confirmation.
    assert client.post("/api/sandbox/start").status_code == 409
    res = client.post("/api/sandbox/checkpoints",
                      json={"name": "first"})
    assert res.status_code == 200
    res = client.post(
        "/api/sandbox/checkpoints/first/restore?confirm=true")
    assert res.status_code == 200
    res = client.delete(
        "/api/sandbox/checkpoints/first?confirm=true")
    assert res.status_code == 200
    res = client.post("/api/sandbox/takeover", json={"on": True})
    assert res.json()["takeover"] is True
    client.post("/api/sandbox/takeover", json={"on": False})


def test_benchmark_and_mcp_and_cost_api(server_tmp):
    harness = client.get("/api/benchmark/harness").json()
    assert len(harness["desktop_tasks"]) == 25
    assert len(harness["fixture_tasks"]) == 8
    assert client.post("/api/benchmark/fixture-run").status_code == 409
    out = client.post(
        "/api/benchmark/fixture-run?confirm=true").json()
    assert out["summary"]["passed"] == 8
    assert "Fixture executor" in out["note"]
    mcp = client.get("/api/mcp/client").json()
    assert mcp["available"] is True
    assert mcp["servers"] == []
    caps = client.post("/api/cost-caps",
                       json={"per_run_usd": 2.5,
                             "per_run_tokens": 10000}).json()
    assert caps["caps"]["per_run_usd"] == 2.5
    assert caps["enforced_caps"]["max_tokens"] == 10000
    assert client.post("/api/cost-caps",
                       json={"per_run_usd": -1}).status_code == 400


def test_conversations_tags_pin_archive_transcript(server_tmp):
    run_id = _seed_run(server_tmp)
    rows = client.get("/api/conversations").json()
    assert rows[0]["id"] == run_id
    assert rows[0]["tags"] == []
    res = client.post(f"/api/conversations/{run_id}/meta", json={
        "tags": ["home", "tidy"], "pinned": True})
    assert res.json()["pinned"] is True
    assert res.json()["tags"] == ["home", "tidy"]
    rows = client.get("/api/runs").json()
    assert rows[0]["pinned"] is True
    assert rows[0]["tags"] == ["home", "tidy"]
    res = client.post(f"/api/conversations/{run_id}/meta",
                      json={"archived": True})
    assert res.json()["archived"] is True
    rows = client.get("/api/conversations",
                      params={"include_archived": False}).json()
    assert rows == []
    md = client.get(f"/api/conversations/{run_id}/transcript")
    assert md.status_code == 200
    assert "Tidy downloads" in md.text
    assert "attachment" in md.headers["content-disposition"]
    js = client.get(f"/api/conversations/{run_id}/transcript",
                    params={"format": "json"})
    assert json.loads(js.text)["status"] == "success"
    assert client.get(f"/api/conversations/{run_id}/transcript",
                      params={"format": "pdf"}).status_code == 400
    assert client.post("/api/conversations/nope/meta",
                       json={"pinned": True}).status_code == 404


def test_demo_replay_api(server_tmp):
    run_id = _seed_run(server_tmp)
    rows = client.get("/api/demo/replays").json()
    assert rows[0]["run_id"] == run_id
    detail = client.get(f"/api/demo/replays/{run_id}").json()
    assert detail["goal"] == "Tidy downloads"
    # Either compiled with steps, or an honest reason it cannot be.
    if detail["replayable"]:
        assert detail["steps"]
        assert detail["model_calls"] == 0
    else:
        assert detail["error"]


def test_config_knowledge_sandbox_caps_roundtrip(server_tmp):
    res = client.post("/api/config", json={
        "knowledge": {"web_search": {
            "provider": "searxng",
            "endpoint": "http://127.0.0.1:8888",
            "api_key": "secret-key-1234"}},
        "sandbox": {"screen": "1024x768", "vnc": False},
        "cost_caps": {"per_day_usd": 5}})
    assert res.status_code == 200
    body = res.json()
    web = body["knowledge"]["web_search"]
    assert web["provider"] == "searxng"
    assert "api_key" not in web
    assert web["has_key"] is True
    assert web["key_last4"] == "1234"
    assert body["sandbox"]["screen"] == "1024x768"
    assert body["cost_caps"]["per_day_usd"] == 5
    # Blank key keeps the stored one.
    res = client.post("/api/config", json={
        "knowledge": {"web_search": {"provider": "searxng",
                                     "endpoint": "http://127.0.0.1:8888",
                                     "api_key": ""}}})
    assert res.json()["knowledge"]["web_search"]["has_key"] is True
    assert client.post("/api/config", json={
        "knowledge": {"web_search": {"provider": "nope"}}
    }).status_code == 400
    assert client.post("/api/config", json={
        "sandbox": {"screen": "big"}}).status_code == 400
    assert client.post("/api/config", json={
        "cost_caps": {"per_run_usd": -2}}).status_code == 400


def test_ui_surfaces_present():
    ui = client.get("/").text
    for marker in ("knowledgeQuery", "sandboxStartBtn",
                   "cfgCapRunUsd", "fixtureRunBtn", "convTags",
                   "cfgWebProvider", "demoReplay", "runFilters"):
        assert marker in ui, marker
    assert "<select" not in ui
    companion = client.get("/companion.html").text
    for marker in ("memQuery", "sandboxState", "costCapState",
                   "mcpClientState", "takeoverBtn"):
        assert marker in companion, marker
