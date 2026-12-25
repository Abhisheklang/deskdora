"""Linux / X11 driver: AT-SPI perception + xdotool input.

This is DeskDora's reference driver - the one the gate, the benchmark,
and every shipped screenshot were produced with.  It delegates to the
long-standing ``perception`` and ``actions`` modules, which remain the
X11 backend implementation.
"""
from __future__ import annotations

import subprocess

from .. import actions, perception
from .base import ALL_METHODS, DesktopDriver, DriverError


class LinuxX11Driver(DesktopDriver):
    id = "linux-x11"
    display_name = "Linux (X11 / AT-SPI + xdotool)"
    implemented = ALL_METHODS
    verified_on_hardware = True
    hardware_note = ("Verified end-to-end on Ubuntu Xorg sessions "
                     "(GNOME and XFCE).")

    def observe(self):
        return perception.observe()

    def refind(self, element):
        return perception.refind(element)

    def press_element(self, element):
        if not perception.press_element(element):
            raise DriverError(
                "background press did not run on that element")
        return True

    def set_value(self, element, text):
        if not perception.set_element_value(element, text):
            raise DriverError(
                "background set-value did not run on that element")
        return True

    def focus_element(self, element):
        if not perception.focus_element(element):
            raise DriverError(
                "background focus did not run on that element")
        return True

    def click(self, x, y):
        actions.click(x, y)

    def double_click(self, x, y):
        actions.double_click(x, y)

    def type_text(self, text):
        actions.type_text(text)

    def key(self, combo):
        actions.key(combo)

    def scroll(self, x, y, direction="down"):
        actions.scroll(x, y, direction)

    def move(self, x, y):
        actions.move(x, y)

    def right_click(self, x, y):
        actions.right_click(x, y)

    def middle_click(self, x, y):
        actions.middle_click(x, y)

    def multi_click(self, x, y, count=2, button="left"):
        actions.click(x, y, button=button, count=count)

    def drag(self, x1, y1, x2, y2, button="left", duration=0.45):
        actions.drag(x1, y1, x2, y2, button=button,
                     duration=duration)

    def scroll_axes(self, x, y, dx=0, dy=0):
        actions.scroll_axes(x, y, dx=dx, dy=dy)

    def hold_key(self, combo):
        actions.hold_key(combo)

    def release_key(self, combo):
        actions.release_key(combo)

    def hold_button(self, button="left", x=None, y=None):
        actions.hold_button(button, x=x, y=y)

    def release_button(self, button="left", x=None, y=None):
        actions.release_button(button)

    def release_all(self):
        held = actions.held_input()
        actions.release_all()
        return held

    def pointer_position(self):
        return actions.pointer_position()

    def launch(self, command):
        actions.launch(command, wait=0)
        return command

    def screenshot(self, path):
        return actions.screenshot(path)

    def read_clipboard(self):
        proc = subprocess.Popen(
            ["xclip", "-o", "-selection", "clipboard"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        try:
            out = proc.stdout.read(20001)
            if len(out) > 20000:
                proc.kill()
                return out[:20000]
            proc.wait(timeout=15)
        except Exception as exc:
            proc.kill()
            raise DriverError(f"xclip failed: {exc}")
        if proc.returncode != 0:
            raise DriverError("xclip failed")
        return out

    def write_clipboard(self, text):
        subprocess.run(
            ["xclip", "-selection", "clipboard"],
            input=str(text), text=True, timeout=15, check=True)
        return True

    def active_window_title(self):
        return actions.active_window_title()

    def activate_window(self, title):
        return actions.activate_window(title)
