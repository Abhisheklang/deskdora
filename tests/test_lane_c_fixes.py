import io
import json
import os
import time
import urllib.error
import zipfile

import pytest

from deskdora import backup, credentials, planners, plugins, sdk, updater, webhooks
from deskdora.apikey import ApiKeyStore
from deskdora.planning import BudgetExceeded, TokenBudget
from deskdora.planners import PlanError, validate_plan


def test_cost_caps_per_day_and_unpriced_refusal():
    budget = TokenBudget(
        max_day_cost_usd=1.0,
        prior_day_cost_usd=0.9,
        prices={"m": {"input_per_1k": 1.0, "output_per_1k": 1.0}},
    )
    with pytest.raises(BudgetExceeded):
        budget.check(input_tokens=200000, model="m")

    class Paid:
        name = "paid"
        model = "unknown-model"
        cloud = True
        extra_context = ""

        def plan(self, goal, observation, history=None):
            raise AssertionError("paid call must not happen")

    wrapped = planners.BudgetedPlanner(Paid(), TokenBudget(max_cost_usd=1.0))
    with pytest.raises(PlanError, match="cannot be enforced"):
        wrapped.plan("goal", None)
    with pytest.raises(PlanError, match="cannot be enforced"):
        list(wrapped.plan_stream("goal", None))


def test_backup_scrubs_routines_templates_and_words():
    doc = backup.build_backup(
        {"providers": {"x": {"api_key": "secret-value"}}, "disclosure_consent": {"accepted": True}},
        [
            {
                "name": "r",
                "goal": "g",
                "trigger": {"type": "folder_change", "path": "/tmp", "auth_token": "secret-value"},
                "params": [{"name": "p", "default": "x", "password": "secret-value"}],
            }
        ],
        [{"name": "t", "goal": "g", "api_key": "secret-value", "note": "keep"}],
    )
    text = json.dumps(doc)
    assert "secret-value" not in text
    assert "disclosure_consent" not in text
    parsed = backup.parse_backup(doc)
    assert parsed["templates"][0]["note"] == "keep"
    assert backup._is_secret_key("authorization")
    assert backup._is_secret_key("tokens")
    assert backup._is_secret_key("session_cookie")


def test_unknown_planner_and_ollama_exact_model(monkeypatch):
    with pytest.raises(PlanError, match="unknown planner"):
        planners.get_planner("typo-mode")
    planner = planners.OllamaPlanner(model="qwen2.5:1.5b")
    monkeypatch.setattr(
        planners, "_http_get_json", lambda *a, **k: {"models": [{"name": "qwen2.5:7b"}]}
    )
    assert planner.available() is False
    monkeypatch.setattr(
        planners, "_http_get_json", lambda *a, **k: {"models": [{"name": "qwen2.5:1.5b"}]}
    )
    assert planner.available() is True


def test_validate_plan_whitelist_and_ranges():
    bad = [
        [{"action": "click", "target": {"name_contains": "x", "nth": -1}}],
        [{"action": "click", "target": {}}],
        [{"action": "type_element", "text": "x"}],
        [{"action": "copy_region", "x": 0, "y": 0, "w": -1, "h": 10}],
        [{"action": "drag", "x1": 0, "y1": 0, "x2": 1, "y2": 1, "duration": 999}],
        [{"action": "multi_click_at", "x": 1, "y": 1, "count": 999}],
        [{"action": "done", "answer": "x", "surprise": 1}],
        [{"action": "extract", "pattern": "x", "name": ["bad"]}],
        [{"action": "click", "element": 0, "expect_text": 123}],
    ]
    for plan in bad:
        with pytest.raises(PlanError):
            validate_plan(plan)
    validate_plan(
        [{"action": "read_clipboard", "name": "clip"}, {"action": "done", "answer": "ok"}]
    )


def test_provider_url_and_gemini_quote_and_shape():
    with pytest.raises(PlanError):
        planners.validate_base_url("http://example.com/v1")
    with pytest.raises(PlanError):
        planners.validate_base_url("https://user:pass@example.com/v1")
    assert planners.validate_base_url("http://127.0.0.1:11434")
    gemini = planners.GeminiPlanner(
        "gemini", "Gemini", api_key="k", model="../evil?x=1", base_url="https://example.com/v1"
    )
    seen = {}

    def fake_http(url, body, headers, timeout, label):
        seen["url"] = url
        return {"candidates": [{"content": {"parts": [{"text": "[]"}]}}]}

    original = planners._http_json
    planners._http_json = fake_http
    try:
        assert gemini._complete("s", "u") == "[]"
    finally:
        planners._http_json = original
    assert "..%2Fevil%3Fx%3D1" in seen["url"]
    with pytest.raises(PlanError):
        planners._extract_json_plan(None)


def test_wrappers_do_not_leak_plan_stream():
    calls = []

    class Inner:
        name = "inner"
        model = "m"
        extra_context = ""

        def plan(self, goal, observation, history=None):
            calls.append("plan")
            return [{"action": "done", "answer": "ok"}]

        def plan_stream(self, goal, observation, history=None):
            calls.append("stream")
            yield {"action": "done", "answer": "raw"}

    budget = TokenBudget(max_calls=5)
    assert (
        list(planners.BudgetedPlanner(Inner(), budget).plan_stream("g", None))[0]["answer"] == "ok"
    )
    assert budget.totals()["calls"] == 1
    assert "stream" not in calls


def test_plugin_hash_and_typed_manifest(tmp_path):
    folder = tmp_path / "hooky"
    folder.mkdir()
    manifest = {
        "name": "hooky",
        "version": "1.0.0",
        "type": "hook",
        "permissions": ["hook_command"],
        "event": "run_finished",
        "command": ["python3", "-c", "print(1)"],
        "timeout": "not-a-number",
    }
    (folder / "manifest.json").write_text(json.dumps(manifest))
    registry = plugins.PluginRegistry(str(tmp_path))
    found = registry.list_all()
    assert found[0]["active"] is False and found[0]["error"]
    manifest["timeout"] = 5
    (folder / "manifest.json").write_text(json.dumps(manifest))
    registry = plugins.PluginRegistry(str(tmp_path))
    assert registry.enable("hooky", ["hook_command"])["active"] is True
    manifest["command"] = ["python3", "-c", "print(2)"]
    (folder / "manifest.json").write_text(json.dumps(manifest))
    registry = plugins.PluginRegistry(str(tmp_path))
    status = registry.status("hooky")
    assert status["active"] is False and status["manifest_changed"] is True


def test_webhooks_unsigned_redirect_replay_and_attempts():
    unsigned = webhooks.OutboundWebhooks(
        [{"url": "https://example.com/hook", "enabled": True, "events": ["run_finished"]}]
    )
    result = unsigned.deliver("run_finished", {})[0]
    assert result["ok"] is False and result["attempts"] == 0

    def opener(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 400, "no", {}, None)

    target = webhooks.OutboundWebhooks(
        [
            {
                "url": "https://example.com/hook",
                "enabled": True,
                "secret": "s" * 20,
                "events": ["run_finished"],
            }
        ],
        opener=opener,
        sleep=lambda _: None,
    )
    assert target.deliver("run_finished", {})[0]["attempts"] == 1

    secret = "s" * 20
    trigger = webhooks.InboundTrigger(secret)
    body = json.dumps({"action": "kill"}).encode()
    now = int(time.time())
    headers = {
        "X-DeskDora-Timestamp": str(now),
        "X-DeskDora-Signature": webhooks.sign(secret, body, now),
    }
    assert trigger.handle(headers, body)[0] == 400
    headers["X-DeskDora-Delivery"] = "one"
    assert trigger.handle(headers, body)[0] == 202
    assert trigger.handle(headers, body)[0] == 409
    assert webhooks.InboundTrigger("short").enabled is False
    with pytest.raises(webhooks.WebhookError):
        webhooks._check_url("http://example.com/hook")


def test_updater_shape_duplicates_and_manifest_binding(tmp_path):
    def opener(req, timeout=None):
        return io.BytesIO(json.dumps(["not", "dict"]).encode())

    with pytest.raises(updater.UpdateError):
        updater.check_for_update(opener=opener)
    package = tmp_path / "pkg.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("a.txt", "one")
        archive.writestr("a.txt", "two")
    with pytest.raises(updater.UpdateError, match="duplicate"):
        updater._extract_package(str(package), str(tmp_path / "out"))
    manifest = {"path": str(package), "sha256": updater.sha256_of(str(package))}
    with pytest.raises(updater.UpdateError, match="checksum file"):
        updater.verify_staged(manifest, checksum_text="0" * 64 + "  pkg.zip")


def test_credentials_hardening(tmp_path):
    path = tmp_path / "creds.json"
    path.write_text(json.dumps(["not", "dict"]))
    backend = credentials._EncryptedFileBackend(str(path), "passphrase", iterations=100000)
    with pytest.raises(credentials.CredentialError):
        backend.set("x", "y")
    path.write_text(
        json.dumps(
            {
                "x": {
                    "v": 1,
                    "salt": "AA==",
                    "nonce": "AA==",
                    "ciphertext": "",
                    "mac": "0" * 64,
                    "iterations": 99999999,
                }
            }
        )
    )
    with pytest.raises(credentials.CredentialError, match="damaged"):
        backend.get("x")


def test_apikey_corrupt_quarantine_and_atomic(tmp_path):
    path = tmp_path / "api-key.json"
    path.write_text("{broken")
    store = ApiKeyStore(str(path))
    assert store.status()["configured"] is False
    assert list(tmp_path.glob("api-key.json.corrupt-*"))
    key = store.generate()
    assert store.verify(key)
    if os.name != "nt":  # Windows uses ACLs, not POSIX modes
        assert oct(os.stat(path).st_mode)[-3:] == "600"


def test_sdk_guards():
    with pytest.raises(sdk.DeskDoraError):
        sdk.DeskDora(base_url="http://example.com")
    client = sdk.DeskDora(base_url="http://127.0.0.1:8765")
    with pytest.raises(sdk.DeskDoraError):
        list(client.stream_events(poll_interval=-1))


def test_server_secret_migration_and_corrupt_config(tmp_path, monkeypatch):
    from deskdora import server

    monkeypatch.setattr(server, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(server, "CONFIG_PATH", str(tmp_path / "config.json"))
    server._config_cache.update({"key": None, "data": None})
    server._credential_stores.clear()
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "companion_pin": "246810",
                "providers": {"openai": {"api_key": "sk-test-secret", "model": "gpt-test"}},
            }
        )
    )
    cfg = server.load_config()
    assert cfg["providers"]["openai"]["api_key"] == "sk-test-secret"
    on_disk = (tmp_path / "config.json").read_text()
    assert "sk-test-secret" not in on_disk
    assert "246810" not in on_disk
    assert server.public_config(cfg)["has_pin"] is True

    class Req:
        headers = {"x-companion-pin": "246810"}

    assert server._pin_matches(Req(), cfg) is True
    (tmp_path / "config.json").write_text("{broken")
    server._config_cache.update({"key": None, "data": None})
    cfg = server.load_config()
    assert cfg["planner"] == "auto"
    assert list(tmp_path.glob("config.json.corrupt-*"))


def test_backup_import_validator_rejects_planted_consent_and_url():
    from deskdora import server

    cfg = server._validate_imported_config(
        {
            "disclosure_consent": {"accepted": True},
            "unknown_key": 1,
            "providers": {"openai": {"base_url": "https://example.com/v1"}},
        }
    )
    assert cfg["disclosure_consent"] is None
    assert "unknown_key" not in cfg
    with pytest.raises(Exception):
        server._validate_imported_config(
            {"providers": {"openai": {"base_url": "http://evil.example/v1"}}}
        )


def test_packaging_metadata():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    pyproject = open(os.path.join(root, "pyproject.toml")).read()
    assert "package-data" in pyproject and "static/fonts" in pyproject
    assert os.path.isfile(os.path.join(root, "MANIFEST.in"))
    release = open(os.path.join(root, ".github/workflows/release.yml")).read()
    assert "already published; refusing" in release
    assert "needs: [verify" in release
