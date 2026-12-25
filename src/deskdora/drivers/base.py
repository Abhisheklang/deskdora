"""Desktop driver abstraction.

DeskDora's agent loop never touches a platform API directly: it talks
to a *driver*.  A driver knows how to observe the desktop (an
accessibility-tree snapshot in the shared ``perception`` data model)
and how to perform input (click, type, key, scroll), launch apps,
capture screenshots, and read the clipboard on one platform.

Drivers shipped:

* ``linux-x11``     - AT-SPI + xdotool on X11. Verified end-to-end.
* ``linux-wayland`` - AT-SPI + xdg-desktop-portal (Screenshot and
  RemoteDesktop). Implemented; the level actually achieved in the
  test session is probed and reported, never assumed.
* ``windows``       - UI Automation + Win32 input.
* ``macos``         - Accessibility (AX) + Quartz input.

Linux is the home platform; the other drivers carry the same
interface and report their own hardware status.

Honesty rule: ``implemented`` lists the methods a driver *contains
code for*; ``verified_on_hardware`` says whether that code has ever
run against the real platform.  The two are never conflated - the UI
and the reports show both.
"""
from __future__ import annotations

import abc

# Every plan action, and the driver methods it needs.  The conformance
# tests check each driver against this table: a driver that claims a
# method in ``implemented`` must actually provide it, and the planner's
# step vocabulary must never outgrow the table.
ACTION_REQUIREMENTS = {
    "launch": ("launch",),
    "click": ("observe", "click"),
    "double_click": ("observe", "double_click"),
    "click_at": ("click",),
    "type": ("type_text",),
    "key": ("key",),
    "scroll": ("scroll",),
    "wait": (),
    "extract": ("observe",),
    "read_clipboard": ("read_clipboard",),
    "build_sheet": ("observe", "key", "type_text"),
    "done": (),
    "fail": (),
    # These run through their own layers (MCP client, controlled
    # browser), not through the desktop driver.
    "mcp_tool": (),
    "browser_goto": (),
}

ALL_METHODS = frozenset({
    "observe", "refind", "click", "double_click", "type_text", "key",
    "scroll", "launch", "screenshot", "read_clipboard",
    "active_window_title", "activate_window",
    # Action parity: every driver offers the same verbs, or says
    # plainly through CapabilityError that it cannot.
    "move", "right_click", "middle_click", "multi_click", "drag",
    "scroll_axes", "hold_key", "release_key", "hold_button",
    "release_button", "release_all", "pointer_position",
})


class DriverError(RuntimeError):
    """A driver operation failed."""


class CapabilityError(DriverError):
    """The driver/platform cannot perform this operation (as opposed
    to it failing transiently).  The agent turns this into an honest
    step failure, never a silent workaround."""


class DesktopDriver(abc.ABC):
    """The interface every platform driver implements."""

    id = "abstract"
    display_name = "Abstract driver"
    #: Methods this driver contains real code for.
    implemented: frozenset = frozenset()
    #: Has this driver's code ever run on the real platform?
    verified_on_hardware = False
    #: Short human-readable status, shown in the UI and reports.
    hardware_note = ""

    # -- observation ---------------------------------------------------
    def observe(self):
        raise CapabilityError(f"{self.id}: observe not implemented")

    def refind(self, element):
        raise CapabilityError(f"{self.id}: refind not implemented")

    # -- input -----------------------------------------------------------
    def click(self, x, y):
        raise CapabilityError(f"{self.id}: click not implemented")

    def double_click(self, x, y):
        raise CapabilityError(f"{self.id}: double_click not implemented")

    def type_text(self, text):
        raise CapabilityError(f"{self.id}: type_text not implemented")

    def key(self, combo):
        raise CapabilityError(f"{self.id}: key not implemented")

    def scroll(self, x, y, direction="down"):
        raise CapabilityError(f"{self.id}: scroll not implemented")

    # -- action parity -------------------------------------------------
    # Defaults compose the primitive verbs where that is honest
    # (multi-click is repeated clicks; a drag is hold, move,
    # release). Verbs with no honest composition raise
    # CapabilityError until a platform driver implements them.
    def move(self, x, y):
        raise CapabilityError(f"{self.id}: move not implemented")

    def right_click(self, x, y):
        raise CapabilityError(
            f"{self.id}: right_click not implemented")

    def middle_click(self, x, y):
        raise CapabilityError(
            f"{self.id}: middle_click not implemented")

    def multi_click(self, x, y, count=2, button="left"):
        count = max(1, min(int(count), 5))
        verb = {"left": self.click, "right": self.right_click,
                "middle": self.middle_click}.get(
                    str(button).lower())
        if verb is None:
            raise CapabilityError(f"unknown mouse button: {button!r}")
        for _ in range(count):
            verb(x, y)

    def drag(self, x1, y1, x2, y2, button="left", duration=0.45):
        import time as _time
        steps = 18
        pause = max(0.0, min(float(duration), 5.0)) / steps
        self.move(x1, y1)
        self.hold_button(button=button, x=x1, y=y1)
        try:
            for i in range(1, steps + 1):
                self.move(int(round(x1 + (x2 - x1) * i / steps)),
                          int(round(y1 + (y2 - y1) * i / steps)))
                if pause:
                    _time.sleep(pause)
        finally:
            self.release_button(button)

    def scroll_axes(self, x, y, dx=0, dy=0):
        if dy:
            self.scroll(x, y, "down" if dy > 0 else "up")
        if dx:
            self.scroll(x, y, "right" if dx > 0 else "left")

    def hold_key(self, combo):
        raise CapabilityError(f"{self.id}: hold_key not implemented")

    def release_key(self, combo):
        raise CapabilityError(
            f"{self.id}: release_key not implemented")

    def hold_button(self, button="left", x=None, y=None):
        raise CapabilityError(
            f"{self.id}: hold_button not implemented")

    def release_button(self, button="left", x=None, y=None):
        raise CapabilityError(
            f"{self.id}: release_button not implemented")

    def release_all(self):
        """Best effort: release anything this driver is holding.
        Never raises; it runs on stop paths. The base form
        releases common modifiers and buttons through the
        driver's own verbs, so a driver that holds input but
        forgets release_all still cannot leave it stuck."""
        for combo in ("shift", "ctrl", "alt", "super"):
            try:
                self.release_key(combo)
            except Exception:
                pass
        for button in ("left", "middle", "right"):
            try:
                self.release_button(button)
            except Exception:
                pass
        return {"keys": [], "buttons": []}

    def pointer_position(self):
        """(x, y) of the pointer, or None when the platform cannot
        say. Takeover detection treats None as unknown, never as
        the user grabbing the mouse."""
        return None

    # -- background element actions ------------------------------------
    # Act inside one app through its accessibility actions, without
    # moving the pointer or stealing focus. A driver that cannot do
    # this raises CapabilityError; background mode then refuses
    # rather than falling back to foreground input.
    def press_element(self, element):
        raise CapabilityError(
            f"{self.id}: background press not implemented")

    def set_value(self, element, text):
        raise CapabilityError(
            f"{self.id}: background set-value not implemented")

    def focus_element(self, element):
        raise CapabilityError(
            f"{self.id}: background focus not implemented")

    # -- system ----------------------------------------------------------
    def launch(self, command):
        raise CapabilityError(f"{self.id}: launch not implemented")

    def screenshot(self, path):
        raise CapabilityError(f"{self.id}: screenshot not implemented")

    def read_clipboard(self):
        raise CapabilityError(f"{self.id}: read_clipboard not implemented")

    def active_window_title(self):
        """Title of the currently focused window, or "" when the
        platform offers no way to know (e.g. Wayland)."""
        return ""

    def activate_window(self, title):
        """Best-effort raise of a window by title.  Returns success."""
        return False

    # -- introspection ---------------------------------------------------
    def supports_action(self, action):
        needed = ACTION_REQUIREMENTS.get(action, ())
        return all(m in self.implemented for m in needed)

    def capabilities(self):
        """Static capability report (code-level).  Drivers with a
        runtime consent layer (Wayland portals) override this to add
        live probe results under ``runtime``."""
        return {
            "driver": self.id,
            "display_name": self.display_name,
            "implemented": sorted(self.implemented),
            "verified_on_hardware": self.verified_on_hardware,
            "hardware_note": self.hardware_note,
            "actions_supported": {
                a: self.supports_action(a) for a in ACTION_REQUIREMENTS
            },
        }
