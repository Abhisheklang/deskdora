"""Permission banner: detection per OS and the run gate."""
import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "src"))

from deskdora import permissions  # noqa: E402


def test_linux_missing_session_and_atspi():
    out = permissions.check_permission(
        "linux", env={},
        probes={"atspi": lambda: False,
                "xdotool": lambda: False})
    assert not out["ok"]
    assert out["headline"] == \
        "Please provide permission to continue"
    assert any("python3-pyatspi" in s for s in out["steps"])
    assert any("xdotool" in s for s in out["steps"])
    assert out["can_vision_fallback"]


def test_linux_ok():
    out = permissions.check_permission(
        "linux", env={"DISPLAY": ":0"},
        probes={"atspi": lambda: True,
                "xdotool": lambda: True})
    assert out["ok"] and out["steps"] == []


def test_macos_steps():
    out = permissions.check_permission(
        "darwin", env={},
        probes={"ax_trusted": lambda: False,
                "screen_recording": lambda: False})
    assert not out["ok"]
    joined = " ".join(out["steps"])
    assert "Privacy and Security" in joined
    assert "Accessibility" in joined
    assert "Screen Recording" in joined


def test_windows_locked_desktop():
    out = permissions.check_permission(
        "win32", env={},
        probes={"uia": lambda: True,
                "foreground": lambda: False})
    assert not out["ok"]
    assert any("Unlock Windows" in s for s in out["steps"])


def test_skip_env_is_operator_only():
    out = permissions.check_permission(
        "linux", env={"DESKDORA_SKIP_PERMISSION_CHECK": "1"})
    assert out["ok"]


def test_banner_in_ui_and_gate_in_server():
    root = os.path.join(os.path.dirname(__file__), "..")
    ui = open(os.path.join(
        root, "src/deskdora/static/index.html"),
        encoding="utf-8").read()
    assert "Please provide permission to continue" in ui
    assert "visionFallbackChk" in ui
    assert "allow_vision_fallback" in ui
    server = open(os.path.join(
        root, "src/deskdora/server.py"), encoding="utf-8").read()
    assert "permission_required" in server
    assert '"permission": permission_state()' in server
