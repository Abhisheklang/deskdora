"""Lane B regression tests: companion scope, PIN throttle on
every path, Host allow-list, revocation, sessions, screen cap,
security headers, hashed PIN storage, LAN info and copy drift."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from deskdora import server

PIN = "24681012"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture()
def cfg(monkeypatch):
    conf = dict(server.DEFAULT_CONFIG)
    conf.update({"companion_pin": PIN, "screen_share": True,
                 "feature_companion": True})
    monkeypatch.setattr(server, "load_config", lambda: conf)
    monkeypatch.setattr(
        server.MANAGER, "frame_provider",
        lambda: (b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg"))
    server._pin_failures.clear()
    server._pin_locked_until.clear()
    server._clear_companion_sessions()
    server.MANAGER.screen_viewers = 0
    yield conf
    server._pin_failures.clear()
    server._pin_locked_until.clear()
    server._clear_companion_sessions()
    server.MANAGER.screen_viewers = 0


def remote(ip="192.168.1.50"):
    return TestClient(server.app, client=(ip, 50000))


def local():
    return TestClient(server.app, client=("127.0.0.1", 50000))


def pin_headers(pin=PIN):
    return {"x-companion-pin": pin}


# B1: throttle is central; correct PIN during lockout gets 429
# on status, guarded GET, screen and auth alike.
def test_b1_throttle_covers_every_pin_path(cfg):
    client = remote("192.168.1.77")
    for _ in range(10):
        assert client.get(
            "/api/status",
            headers=pin_headers("00000000")).status_code == 200
    # Locked out now: even the correct PIN is refused everywhere.
    assert client.get("/api/status",
                      headers=pin_headers()).status_code == 429
    assert client.get("/api/runs",
                      headers=pin_headers()).status_code == 429
    assert client.get("/api/screen.mjpg",
                      headers=pin_headers()).status_code == 429
    assert client.post("/api/companion/auth",
                       headers=pin_headers()).status_code == 429
    assert client.post("/api/kill",
                       headers=pin_headers()).status_code == 429
    # Another client is unaffected.
    assert remote().get("/api/runs",
                        headers=pin_headers()).status_code == 200


def test_b1_wrong_pin_counts_once_per_request(cfg):
    client = remote("192.168.1.78")
    client.get("/api/status", headers=pin_headers("00000000"))
    assert len(server._pin_failures["192.168.1.78"]) == 1
    client.get("/api/runs", headers=pin_headers("00000000"))
    assert len(server._pin_failures["192.168.1.78"]) == 2


# B2/B7: PIN and session scope is the companion allow-list only.
@pytest.mark.parametrize("method,path", [
    ("GET", "/api/config"), ("POST", "/api/config"),
    ("POST", "/api/providers/openai"),
    ("POST", "/api/disclosure/accept"),
    ("POST", "/api/access/key/generate?confirm=true"),
    ("POST", "/api/access/key/revoke"),
    ("GET", "/api/backup/export"),
    ("POST", "/api/backup/import"),
    ("DELETE", "/api/runs/some-run?confirm=true"),
    ("POST", "/api/sandbox/start?confirm=true"),
    ("POST", "/api/sandbox/stop?confirm=true"),
    ("GET", "/api/memory"), ("GET", "/api/diagnostics"),
    ("GET", "/api/runs/some-run/report"),
    ("GET", "/api/runs/some-run/screenshots/step0.png"),
    ("POST", "/api/cost-caps"),
    ("GET", "/api/companion/sessions"),
    ("POST", "/api/companion/disconnect"),
    ("POST", "/api/companion/pin/remove"),
    ("GET", "/api/companion/lan-info"),
])
def test_b2_pin_scope_refuses_desktop_actions(cfg, method, path):
    res = remote().request(method, path, headers=pin_headers(),
                           json={})
    assert res.status_code == 403, path


@pytest.mark.parametrize("path", [
    "/api/status", "/api/runs", "/api/queue", "/api/mcp",
    "/api/proposals", "/api/providers", "/api/sandbox/status",
    "/api/cost-caps", "/api/mcp/client",
])
def test_b2_pin_scope_allows_companion_reads(cfg, path):
    res = remote().get(path, headers=pin_headers())
    assert res.status_code == 200, path


def test_b2_status_and_providers_trimmed_for_companion(cfg):
    body = remote().get("/api/status", headers=pin_headers()).json()
    assert body["authenticated"] is True
    assert set(body["config"]) == {
        "has_pin", "feature_companion", "theme", "planner"}
    assert "guide" not in body and "compact" not in body
    prov = remote().get("/api/providers",
                        headers=pin_headers()).json()
    assert prov["state"] == {} and prov["customs"] == []
    assert all(set(r) == {"id", "label", "local"}
               for r in prov["registry"])
    mcp_client = remote().get("/api/mcp/client",
                              headers=pin_headers()).json()
    assert "config_path" not in mcp_client


def test_b7_session_is_read_only_and_scoped(cfg):
    client = remote()
    assert client.post("/api/companion/auth",
                       headers=pin_headers()).status_code == 200
    assert client.get("/api/runs").status_code == 200
    assert client.get("/api/config").status_code == 403
    assert client.post("/api/kill").status_code == 403
    assert client.post("/api/run",
                       json={"goal": "x"}).status_code == 403
    # Logout ends the session.
    assert client.post("/api/companion/logout").status_code == 200
    assert client.get("/api/runs").status_code == 401


def test_b7_session_idle_expiry_and_cap(cfg):
    client = remote()
    for _ in range(4):
        assert client.post("/api/companion/auth",
                           headers=pin_headers()).status_code == 200
    # Per-client cap: oldest sessions were disconnected.
    assert len(server.MANAGER.companion_sessions) == \
        server._SESSION_MAX_PER_CLIENT
    rec = next(iter(server.MANAGER.companion_sessions.values()))
    assert rec["client"] == "192.168.1.50"
    assert rec["expires"] - rec["created"] == \
        server._SESSION_ABSOLUTE_SECONDS
    # Idle expiry: backdate last_seen beyond the idle window.
    for record in server.MANAGER.companion_sessions.values():
        record["last_seen"] = time.time() - \
            server._SESSION_IDLE_SECONDS - 1
    assert client.get("/api/runs").status_code == 401


# B3: Host allow-list and state-changing GETs.
def test_b3_foreign_host_refused_everywhere(cfg):
    for path in ("/api/status", "/companion.html", "/",
                 "/logo.svg"):
        res = local().get(path, headers={"Host": "evil.example.com"})
        assert res.status_code == 403, path
    # LAN IP literal, machine name and .local hosts still work.
    for host in ("192.168.1.20:8765", "my-pc:8765",
                 "my-pc.local:8765", "127.0.0.1:8765"):
        res = local().get("/api/status", headers={"Host": host})
        assert res.status_code == 200, host


def test_b3_state_changing_get_refuses_cross_site(cfg):
    res = local().get("/api/mcp/client?discover=true", headers={
        "Sec-Fetch-Site": "cross-site"})
    assert res.status_code == 403
    res = local().get("/api/catalog/openai", headers={
        "Origin": "https://evil.example",
        "Host": "127.0.0.1:8765"})
    assert res.status_code == 403
    # Companion cannot discover even same-origin.
    res = remote().get("/api/mcp/client?discover=true",
                       headers=pin_headers())
    assert res.status_code == 403
    # POST discover is desktop scope.
    res = remote().post("/api/mcp/client/discover",
                        headers=pin_headers())
    assert res.status_code == 403


# B4: public clients cannot use the PIN; LAN config validation.
def test_b4_public_client_pin_refused(cfg):
    client = remote("8.8.8.8")
    assert client.get("/api/runs",
                      headers=pin_headers()).status_code == 403
    assert client.post("/api/companion/auth",
                       headers=pin_headers()).status_code == 403


def test_b4_lan_requires_pin_and_private_host(monkeypatch):
    conf = dict(server.DEFAULT_CONFIG)
    monkeypatch.setattr(server, "load_config", lambda: conf)
    saved = {}
    monkeypatch.setattr(server, "save_config",
                        lambda c: saved.update(c))
    res = local().post("/api/config",
                       json={"companion_lan_enabled": True})
    assert res.status_code == 400
    res = local().post("/api/config", json={
        "companion_pin": PIN, "companion_lan_enabled": True,
        "companion_lan_host": "8.8.8.8"})
    assert res.status_code == 400
    res = local().post("/api/config", json={
        "companion_pin": PIN, "companion_lan_enabled": True,
        "companion_lan_host": "192.168.1.20"})
    assert res.status_code == 200


def test_b8_lan_info_url_qr_and_bind_state(cfg):
    cfg["companion_lan_enabled"] = True
    cfg["companion_lan_host"] = "192.168.1.20"
    body = local().get("/api/companion/lan-info").json()
    assert body["url"] == "http://192.168.1.20:8765/companion.html"
    assert "<svg" in body["qr_svg"]
    assert "not encrypted" in body["warning"]
    assert body["serving_lan"] is False


# B5: companion off, PIN change/remove, disconnect revoke.
def test_b5_companion_off_refuses_pin_everywhere(cfg):
    client = remote()
    assert client.post("/api/companion/auth",
                       headers=pin_headers()).status_code == 200
    cfg["feature_companion"] = False
    assert client.get("/api/runs",
                      headers=pin_headers()).status_code == 403
    assert client.post("/api/run", headers=pin_headers(),
                       json={"goal": "x"}).status_code == 403
    assert client.get("/api/runs").status_code == 401
    assert client.get("/companion.html").status_code == 403
    # Loopback is unaffected.
    assert local().get("/api/config").status_code == 200


def test_b5_disconnect_and_pin_remove(cfg, monkeypatch):
    client = remote()
    assert client.post("/api/companion/auth",
                       headers=pin_headers()).status_code == 200
    body = local().get("/api/companion/sessions").json()
    assert body["count"] == 1
    assert body["sessions"][0]["client"] == "192.168.1.50"
    assert "token" not in json.dumps(body)
    res = local().post("/api/companion/disconnect")
    assert res.json()["disconnected"] == 1
    assert client.get("/api/runs").status_code == 401
    # PIN remove writes a config with no PIN and no hash.
    saved = {}
    monkeypatch.setattr(server, "save_config",
                        lambda c: saved.update(c))
    assert client.post("/api/companion/auth",
                       headers=pin_headers()).status_code == 200
    res = local().post("/api/companion/pin/remove")
    assert res.status_code == 200
    assert saved["companion_pin"] == ""
    assert saved["companion_pin_hash"] == ""
    assert len(server.MANAGER.companion_sessions) == 0


def test_b5_config_save_revokes_sessions(monkeypatch):
    conf = dict(server.DEFAULT_CONFIG)
    conf.update({"companion_pin": PIN, "screen_share": True,
                 "feature_companion": True})
    monkeypatch.setattr(server, "load_config", lambda: conf)
    monkeypatch.setattr(server, "save_config", lambda c: None)
    server._clear_companion_sessions()
    server.MANAGER.companion_sessions["tok"] = {
        "expires": time.time() + 3600, "created": time.time(),
        "last_seen": time.time(), "client": "192.168.1.50",
        "user_agent": ""}
    # Turning screen share off disconnects paired phones.
    res = local().post("/api/config", json={"screen_share": False})
    assert res.status_code == 200
    assert len(server.MANAGER.companion_sessions) == 0


# B9: viewer cap.
def test_b9_screen_viewer_cap(cfg):
    server.MANAGER.screen_viewers = server._SCREEN_MAX_VIEWERS
    res = remote().get("/api/screen.mjpg", headers=pin_headers())
    assert res.status_code == 429


def test_b9_screen_rechecks_share_after_capture(cfg):
    def toggle_off():
        cfg["screen_share"] = False
        return b"\xff\xd8fake", "image/jpeg"
    server.MANAGER.frame_provider = toggle_off
    with remote().stream("GET", "/api/screen.mjpg",
                         headers=pin_headers()) as resp:
        assert resp.status_code == 200
        body = b"".join(resp.iter_bytes())
    assert b"fake" not in body
    assert server.MANAGER.screen_viewers == 0


# B10: security headers on success and guard refusals; desktop
# shell not served to the LAN.
def test_b10_security_headers_everywhere(cfg):
    for res in (local().get("/api/status"),
                remote().get("/api/config"),
                local().get("/api/status",
                            headers={"Host": "evil.example.com"}),
                remote().get("/companion.html")):
        assert "frame-ancestors 'none'" in \
            res.headers["content-security-policy"]
        assert res.headers["x-frame-options"] == "DENY"
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["cache-control"] == "no-store"


def test_b10_desktop_shell_not_served_to_lan(cfg):
    assert remote().get("/").status_code == 403
    assert remote().get("/index.html",
                        headers=pin_headers()).status_code == 403
    assert remote().get("/companion.html").status_code == 200
    assert local().get("/").status_code == 200


# B11: hashed storage and migration.
def test_b11_pin_hash_round_trip_and_migration(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(
        {"companion_pin": "legacy-pin-1", "theme": "light"}))
    monkeypatch.setattr(server, "CONFIG_PATH", str(config_path))
    monkeypatch.setattr(server, "DATA_DIR", str(tmp_path))
    server._config_cache.update({"key": None, "data": None})
    cfg = server.load_config()
    assert cfg["companion_pin"] == ""
    assert server.verify_companion_pin(cfg, "legacy-pin-1")
    assert not server.verify_companion_pin(cfg, "wrong-pin-1")
    on_disk = config_path.read_text()
    assert "legacy-pin-1" not in on_disk
    assert "pbkdf2_sha256$" in on_disk
    # save_config never writes a plaintext PIN either.
    server.save_config({**cfg, "companion_pin": "brand-new-pin"})
    on_disk = config_path.read_text()
    assert "brand-new-pin" not in on_disk
    server._config_cache.update({"key": None, "data": None})
    assert server.verify_companion_pin(
        server.load_config(), "brand-new-pin")
    server._config_cache.update({"key": None, "data": None})


def test_b11_public_config_hides_hash():
    cfg = {"companion_pin": "", "companion_pin_hash": "pbkdf2$x"}
    out = server.public_config(cfg)
    assert out["has_pin"] is True
    assert "companion_pin" not in out
    assert "companion_pin_hash" not in out


# B14: MCP-marked approvals refused; source badge follows credential.
def test_b14_mcp_cannot_approve(cfg, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        server.MANAGER, "answer_confirmation",
        lambda cid, approved, **kw: seen.update(
            {"cid": cid, "approved": approved}) or {"ok": True})
    res = local().post("/api/confirmations/abc",
                       json={"approved": True},
                       headers={"x-deskdora-client": "mcp"})
    assert res.status_code == 403
    assert seen == {}
    res = local().post("/api/confirmations/abc",
                       json={"approved": False},
                       headers={"x-deskdora-client": "mcp"})
    assert res.status_code == 200


# Static UI/copy checks (B6, B11, B12, B13, B14).
def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def test_ui_companion_api_fetch_and_reauth():
    html = _read("src/deskdora/static/companion.html")
    assert "async function apiFetch" in html
    # The only raw fetch is inside apiFetch itself.
    assert html.count("await fetch(") == 1
    assert "authenticated === false" in html
    assert "CSS.escape(id)" in html
    assert 'inputmode="numeric"' not in html
    assert "mcp.enabled === false" in html
    assert "screenRetryAt" in html  # rearm with backoff
    assert "DISCONNECT THIS PHONE" in html


def test_ui_desktop_pin_lan_and_responsive():
    html = _read("src/deskdora/static/index.html")
    assert 'type="password" id="cfgPin"' in html
    assert "at least 8 characters" in html
    assert 'id="cfgLanEnabled"' in html
    assert 'id="lanQr"' in html
    assert 'id="disconnectPhonesBtn"' in html
    assert 'id="pinRemoveBtn"' in html
    assert "minmax(min(240px,100%),1fr)" in html
    assert "#draftGoal,#placePath{min-width:0 !important" in html
    assert "input[type=range]::-webkit-slider-thumb" in html
    assert "phone control over" not in html
    assert "const num =" in html


def test_readme_and_security_copy():
    readme = _read("README.md")
    assert "Ten tones" in readme
    assert "no macros to record. The accessibility tree" in readme
    assert "from v3.0.0" in readme
    assert "not encrypted" in readme
    assert "full-scope owner credential" in readme
    assert readme.count("docs/screenshots/") <= 6
    assert "deskdora-macos-arm64.dmg" in readme
    assert "—" not in readme
    security = _read("SECURITY.md")
    assert "not encrypted" in security
    assert "trusted home network" in security


def test_b15_version_consistency():
    assert "Version: 3.9.1" in _read("packaging/control")
    workflow = _read(".github/workflows/release.yml")
    assert "verify:" in workflow
    assert 'test "$TAG" = "v$version"' in workflow
