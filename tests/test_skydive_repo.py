"""Repository, onboarding and install slice.

Pins the disclosure and consent gate, the recipient indicator,
staged update install with rollback, launch at login, the DMG
script's unsigned honesty, workflow hardening (pinned actions,
permissions, timeouts, draft-only releases), and the palette
contrast ratios the accessibility doc promises.
"""

import hashlib
import importlib.util
import io
import json
import os
import re
import zipfile

import pytest

from deskdora import disclosure, updater

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


def _load_script(name):
    path = os.path.join(ROOT, ".github", "scripts", name)
    spec = importlib.util.spec_from_file_location(
        name.replace("-", "_").replace(".py", ""), path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ----------------------------------------------------------------------
# Disclosure and recipient
# ----------------------------------------------------------------------


def test_disclosure_names_every_data_category():
    ids = [c["id"] for c in disclosure.DATA_CATEGORIES]
    assert ids == [
        "task_text",
        "screen_image",
        "accessibility_tree",
        "ocr_text",
        "memory_summary",
        "run_history",
        "voice_audio",
    ]
    text = disclosure.disclosure_text()
    for category in disclosure.DATA_CATEGORIES:
        assert category["label"] in text
    assert "Password values, from any field, in any mode." in text
    assert "cannot be" in text and "switched off" in text


def test_recipient_builtin_and_local_are_on_device():
    builtin = disclosure.recipient_for("builtin")
    assert builtin["scope"] == "device"
    assert builtin["sends_off_device"] is False
    assert "Nothing is sent" in builtin["indicator"]
    ollama = disclosure.recipient_for("ollama", base_url="http://127.0.0.1:11434")
    assert ollama["scope"] == "device"
    assert "127.0.0.1:11434" in ollama["indicator"]


def test_recipient_cloud_names_provider_and_host():
    recipient = disclosure.recipient_for("anthropic", model="claude-sonnet-4-5")
    assert recipient["scope"] == "internet"
    assert recipient["host"] == "api.anthropic.com"
    assert recipient["indicator"] == (
        "Sending to Anthropic Claude (api.anthropic.com)."
    )
    assert "over the internet" in disclosure.recipient_line(recipient)


def test_recipient_base_url_wins_over_preset():
    proxied = disclosure.recipient_for(
        "openai", base_url="https://gateway.example.com/v1"
    )
    assert proxied["host"] == "gateway.example.com"
    lan = disclosure.recipient_for("lmstudio", base_url="http://192.168.1.20:1234/v1")
    assert lan["scope"] == "local-network"
    assert "local network" in lan["indicator"]


def test_recipient_unknown_fails_closed_and_strips_credentials():
    unknown = disclosure.recipient_for("some-new-provider")
    assert unknown["scope"] == "internet"
    assert unknown["sends_off_device"] is True
    sneaky = disclosure.recipient_for(
        "custom",
        label="Custom",
        base_url="https://user:secret@api.example.com/v1?key=abc",
    )
    assert sneaky["host"] == "api.example.com"
    assert "secret" not in sneaky["indicator"]
    assert "abc" not in sneaky["indicator"]


def test_indicator_is_persistent_text_with_aria_label():
    recipient = disclosure.recipient_for("openai")
    idle = disclosure.indicator_state(recipient)
    assert idle["visible"] is True
    assert idle["aria_label"] == idle["text"]
    active = disclosure.indicator_state(recipient, active=True)
    assert active["text"].startswith("Sending now to OpenAI")


# ----------------------------------------------------------------------
# Consent gate: skip is not consent
# ----------------------------------------------------------------------


def test_skip_is_not_consent():
    recipient = disclosure.recipient_for("anthropic")
    config = {"setup_complete": True}
    gate = disclosure.onboarding_gate(config, recipient)
    assert gate["allowed"] is False
    assert gate["skippable"] is False
    assert "what is sent, and to whom" in gate["disclosure_text"]
    with pytest.raises(disclosure.ConsentRequired):
        disclosure.require_consent(config, recipient)


def test_consent_covers_same_host_new_model_not_new_host():
    recipient = disclosure.recipient_for("anthropic")
    config = {disclosure.CONFIG_KEY: disclosure.consent_record(recipient)}
    assert disclosure.consent_satisfied(config, recipient)
    other_model = disclosure.recipient_for("anthropic", model="claude-opus-4-5")
    assert disclosure.consent_satisfied(config, other_model)
    other_host = disclosure.recipient_for("openai")
    assert not disclosure.consent_satisfied(config, other_host)


def test_local_consent_does_not_cover_remote():
    local = disclosure.recipient_for("ollama")
    config = {disclosure.CONFIG_KEY: disclosure.consent_record(local)}
    assert disclosure.consent_satisfied(config, local)
    remote = disclosure.recipient_for("gemini")
    assert not disclosure.consent_satisfied(config, remote)


def test_old_disclosure_version_and_withdrawal_close_gate():
    recipient = disclosure.recipient_for("builtin")
    record = disclosure.consent_record(recipient)
    record["disclosure_version"] = disclosure.DISCLOSURE_VERSION - 1
    config = {disclosure.CONFIG_KEY: record}
    assert not disclosure.consent_satisfied(config, recipient)
    fresh = {disclosure.CONFIG_KEY: disclosure.consent_record(recipient)}
    withdrawn = disclosure.withdraw_consent(fresh)
    assert disclosure.CONFIG_KEY not in withdrawn
    assert not disclosure.consent_satisfied(withdrawn, recipient)


# ----------------------------------------------------------------------
# Updater: daily check, checksums, stage, install, rollback
# ----------------------------------------------------------------------


def test_daily_check_is_opt_in_and_daily():
    assert updater.UPDATE_DEFAULTS["daily_check"] is False
    assert not updater.due_for_update_check({}, now=10**9)
    state = {"daily_check": True, "last_checked_at": 0}
    assert updater.due_for_update_check(state, now=10**9)
    state = updater.mark_checked(state, {"latest": "9.9.9"}, now=10**9)
    assert state["last_seen_version"] == "9.9.9"
    assert not updater.due_for_update_check(state, now=10**9 + 3600)
    assert updater.due_for_update_check(
        state, now=10**9 + updater.CHECK_INTERVAL_SECONDS
    )


def test_checksums_round_trip(tmp_path):
    one = tmp_path / "a.zip"
    two = tmp_path / "b.deb"
    one.write_bytes(b"one")
    two.write_bytes(b"two")
    out = tmp_path / "SHA256SUMS"
    text = updater.write_checksums([str(two), str(one)], str(out))
    assert text.splitlines()[0].endswith("a.zip")
    results = updater.verify_checksums(str(tmp_path), text)
    assert results == {"a.zip": True, "b.deb": True}
    one.write_bytes(b"tampered")
    assert updater.verify_checksums(str(tmp_path), text)["a.zip"] is False


def _zip_bytes(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _stage(tmp_path, files, version="9.9.9", name="deskdora.zip"):
    payload = _zip_bytes(files)
    digest = hashlib.sha256(payload).hexdigest()
    asset = {"name": name, "url": "https://example.com/" + name}

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    manifest = updater.stage_update(
        asset,
        f"{digest}  {name}\n",
        str(tmp_path / "staging"),
        version,
        current_version="3.8.1",
        opener=lambda req, timeout: Response(payload),
    )
    return manifest


def test_stage_install_rollback_round_trip(tmp_path):
    install_dir = tmp_path / "app"
    install_dir.mkdir()
    (install_dir / "deskdora").write_text("old build")
    updater._write_version_file(str(install_dir), "3.8.1")
    manifest = _stage(tmp_path, {"deskdora": "new build", "lib/util.py": "x = 1\n"})
    assert manifest["version"] == "9.9.9"
    assert updater.verify_staged(manifest) is True
    # No explicit user action, no install.
    with pytest.raises(updater.UpdateError, match="explicit"):
        updater.install_staged(manifest, str(install_dir))
    result = updater.install_staged(manifest, str(install_dir), confirm=True)
    assert result["restart_required"] is True
    assert (install_dir / "deskdora").read_text() == "new build"
    assert (install_dir / "lib" / "util.py").exists()
    assert updater.installed_version(str(install_dir)) == "9.9.9"
    rolled = updater.rollback(str(install_dir), confirm=True)
    assert rolled["version"] == "3.8.1"
    assert (install_dir / "deskdora").read_text() == "old build"
    assert not (install_dir / "lib").exists()
    assert updater.installed_version(str(install_dir)) == "3.8.1"


def test_stage_refuses_downgrade_and_tampering(tmp_path):
    with pytest.raises(updater.UpdateError, match="not newer"):
        _stage(tmp_path, {"deskdora": "x"}, version="3.8.1")
    manifest = _stage(tmp_path, {"deskdora": "new"})
    with open(manifest["path"], "ab") as fh:
        fh.write(b"tamper")
    with pytest.raises(updater.UpdateError, match="checksum"):
        updater.verify_staged(manifest)


def test_install_refuses_path_traversal_and_restores(tmp_path):
    install_dir = tmp_path / "app"
    install_dir.mkdir()
    (install_dir / "deskdora").write_text("old build")
    manifest = _stage(tmp_path, {"../escape.txt": "pwned"})
    with pytest.raises(updater.UpdateError, match="unsafe path"):
        updater.install_staged(manifest, str(install_dir), confirm=True)
    assert (install_dir / "deskdora").read_text() == "old build"
    assert not (tmp_path / "escape.txt").exists()


def test_system_packages_install_through_the_os(tmp_path):
    payload = b"fake deb"
    digest = hashlib.sha256(payload).hexdigest()
    manifest = {
        "version": "9.9.9",
        "previous_version": "3.8.1",
        "asset": "deskdora.deb",
        "sha256": digest,
        "path": str(tmp_path / "deskdora.deb"),
    }
    (tmp_path / "deskdora.deb").write_bytes(payload)
    with pytest.raises(updater.UpdateError, match="operating system"):
        updater.install_staged(manifest, str(tmp_path / "app"), confirm=True)


def test_relaunch_argv_and_spawner():
    argv = updater.relaunch_argv("/opt/deskdora/deskdora", ["--serve"])
    assert argv == ["/opt/deskdora/deskdora", "--serve"]
    seen = []
    updater.relaunch(argv, spawner=seen.append)
    assert seen == [argv]


def test_launch_at_login_linux_and_macos(tmp_path):
    exe = "/opt/deskdora/deskdora"
    plan = updater.set_launch_at_login("linux", exe, True, home=str(tmp_path))
    desktop = tmp_path / ".config" / "autostart" / "deskdora.desktop"
    assert plan["applied"] is True
    assert f'Exec="{exe}"' in desktop.read_text()
    updater.set_launch_at_login("linux", exe, False, home=str(tmp_path))
    assert not desktop.exists()
    updater.set_launch_at_login("darwin", exe, True, home=str(tmp_path))
    plist = tmp_path / "Library" / "LaunchAgents" / "com.deskdora.agent.plist"
    assert "RunAtLoad" in plist.read_text()
    assert exe in plist.read_text()


def test_launch_at_login_windows_uses_injected_runner():
    calls = []
    plan = updater.set_launch_at_login(
        "windows",
        "C:\\Program Files\\DeskDora\\deskdora.exe",
        True,
        runner=calls.append,
    )
    assert plan["platform"] == "windows"
    assert calls[0][:2] == ["reg", "add"]
    updater.set_launch_at_login(
        "windows",
        "C:\\Program Files\\DeskDora\\deskdora.exe",
        False,
        runner=calls.append,
    )
    assert calls[1][:2] == ["reg", "delete"]
    with pytest.raises(updater.UpdateError, match="absolute"):
        updater.login_item_plan("linux", "relative/deskdora")


# ----------------------------------------------------------------------
# Repository hardening
# ----------------------------------------------------------------------

WORKFLOWS = ["ci.yml", "release.yml", "codeql.yml", "scorecard.yml"]


def test_repo_files_exist():
    for parts in [
        ("SECURITY.md",),
        ("CONTRIBUTING.md",),
        (".github", "dependabot.yml"),
        (".github", "pull_request_template.md"),
        (".github", "CODEOWNERS"),
        (".github", "ISSUE_TEMPLATE", "bug_report.yml"),
        (".github", "ISSUE_TEMPLATE", "feature_request.yml"),
        (".github", "scripts", "make-dmg.sh"),
        (".github", "scripts", "make_sbom.py"),
        (".github", "scripts", "repo_hygiene.py"),
        ("docs", "disclosure-and-consent.md"),
        ("docs", "install-and-updates.md"),
        ("docs", "accessibility.md"),
        ("docs", "release-process.md"),
    ] + [(".github", "workflows", name) for name in WORKFLOWS]:
        assert os.path.isfile(os.path.join(ROOT, *parts)), parts


def test_workflows_are_hardened():
    hygiene = _load_script("repo_hygiene.py")
    for name in WORKFLOWS:
        path = os.path.join(ROOT, ".github", "workflows", name)
        problems = hygiene.workflow_problems(path, _read(".github", "workflows", name))
        assert problems == [], (name, problems)


def test_ci_gates_present():
    ci = _read(".github", "workflows", "ci.yml")
    for needle in [
        "--cov-fail-under=60",
        "ruff check",
        "ruff format --check",
        "mypy",
        "repo_hygiene.py",
        "zizmor",
        "gitleaks",
        "dependency-review-action",
        "pip-audit",
        "windows-latest",
        "macos-latest",
    ]:
        assert needle in ci, needle


def test_release_is_draft_only_with_checksums_sbom_provenance():
    release = _read(".github", "workflows", "release.yml")
    assert "--draft" in release
    assert "SHA256SUMS" in release
    assert "make_sbom.py" in release
    assert "attest-build-provenance" in release
    assert "make-dmg.sh" in release
    assert "deskdora-macos-arm64.dmg" in release
    assert "deskdora-macos-intel-x64.dmg" in release
    # No publish step, no signing step pretending to exist.
    assert "--draft=false" not in release
    assert "codesign" not in release
    assert "notarytool" not in release


def test_dmg_script_is_honestly_unsigned():
    script = _read(".github", "scripts", "make-dmg.sh")
    assert "hdiutil create" in script
    assert "unsigned" in script.lower()
    assert "READ-ME-FIRST" in script
    assert "codesign" not in script
    assert "notarytool" not in script
    assert "xattr -dr com.apple.quarantine" in script


def test_dependabot_grouped_with_cooldown():
    dependabot = _read(".github", "dependabot.yml")
    assert "package-ecosystem: pip" in dependabot
    assert "package-ecosystem: github-actions" in dependabot
    assert dependabot.count("cooldown:") == 2
    assert "groups:" in dependabot


def test_security_and_contributing_state_the_rules():
    security = _read("SECURITY.md")
    assert "Report a vulnerability" in security
    assert "no off switch" in security
    assert "SHA256SUMS" in security
    contributing = _read("CONTRIBUTING.md")
    assert "Password values are never read" in contributing
    assert "pinned to a" in contributing


def test_owned_docs_have_no_em_dash_or_leaks():
    hygiene = _load_script("repo_hygiene.py")
    owned = [
        ("SECURITY.md",),
        ("CONTRIBUTING.md",),
        ("docs", "disclosure-and-consent.md"),
        ("docs", "install-and-updates.md"),
        ("docs", "accessibility.md"),
        ("docs", "release-process.md"),
        (".github", "dependabot.yml"),
        (".github", "pull_request_template.md"),
    ]
    for parts in owned:
        text = _read(*parts)
        assert "\u2014" not in text, parts
        path = os.path.join(ROOT, *parts)
        assert hygiene.leak_problems(path, text) == [], parts


def test_sbom_lists_declared_dependencies():
    make_sbom = _load_script("make_sbom.py")
    sbom = make_sbom.build_sbom(ROOT)
    assert sbom["spdxVersion"] == "SPDX-2.3"
    names = {p["name"].lower() for p in sbom["packages"]}
    assert "deskdora" in names
    assert "fastapi" in names
    assert "uvicorn" in names
    json.dumps(sbom)  # serialisable


# ----------------------------------------------------------------------
# Accessibility: palette contrast
# ----------------------------------------------------------------------


def _palette():
    html = _read("src", "deskdora", "static", "index.html")

    def tokens(selector):
        match = re.search(re.escape(selector) + r"\{([^}]*)\}", html)
        assert match, selector
        return dict(re.findall(r"(--[\w-]+)\s*:\s*(#[0-9a-fA-F]{6})", match.group(1)))

    dark = tokens(":root")
    light = {**dark, **tokens(':root[data-theme="light"]')}
    return {"dark": dark, "light": light}


def _ratio(foreground, background):
    def luminance(hex_colour):
        channels = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [
            c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
            for c in channels
        ]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    high, low = sorted([luminance(foreground), luminance(background)], reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_palette_contrast_both_themes():
    for theme, palette in _palette().items():
        for foreground in ("--text", "--text2"):
            for background in ("--void", "--panel", "--rail"):
                ratio = _ratio(palette[foreground], palette[background])
                assert ratio >= 4.5, (theme, foreground, background, round(ratio, 2))
        for foreground in ("--lime-ink", "--mustard-ink", "--ok", "--bad"):
            for background in ("--void", "--panel"):
                ratio = _ratio(palette[foreground], palette[background])
                assert ratio >= 4.5, (theme, foreground, background, round(ratio, 2))
        # Muted meta text still reads at 4.5:1 in the dark theme
        # (the light theme keeps its paper-muted value for large
        # or non-essential labels, floored at 3:1).
        floor = 4.5 if theme == "dark" else 3.0
        assert _ratio(palette["--text3"], palette["--panel"]) >= floor
        # Bright fills always carry near-black ink.
        for fill in ("--lime", "--mustard"):
            assert _ratio("#040404", palette[fill]) >= 7.0


def test_accessibility_doc_covers_system_settings():
    doc = _read("docs", "accessibility.md")
    for needle in [
        "prefers-reduced-motion",
        "prefers-contrast",
        "prefers-reduced-transparency",
        "forced-colors",
        "4.5:1",
        "Screen readers",
    ]:
        assert needle in doc, needle
