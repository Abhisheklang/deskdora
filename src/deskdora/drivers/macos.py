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
import logging

import os
import subprocess
import sys
import time

from ..perception import Element, Observation
from ..safety import app_denial_reason, is_denied_app, shell_denial_reason
from .base import ALL_METHODS, CapabilityError, DesktopDriver, DriverError

log=logging.getLogger(__name__)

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
    "button", "check box", "radio button", "text",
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
            bundle = ""
            try:
                bundle = str(app.bundleIdentifier() or "")
            except Exception:
                bundle = ""
            # Identity is the bundle id when there is one, never
            # only the localized name. Denied check covers both.
            identity = bundle or str(name)
            if is_denied_app(bundle) or is_denied_app(str(name)):
                identity = bundle or str(name)
            apps.append((identity,
                         ax.AXUIElementCreateApplication(pid)))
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
            raw_role = attr(node, "AXRole")
            if not raw_role:
                # Role unreadable: fail closed, skip the subtree.
                return
            if raw_role == "AXSecureTextField" or \
                    attr(node, "AXSubrole") == "AXSecureTextField":
                return
            role = role_for_ax(raw_role)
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
                        editable=role == "text",
                        focused=bool(attr(node, "AXFocused")),
                        sensitive=enabled is not False,
                        path=tuple(path)))
            for i, child in enumerate(attr(node, "AXChildren") or []):
                walk(child, app, window, path + [i], depth + 1)

        for i, (app_name, app_node) in enumerate(self._applications(ax)):
            if is_denied_app(app_name):
                # Password manager or secure prompt: not observed
                # at all, no elements, no window title, no text.
                continue
            walk(app_node, app_name, "", [i], 0)
        return Observation(elements=elements, windows=windows,
                           texts=texts, taken_at=time.time())

    def refind(self, element):
        obs = self.observe()
        for cand in obs.elements:
            if cand.app == element.app and \
                    cand.role == element.role and \
                    cand.name == element.name and \
                    cand.label == element.label:
                return cand
        return None

    # -- background element actions (AX, pointer stays put) -------------
    def _node_at_path(self, ax, element):
        if is_denied_app(getattr(element, "app", "")):
            return None
        path = list(getattr(element, "path", ()) or ())
        if not path:
            return None
        apps = self._applications(ax)
        if path[0] >= len(apps):
            return None
        identity, node = apps[path[0]]
        if is_denied_app(identity) or identity != element.app:
            return None
        for index in path[1:]:
            err, children = ax.AXUIElementCopyAttributeValue(
                node, "AXChildren", None)
            if err != 0 or not children or index >= len(children):
                return None
            node = children[index]
        err, raw_role = ax.AXUIElementCopyAttributeValue(
            node, "AXRole", None)
        if err != 0 or not raw_role or \
                raw_role == "AXSecureTextField":
            return None
        err, subrole = ax.AXUIElementCopyAttributeValue(
            node, "AXSubrole", None)
        if subrole == "AXSecureTextField":
            return None
        if role_for_ax(raw_role) != element.role:
            return None
        if not element.name and not element.label:
            return None
        err, title = ax.AXUIElementCopyAttributeValue(
            node, "AXTitle", None)
        if err != 0 or (title or "") != (element.name or ""):
            return None
        return node

    def press_element(self, element):
        ax = self._ax()
        node = self._node_at_path(ax, element)
        if node is None:
            raise DriverError(
                "background press: element no longer present")
        err = ax.AXUIElementPerformAction(node, "AXPress")
        if err != 0:
            raise DriverError(
                f"background press failed (AX error {err})")
        return True

    def set_value(self, element, text):
        ax = self._ax()
        node = self._node_at_path(ax, element)
        if node is None:
            raise DriverError(
                "background set-value: element no longer present")
        if element.role != "text":
            raise DriverError(
                "background set-value: element is not editable text")
        try:
            err, settable = ax.AXUIElementIsAttributeSettable(
                node, "AXValue", None)
            if err != 0 or not settable:
                raise DriverError(
                    "background set-value: value is not settable")
        except DriverError:
            raise
        except Exception:
            pass
        err = ax.AXUIElementSetAttributeValue(
            node, "AXValue", str(text))
        if err != 0:
            raise DriverError(
                f"background set-value failed (AX error {err})")
        return True

    def focus_element(self, element):
        ax = self._ax()
        node = self._node_at_path(ax, element)
        if node is None:
            raise DriverError(
                "background focus: element no longer present")
        err = ax.AXUIElementSetAttributeValue(
            node, "AXFocused", True)
        if err != 0:
            raise DriverError(
                f"background focus failed (AX error {err})")
        return True

    # -- input -----------------------------------------------------------
    def click(self, x, y):
        self._mouse(x, y, clicks=1)

    def double_click(self, x, y):
        self._mouse(x, y, clicks=2)

    def right_click(self, x, y):
        self._mouse(x, y, clicks=1, button="right")

    def middle_click(self, x, y):
        self._mouse(x, y, clicks=1, button="middle")

    def move(self, x, y):
        self._mouse_move(x, y)

    def _mouse(self, x, y, clicks, button="left"):
        quartz = self._quartz()
        kinds = {
            "left": (quartz.kCGEventLeftMouseDown,
                     quartz.kCGEventLeftMouseUp,
                     quartz.kCGMouseButtonLeft),
            "right": (quartz.kCGEventRightMouseDown,
                      quartz.kCGEventRightMouseUp,
                      quartz.kCGMouseButtonRight),
            "middle": (quartz.kCGEventOtherMouseDown,
                       quartz.kCGEventOtherMouseUp,
                       quartz.kCGMouseButtonCenter),
        }
        found = kinds.get(str(button).lower())
        if found is None:
            raise DriverError(f"unknown mouse button: {button!r}")
        down, up, btn = found
        point = quartz.CGPointMake(float(x), float(y))
        for count in range(1, clicks + 1):
            for kind in (down, up):
                event = quartz.CGEventCreateMouseEvent(
                    None, kind, point, btn)
                quartz.CGEventSetIntegerValueField(
                    event, quartz.kCGMouseEventClickState, count)
                quartz.CGEventPost(quartz.kCGHIDEventTap, event)
            time.sleep(0.05)

    def hold_button(self, button="left", x=None, y=None):
        quartz = self._quartz()
        if x is not None and y is not None:
            self._mouse_move(x, y)
            px, py = x, y
        else:
            px, py = self.pointer_position() or (0, 0)
        kinds = {"left": (quartz.kCGEventLeftMouseDown,
                          quartz.kCGMouseButtonLeft),
                 "right": (quartz.kCGEventRightMouseDown,
                           quartz.kCGMouseButtonRight),
                 "middle": (quartz.kCGEventOtherMouseDown,
                            quartz.kCGMouseButtonCenter)}
        found = kinds.get(str(button).lower())
        if found is None:
            raise DriverError(f"unknown mouse button: {button!r}")
        kind, btn = found
        event = quartz.CGEventCreateMouseEvent(
            None, kind, quartz.CGPointMake(float(px), float(py)), btn)
        quartz.CGEventPost(quartz.kCGHIDEventTap, event)
        self._held_buttons = getattr(self, "_held_buttons", set())
        self._held_buttons.add(str(button).lower())

    def release_button(self, button="left", x=None, y=None):
        quartz = self._quartz()
        px, py = self.pointer_position() or (0, 0)
        kinds = {"left": (quartz.kCGEventLeftMouseUp,
                          quartz.kCGMouseButtonLeft),
                 "right": (quartz.kCGEventRightMouseUp,
                           quartz.kCGMouseButtonRight),
                 "middle": (quartz.kCGEventOtherMouseUp,
                            quartz.kCGMouseButtonCenter)}
        found = kinds.get(str(button).lower())
        if found is None:
            raise DriverError(f"unknown mouse button: {button!r}")
        kind, btn = found
        event = quartz.CGEventCreateMouseEvent(
            None, kind, quartz.CGPointMake(float(px), float(py)), btn)
        quartz.CGEventPost(quartz.kCGHIDEventTap, event)
        getattr(self, "_held_buttons", set()).discard(
            str(button).lower())

    def hold_key(self, combo):
        quartz = self._quartz()
        flags, code = parse_combo(combo)
        event = quartz.CGEventCreateKeyboardEvent(None, code, True)
        if flags:
            quartz.CGEventSetFlags(event, flags)
        quartz.CGEventPost(quartz.kCGHIDEventTap, event)
        self._held_keys = getattr(self, "_held_keys", set())
        self._held_keys.add(str(combo).lower())

    def release_key(self, combo):
        quartz = self._quartz()
        flags, code = parse_combo(combo)
        event = quartz.CGEventCreateKeyboardEvent(None, code, False)
        if flags:
            quartz.CGEventSetFlags(event, flags)
        quartz.CGEventPost(quartz.kCGHIDEventTap, event)
        getattr(self, "_held_keys", set()).discard(
            str(combo).lower())

    def release_all(self):
        held = {"keys": sorted(getattr(self, "_held_keys", set())),
                "buttons": sorted(
                    getattr(self, "_held_buttons", set()))}
        for combo in list(held["keys"]):
            try:
                self.release_key(combo)
            except Exception as _exc:
                log.warning('suppressed error in macos: %s',_exc)
        for button in list(held["buttons"]):
            try:
                self.release_button(button)
            except Exception as _exc:
                log.warning('suppressed error in macos: %s',_exc)
        return held

    def pointer_position(self):
        if self._platform != "darwin":
            return None
        try:
            quartz = self._quartz()
            event = quartz.CGEventCreate(None)
            point = quartz.CGEventGetLocation(event)
            return int(point.x), int(point.y)
        except Exception:
            return None

    def scroll(self, x, y, direction="down"):
        dy = {"down": -5, "up": 5}.get(direction, 0)
        dx = {"right": -5, "left": 5}.get(direction, 0)
        self.scroll_axes(x, y, dx=dx * 8, dy=-dy * 8)

    def scroll_axes(self, x, y, dx=0, dy=0):
        quartz = self._quartz()
        self._mouse_move(x, y)
        # Quartz wheel deltas: positive scrolls up / left.
        event = quartz.CGEventCreateScrollWheelEvent(
            None, quartz.kCGScrollEventUnitLine, 2,
            int(round(-dy / 8.0)) or (1 if dy < 0 else -1 if dy else 0),
            int(round(-dx / 8.0)) or (1 if dx < 0 else -1 if dx else 0))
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
        from ..safety import _command_app_denial
        reason = _command_app_denial(name) or \
            shell_denial_reason(name)
        if reason:
            raise DriverError(reason)
        # A renamed .app copy: check its bundle id, not its name.
        if name.endswith(".app") or "/" in name:
            import plistlib
            plist = os.path.join(
                name, "Contents", "Info.plist")
            try:
                with open(plist, "rb") as fh:
                    bundle = plistlib.load(fh).get(
                        "CFBundleIdentifier", "")
                if is_denied_app(str(bundle)):
                    raise DriverError(
                        app_denial_reason(str(bundle)) or
                        "denied app")
            except DriverError:
                raise
            except Exception:
                pass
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
        if is_denied_app(self.active_window_title()):
            raise DriverError(
                "DeskDora never captures a password manager or "
                "secure prompt")
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        res = subprocess.run(["screencapture", "-x", str(path)],
                             capture_output=True, text=True, timeout=30)
        if res.returncode != 0 or not os.path.isfile(path):
            raise DriverError(
                f"macos driver: screencapture failed: "
                f"{res.stderr.strip()}")
        from ..actions import strip_image_metadata
        strip_image_metadata(path)
        return path

    def read_clipboard(self):
        self._require_macos()
        res = subprocess.run(["pbpaste"], capture_output=True,
                             text=True, timeout=15)
        if res.returncode != 0:
            raise DriverError(
                f"macos driver: pbpaste failed: {res.stderr.strip()}")
        return res.stdout[:20000]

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
        if self._platform != "darwin" or not title or \
                is_denied_app(title):
            return False
        try:
            ax = self._ax()
        except CapabilityError:
            return False
        try:
            apps = self._applications(ax)
        except CapabilityError:
            return False
        for identity, app in apps:
            if is_denied_app(identity):
                continue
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
