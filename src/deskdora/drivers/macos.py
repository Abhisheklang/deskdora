"""macOS driver: Accessibility (AX) observation, Quartz input.

Observation walks the AX tree through pyobjc
(ApplicationServices). macOS gates that behind the Accessibility
permission in System Settings, and this driver says so plainly
when the permission is missing instead of returning an empty
desktop. Input is posted as Quartz events. Launch, screenshot
and clipboard use the system tools that ship with macOS (open,
screencapture, pbpaste) as argv lists, never through a shell.

Off macOS, or without pyobjc, operations raise CapabilityError
with the reason. The constructor never raises.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

from ..perception import Element, Observation
from .base import ALL_METHODS, CapabilityError, DesktopDriver, DriverError

# AX roles mapped to the role names the planner already knows.
AX_ROLES = {
    "AXButton": "button",
    "AXCheckBox": "check box",
    "AXRadioButton": "radio button",
    "AXTextField": "text",
    "AXTextArea": "text",
    "AXSecureTextField": "password text",
    "AXComboBox": "combo box",
    "AXPopUpButton": "combo box",
    "AXLink": "link",
    "AXMenu": "menu",
    "AXMenuItem": "menu item",
    "AXMenuButton": "menu",
    "AXTab": "page tab",
    "AXSlider": "slider",
    "AXIncrementor": "spin button",
    "AXRow": "list item",
    "AXCell": "table cell",
    "AXStaticText": "label",
    "AXWindow": "window",
    "AXSheet": "dialog",
    "AXDialog": "dialog",
    "AXList": "list",
    "AXTable": "table",
    "AXOutline": "tree",
    "AXScrollArea": "scroll area",
    "AXGroup": "group",
    "AXImage": "image",
    "AXToolbar": "tool bar",
}

ACTIONABLE_ROLES = {
    "button", "check box", "radio button", "text", "password text",
    "combo box", "link", "menu", "menu item", "page tab", "slider",
    "spin button", "list item", "table cell", "label",
}

# Carbon virtual key codes for the key names plans use.
KEY_CODES = {
    "return": 36, "enter": 36, "tab": 48, "space": 49,
    "backspace": 51, "delete": 117, "escape": 53, "esc": 53,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "home": 115, "end": 119, "page_up": 116, "page_down": 121,
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6,
    "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14,
    "r": 15, "y": 16, "t": 17, "o": 31, "u": 32, "i": 34,
    "p": 35, "l": 37, "j": 38, "k": 40, "n": 45, "m": 46,
    **{f"f{i}": code for i, code in enumerate(
        [122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111],
        start=1)},
}

# Quartz event flag masks for modifiers.
MODIFIER_FLAGS = {
    "shift": 0x00020000,
    "ctrl": 0x00040000, "control": 0x00040000,
    "alt": 0x00080000, "option": 0x00080000,
    "cmd": 0x00100000, "command": 0x00100000,
    "super": 0x00100000, "meta": 0x00100000,
}


def role_for_ax(ax_role):
    return AX_ROLES.get(ax_role, "element")


def parse_combo(combo):
    """'cmd+shift+s' to (modifier flags, key code)."""
    parts = [p.strip().lower() for p in str(combo).split("+") if p.strip()]
    if not parts:
        raise CapabilityError("macos driver: empty key combo")
    flags = 0
    for part in parts[:-1]:
        if part not in MODIFIER_FLAGS:
            raise CapabilityError(f"macos driver: unknown modifier {part!r}")
        flags |= MODIFIER_FLAGS[part]
    key = parts[-1]
    if key not in KEY_CODES:
        raise CapabilityError(f"macos driver: unknown key {key!r}")
    return flags, KEY_CODES[key]


class MacOSDriver(DesktopDriver):
    id = "macos"
    display_name = "macOS (Accessibility + Quartz input)"
    implemented = ALL_METHODS
    verified_on_hardware = False
    hardware_note = ("Runs on macOS through the Accessibility API "
                     "and Quartz events; needs the pyobjc package "
                     "and Accessibility permission.")

    def __init__(self, platform_name=None):
        self._platform = platform_name or sys.platform

    def _require_macos(self):
        if self._platform != "darwin":
            raise CapabilityError(
                f"macos driver needs macOS; this machine is "
                f"{self._platform}")

    def _ax(self):
        self._require_macos()
        try:
            import ApplicationServices as ax
        except ImportError as exc:
            raise CapabilityError(
                "Accessibility bindings are unavailable: install "
                "pyobjc-framework-ApplicationServices on macOS") from exc
        if not ax.AXIsProcessTrusted():
            raise CapabilityError(
                "DeskDora has no Accessibility permission. Grant it "
                "in System Settings, Privacy and Security, "
                "Accessibility, then try again.")
        return ax

    def _quartz(self):
        self._require_macos()
        try:
            import Quartz
        except ImportError as exc:
            raise CapabilityError(
                "Quartz bindings are unavailable: install "
                "pyobjc-framework-Quartz on macOS") from exc
        return Quartz

    def _applications(self, ax):
        """(name, AX element) for each regular running app, through
        NSWorkspace. The system-wide AX element does not reliably
        list applications, so apps are enumerated by pid."""
        try:
            from AppKit import NSWorkspace
        except ImportError as exc:
            raise CapabilityError(
                "AppKit bindings are unavailable: install "
                "pyobjc-framework-Cocoa on macOS") from exc
        apps = []
        workspace = NSWorkspace.sharedWorkspace()
        for app in workspace.runningApplications():
            if app.activationPolicy() != 0:   # regular apps only
                continue
            pid = app.processIdentifier()
            name = app.localizedName() or f"pid{pid}"
            apps.append((str(name), ax.AXUIElementCreateApplication(pid)))
        return apps

    # -- observation ---------------------------------------------------
    def observe(self):
        ax = self._ax()
        elements = []
        windows = []
        texts = {}

        def attr(node, name):
            err, value = ax.AXUIElementCopyAttributeValue(node, name, None)
            return value if err == 0 else None

        def walk(node, app, window, path, depth):
            if node is None or depth > 14 or len(elements) >= 400:
                return
            role = role_for_ax(attr(node, "AXRole") or "")
            name = attr(node, "AXTitle") or attr(node, "AXDescription") or ""
            if role in ("window", "dialog") and name:
                window = name
                if name not in windows:
                    windows.append(name)
            position = attr(node, "AXPosition")
            size = attr(node, "AXSize")
            if role in ACTIONABLE_ROLES and position is not None \
                    and size is not None:
                x, y = int(position.x), int(position.y)
                w, h = int(size.width), int(size.height)
                if w > 0 and h > 0:
                    enabled = attr(node, "AXEnabled")
                    elements.append(Element(
                        idx=len(elements), app=app, window=window,
                        role=role, name=str(name), x=x, y=y, w=w, h=h,
                        editable=role in ("text", "password text"),
                        sensitive=enabled is not False,
                        path=tuple(path)))
            for i, child in enumerate(attr(node, "AXChildren") or []):
                walk(child, app, window, path + [i], depth + 1)

        for i, (app_name, app_node) in enumerate(self._applications(ax)):
            walk(app_node, app_name, "", [i], 0)
        return Observation(elements=elements, windows=windows,
                           texts=texts, taken_at=time.time())

    def refind(self, element):
        obs = self.observe()
        for cand in obs.find(role=element.role,
                             exact_name=element.name,
                             app_contains=element.app):
            return cand
        matches = obs.find(role=element.role, exact_name=element.name)
        return matches[0] if matches else None

    # -- input -----------------------------------------------------------
    def click(self, x, y):
        self._mouse(x, y, clicks=1)

    def double_click(self, x, y):
        self._mouse(x, y, clicks=2)

    def _mouse(self, x, y, clicks):
        quartz = self._quartz()
        point = quartz.CGPointMake(float(x), float(y))
        for count in range(1, clicks + 1):
            for kind in (quartz.kCGEventLeftMouseDown,
                         quartz.kCGEventLeftMouseUp):
                event = quartz.CGEventCreateMouseEvent(
                    None, kind, point, quartz.kCGMouseButtonLeft)
                quartz.CGEventSetIntegerValueField(
                    event, quartz.kCGMouseEventClickState, count)
                quartz.CGEventPost(quartz.kCGHIDEventTap, event)
            time.sleep(0.05)

    def scroll(self, x, y, direction="down"):
        quartz = self._quartz()
        self._mouse_move(x, y)
        delta = -5 if direction == "down" else 5
        event = quartz.CGEventCreateScrollWheelEvent(
            None, quartz.kCGScrollEventUnitLine, 1, delta)
        quartz.CGEventPost(quartz.kCGHIDEventTap, event)

    def _mouse_move(self, x, y):
        quartz = self._quartz()
        event = quartz.CGEventCreateMouseEvent(
            None, quartz.kCGEventMouseMoved,
            quartz.CGPointMake(float(x), float(y)),
            quartz.kCGMouseButtonLeft)
        quartz.CGEventPost(quartz.kCGHIDEventTap, event)

    def type_text(self, text):
        quartz = self._quartz()
        for char in str(text):
            for down in (True, False):
                event = quartz.CGEventCreateKeyboardEvent(None, 0, down)
                quartz.CGEventKeyboardSetUnicodeString(event, 1, char)
                quartz.CGEventPost(quartz.kCGHIDEventTap, event)

    def key(self, combo):
        quartz = self._quartz()
        flags, code = parse_combo(combo)
        for down in (True, False):
            event = quartz.CGEventCreateKeyboardEvent(None, code, down)
            if flags:
                quartz.CGEventSetFlags(event, flags)
            quartz.CGEventPost(quartz.kCGHIDEventTap, event)

    # -- system ----------------------------------------------------------
    def launch(self, command):
        self._require_macos()
        name = str(command).strip()
        if not name or name.startswith("-"):
            raise ValueError("launch needs an application name")
        # `open -a` takes the app name as one argument; nothing is
        # parsed by a shell.
        res = subprocess.run(["open", "-a", name],
                             capture_output=True, text=True, timeout=20)
        if res.returncode != 0:
            raise DriverError(
                f"macos driver: open failed: {res.stderr.strip()}")
        return command

    def screenshot(self, path):
        self._require_macos()
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        res = subprocess.run(["screencapture", "-x", str(path)],
                             capture_output=True, text=True, timeout=30)
        if res.returncode != 0 or not os.path.isfile(path):
            raise DriverError(
                f"macos driver: screencapture failed: "
                f"{res.stderr.strip()}")
        return path

    def read_clipboard(self):
        self._require_macos()
        res = subprocess.run(["pbpaste"], capture_output=True,
                             text=True, timeout=15)
        if res.returncode != 0:
            raise DriverError(
                f"macos driver: pbpaste failed: {res.stderr.strip()}")
        return res.stdout

    def active_window_title(self):
        if self._platform != "darwin":
            return ""
        try:
            ax = self._ax()
        except CapabilityError:
            return ""
        system = ax.AXUIElementCreateSystemWide()
        err, app = ax.AXUIElementCopyAttributeValue(
            system, "AXFocusedApplication", None)
        if err != 0 or app is None:
            return ""
        err, window = ax.AXUIElementCopyAttributeValue(
            app, "AXFocusedWindow", None)
        if err != 0 or window is None:
            return ""
        err, title = ax.AXUIElementCopyAttributeValue(
            window, "AXTitle", None)
        return str(title) if err == 0 and title else ""

    def activate_window(self, title):
        if self._platform != "darwin" or not title:
            return False
        try:
            ax = self._ax()
        except CapabilityError:
            return False
        try:
            apps = self._applications(ax)
        except CapabilityError:
            return False
        for _name, app in apps:
            err, windows = ax.AXUIElementCopyAttributeValue(
                app, "AXWindows", None)
            for window in windows or []:
                err, name = ax.AXUIElementCopyAttributeValue(
                    window, "AXTitle", None)
                if err == 0 and name == title:
                    ax.AXUIElementPerformAction(window, "AXRaise")
                    ax.AXUIElementSetAttributeValue(
                        app, "AXFrontmost", True)
                    return True
        return False
