"""OS permission check: can DeskDora read and drive the desktop?

Each platform gates desktop control differently:

* Linux: an AT-SPI accessibility bus inside a graphical session
  (DISPLAY or WAYLAND_DISPLAY), plus xdotool for input on X11.
  Wayland input goes through the desktop portal, which asks the
  user itself, so there the bus is the check that matters here.
* Windows: UI Automation and Win32 input need no standing grant,
  but a locked or secure desktop and apps running as administrator
  refuse input from a normal process.
* macOS: Accessibility (AX) trust for reading and input, and
  Screen Recording for screenshots. Both are explicit grants in
  System Settings, and both default to off for a new app.

The check is measured at call time and never grants anything. It
returns plain steps the user can follow, and the UI shows them in
a banner before a task starts. Probes are injectable so the logic
is testable off-platform.
"""
from __future__ import annotations

import os
import shutil
import sys


def _result(platform_name, driver, missing, steps):
    return {
        "ok": not missing,
        "platform": platform_name,
        "driver": driver,
        "missing": missing,
        "steps": steps if missing else [],
        "headline": ("Please provide permission to continue"
                     if missing else ""),
        "can_vision_fallback": True,
    }


def _linux(env, probes):
    missing, steps = [], []
    wayland = bool(env.get("WAYLAND_DISPLAY")) or \
        env.get("XDG_SESSION_TYPE") == "wayland"
    driver = "linux-wayland" if wayland else "linux-x11"
    if not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY"):
        missing.append("no graphical desktop session")
        steps.append(
            "Start DeskDora from inside your desktop session, "
            "not from a plain terminal or SSH login.")
    if not probes["atspi"]():
        missing.append("accessibility (AT-SPI) is not available")
        steps.append(
            "Install the accessibility package: "
            "sudo apt install python3-pyatspi")
        steps.append(
            "Turn accessibility on: Settings, then Accessibility, "
            "then enable the accessibility features. On GNOME the "
            "same switch is under Settings, Accessibility, "
            "Seeing, Screen Reader.")
    if not wayland and not probes["xdotool"]():
        missing.append("input tool (xdotool) is not installed")
        steps.append(
            "Install the input tool: sudo apt install xdotool")
    if wayland:
        steps.append(
            "On Wayland, approve the screen share and remote "
            "control prompt your desktop shows when a task starts.")
    return _result("linux", driver, missing, steps)


def _windows(probes):
    missing, steps = [], []
    if not probes["uia"]():
        missing.append("UI Automation is not available")
        steps.append(
            "Reinstall DeskDora so its Windows automation "
            "components are present, then restart it.")
    if not probes["foreground"]():
        missing.append("no unlocked desktop is reachable")
        steps.append(
            "Unlock Windows and run DeskDora in the signed-in "
            "desktop session, not from a service or a locked "
            "screen.")
    steps.append(
        "If an app runs as administrator, DeskDora cannot click "
        "inside it unless DeskDora also runs as administrator. "
        "Right-click DeskDora and choose Run as administrator "
        "only for those apps.")
    return _result("windows", "windows", missing, steps)


def _macos(probes):
    missing, steps = [], []
    if not probes["ax_trusted"]():
        missing.append("Accessibility permission is not granted")
        steps.append(
            "Open System Settings, then Privacy and Security, "
            "then Accessibility, and switch DeskDora on. Add it "
            "with the plus button if it is not listed.")
    if not probes["screen_recording"]():
        missing.append("Screen Recording permission is not granted")
        steps.append(
            "Open System Settings, then Privacy and Security, "
            "then Screen Recording, and switch DeskDora on.")
    if missing:
        steps.append(
            "Quit and reopen DeskDora after granting, so macOS "
            "applies the new permission.")
    return _result("macos", "macos", missing, steps)


def _default_probes():
    def atspi():
        try:
            import pyatspi  # noqa: F401
            return True
        except Exception:
            return False

    def uia():
        try:
            import comtypes  # noqa: F401
            return True
        except Exception:
            return False

    def foreground():
        try:
            import ctypes
            return bool(ctypes.windll.user32.GetForegroundWindow())
        except Exception:
            return False

    def ax_trusted():
        try:
            from ApplicationServices import AXIsProcessTrusted
            return bool(AXIsProcessTrusted())
        except Exception:
            return False

    def screen_recording():
        try:
            from Quartz import CGPreflightScreenCaptureAccess
            return bool(CGPreflightScreenCaptureAccess())
        except Exception:
            # Older macOS has no preflight call; AX trust is the
            # gate that decides, so do not invent a failure.
            return True

    return {
        "atspi": atspi,
        "xdotool": lambda: shutil.which("xdotool") is not None,
        "uia": uia,
        "foreground": foreground,
        "ax_trusted": ax_trusted,
        "screen_recording": screen_recording,
    }


def check_permission(platform_name=None, env=None, probes=None):
    """Measure the OS permission state right now.

    DESKDORA_SKIP_PERMISSION_CHECK=1 is an operator escape hatch
    for headless test rigs. It is read from the process
    environment only, never from a request, so a remote caller
    cannot use it to bypass the banner.
    """
    env = env if env is not None else os.environ
    if env.get("DESKDORA_SKIP_PERMISSION_CHECK") == "1":
        return _result(platform_name or sys.platform, "skipped",
                       [], [])
    platform_name = platform_name or sys.platform
    probes = {**_default_probes(), **(probes or {})}
    if platform_name == "win32":
        return _windows(probes)
    if platform_name == "darwin":
        return _macos(probes)
    return _linux(env, probes)
