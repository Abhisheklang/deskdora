"""Windows driver: UI Automation for observation, Win32 input.

Observation walks the UI Automation tree through comtypes (the
``comtypes`` package plus the UIAutomationClient type library
that ships with Windows). Input goes through user32 directly:
SetCursorPos and mouse_event for the pointer, SendInput with
unicode events for typing, keybd_event for named keys. No shell
is involved in launching: the command is handed to CreateProcess
as one string, the way Windows parses it.

Off Windows, or without comtypes, every operation raises
CapabilityError with the reason. The constructor never raises, so
the registry and capability reports work on any machine.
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

# UIA control type ids mapped to the role names the planner already
# knows from the accessibility tree on Linux.
CONTROL_TYPE_ROLES = {
    50000: "button",        # Button
    50001: "calendar",
    50002: "check box",
    50003: "combo box",
    50004: "text",          # Edit
    50005: "link",
    50006: "image",
    50007: "list item",
    50008: "list",
    50009: "menu",
    50010: "menu bar",
    50011: "menu item",
    50012: "progress bar",
    50013: "radio button",
    50014: "scroll bar",
    50015: "slider",
    50016: "spin button",
    50017: "status bar",
    50018: "page tab",
    50019: "tab list",
    50020: "label",         # Text (static, not editable)
    50021: "tool bar",
    50022: "tool tip",
    50023: "tree",
    50024: "tree item",
    50025: "window",
    50026: "group",
    50027: "thumb",
    50028: "table",         # DataGrid
    50029: "table cell",    # DataItem
    50030: "document",
    50031: "split button",
    50032: "window",
    50033: "pane",
    50034: "header",
    50035: "header item",
    50036: "table",
    50037: "title bar",
    50038: "separator",
}

ACTIONABLE_ROLES = {
    "button", "check box", "combo box", "text", "link", "list item",
    "menu item", "radio button", "slider", "spin button", "page tab",
    "tree item", "table cell", "split button",
}

# Virtual-key codes for the key names plans use.
VK_CODES = {
    "return": 0x0D, "enter": 0x0D, "tab": 0x09, "escape": 0x1B,
    "esc": 0x1B, "space": 0x20, "backspace": 0x08, "delete": 0x2E,
    "insert": 0x2D, "home": 0x24, "end": 0x23, "page_up": 0x21,
    "page_down": 0x22, "prior": 0x21, "next": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10,
    "super": 0x5B, "win": 0x5B, "meta": 0x5B,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
}


def role_for_control_type(control_type):
    return CONTROL_TYPE_ROLES.get(control_type, "element")


def vk_for_key(name):
    """Virtual-key code for one key name, or None when unknown."""
    key = str(name).strip().lower()
    if key in VK_CODES:
        return VK_CODES[key]
    if len(key) == 1 and key.isalnum():
        return ord(key.upper())
    return None


def parse_combo(combo):
    """'ctrl+shift+s' to a list of virtual-key codes, modifiers
    first. Raises CapabilityError for a key with no mapping."""
    codes = []
    for part in str(combo).split("+"):
        code = vk_for_key(part)
        if code is None:
            raise CapabilityError(f"windows driver: unknown key {part!r}")
        codes.append(code)
    if not codes:
        raise CapabilityError("windows driver: empty key combo")
    return codes


class WindowsDriver(DesktopDriver):
    id = "windows"
    display_name = "Windows (UI Automation + Win32 input)"
    implemented = ALL_METHODS
    verified_on_hardware = False
    hardware_note = ("Runs on Windows through UI Automation and "
                     "Win32 input; needs the comtypes package for "
                     "observation.")

    def __init__(self, platform_name=None):
        self._platform = platform_name or sys.platform
        self._uia = None

    def _require_windows(self):
        if self._platform != "win32":
            raise CapabilityError(
                f"windows driver needs Windows; this machine is "
                f"{self._platform}")

    def _user32(self):
        self._require_windows()
        import ctypes
        return ctypes.windll.user32

    def _automation(self):
        self._require_windows()
        if self._uia is not None:
            return self._uia
        try:
            import comtypes.client
            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as uia
            automation = comtypes.client.CreateObject(
                uia.CUIAutomation, interface=uia.IUIAutomation)
        except Exception as exc:
            raise CapabilityError(
                "UI Automation is unavailable: install the comtypes "
                f"package on Windows ({exc})") from exc
        self._uia = (automation, uia)
        return self._uia

    def _process_executable(self, pid):
        """Executable basename for a pid, or "". App identity is
        the process, never the window title."""
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return ""
            try:
                size = ctypes.c_ulong(1024)
                buffer = ctypes.create_unicode_buffer(1024)
                if kernel32.QueryFullProcessImageNameW(
                        handle, 0, buffer, ctypes.byref(size)):
                    return os.path.basename(buffer.value)
                return ""
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return ""

    # -- observation ---------------------------------------------------
    def observe(self):
        automation, uia = self._automation()
        root = automation.GetRootElement()
        walker = automation.ControlViewWalker
        elements = []
        windows = []
        texts = {}

        def walk(node, app, window, path, depth):
            if node is None or depth > 14 or len(elements) >= 400:
                return
            try:
                # Secure field: skip before reading its name, and
                # never walk anything under it. Fail closed: if
                # the secure check itself fails, skip the subtree.
                if node.CurrentIsPassword:
                    return
            except Exception as _exc:
                log.warning('secure check failed, skipping subtree: %s', _exc)
                return
            try:
                role = role_for_control_type(node.CurrentControlType)
                name = node.CurrentName or ""
                rect = node.CurrentBoundingRectangle
                enabled = bool(node.CurrentIsEnabled)
                offscreen = bool(node.CurrentIsOffscreen)
            except Exception:
                return
            if role == "window" and name:
                window = name
                if name not in windows:
                    windows.append(name)
            x, y = int(rect.left), int(rect.top)
            w = int(rect.right - rect.left)
            h = int(rect.bottom - rect.top)
            if role in ACTIONABLE_ROLES and not offscreen \
                    and w > 0 and h > 0:
                try:
                    focused = bool(node.CurrentHasKeyboardFocus)
                except Exception:
                    focused = False
                elements.append(Element(
                    idx=len(elements), app=app or window,
                    window=window,
                    role=role,
                    name=name, x=x, y=y, w=w, h=h,
                    editable=(role == "text"),
                    focused=focused, sensitive=enabled,
                    path=tuple(path)))
            child = walker.GetFirstChildElement(node)
            index = 0
            while child is not None:
                walk(child, app, window, path + [index], depth + 1)
                child = walker.GetNextSiblingElement(child)
                index += 1

        child = walker.GetFirstChildElement(root)
        index = 0
        while child is not None:
            try:
                title = child.CurrentName or ""
                exe = self._process_executable(
                    child.CurrentProcessId)
                app = exe or title or f"app{index}"
            except Exception:
                title, app = "", f"app{index}"
            if not is_denied_app(app) and not is_denied_app(title):
                # Password managers are not observed at all.
                walk(child, app, "", [index], 0)
            child = walker.GetNextSiblingElement(child)
            index += 1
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

    # -- background element actions (UIA patterns, pointer put) --------
    def _node_at_path(self, element):
        if is_denied_app(getattr(element, "app", "")):
            return None, None
        automation, uia = self._automation()
        walker = automation.ControlViewWalker
        node = automation.GetRootElement()
        for index in list(getattr(element, "path", ()) or ()):
            child = walker.GetFirstChildElement(node)
            step = 0
            while child is not None and step < index:
                child = walker.GetNextSiblingElement(child)
                step += 1
            if child is None:
                return None, uia
            node = child
        # Ancestry: top-level app identity must match exactly.
        try:
            top = automation.GetRootElement()
            child = walker.GetFirstChildElement(top)
            step = 0
            target_index = list(element.path)[0] if element.path else -1
            while child is not None and step < target_index:
                child = walker.GetNextSiblingElement(child)
                step += 1
            if child is None:
                return None, uia
            exe = self._process_executable(child.CurrentProcessId)
            identity = exe or (child.CurrentName or "")
            if is_denied_app(identity) or \
                    is_denied_app(child.CurrentName or "") or \
                    identity != element.app:
                return None, uia
        except Exception:
            return None, uia
        try:
            if node.CurrentIsPassword:
                return None, uia
            if not element.name and not element.label:
                return None, uia
            if (node.CurrentName or "") != element.name:
                return None, uia
            if role_for_control_type(
                    node.CurrentControlType) != element.role:
                return None, uia
        except Exception as _exc:
            log.warning('element re-resolution failed: %s', _exc)
            return None, uia
        return node, uia

    def _pattern(self, node, uia, pattern_id, interface_name):
        interface = getattr(uia, interface_name, None)
        if interface is None:
            raise CapabilityError(
                "UI Automation pattern interface "
                f"{interface_name} is unavailable here")
        pattern = node.GetCurrentPatternAs(pattern_id, interface)
        if pattern is None:
            raise DriverError(
                "that element does not offer the background "
                "action pattern")
        return pattern

    def press_element(self, element):
        node, uia = self._node_at_path(element)
        if node is None:
            raise DriverError(
                "background press: element no longer present")
        # Invoke, then Toggle, then SelectionItem: whichever the
        # element actually offers. No pointer fallback.
        for pattern_id, iface, method in (
                (10000, "IUIAutomationInvokePattern", "Invoke"),
                (10015, "IUIAutomationTogglePattern", "Toggle"),
                (10010, "IUIAutomationSelectionItemPattern",
                 "Select")):
            try:
                pattern = self._pattern(node, uia, pattern_id, iface)
            except (CapabilityError, DriverError):
                continue
            getattr(pattern, method)()
            return True
        raise DriverError(
            "background press: element offers no invoke, toggle "
            "or selection pattern")

    def set_value(self, element, text):
        node, uia = self._node_at_path(element)
        if node is None:
            raise DriverError(
                "background set-value: element no longer present")
        pattern = self._pattern(
            node, uia, 10002, "IUIAutomationValuePattern")
        if pattern.CurrentIsReadOnly:
            raise DriverError(
                "background set-value: element is read-only")
        pattern.SetValue(str(text))
        return True

    def focus_element(self, element):
        node, _uia = self._node_at_path(element)
        if node is None:
            raise DriverError(
                "background focus: element no longer present")
        node.SetFocus()
        return True

    # -- input -----------------------------------------------------------
    _BUTTON_FLAGS = {"left": (0x0002, 0x0004),
                     "right": (0x0008, 0x0010),
                     "middle": (0x0020, 0x0040)}

    def _modifier_guard(self):
        """Refuse synthetic input while the user physically holds
        a modifier DeskDora did not press: the click would land
        modified (ctrl+click) and do something else entirely."""
        user32 = self._user32()
        own = getattr(self, "_held_keys", set())
        for name, vk in (("shift", 0x10), ("ctrl", 0x11),
                         ("alt", 0x12), ("win", 0x5B)):
            if name in own:
                continue
            if user32.GetAsyncKeyState(vk) & 0x8000:
                raise DriverError(
                    f"windows driver: {name} is held down, so "
                    "synthetic input would land modified; "
                    "release it and retry")

    def click(self, x, y):
        self._mouse(x, y, clicks=1)

    def double_click(self, x, y):
        self._mouse(x, y, clicks=2)

    def right_click(self, x, y):
        self._mouse(x, y, clicks=1, button="right")

    def middle_click(self, x, y):
        self._mouse(x, y, clicks=1, button="middle")

    def move(self, x, y):
        user32 = self._user32()
        if not user32.SetCursorPos(int(x), int(y)):
            raise DriverError(f"windows driver: cannot move to {x},{y}")

    def _mouse(self, x, y, clicks, button="left"):
        self._modifier_guard()
        user32 = self._user32()
        flags = self._BUTTON_FLAGS.get(str(button).lower())
        if flags is None:
            raise DriverError(f"unknown mouse button: {button!r}")
        down, up = flags
        if not user32.SetCursorPos(int(x), int(y)):
            raise DriverError(f"windows driver: cannot move to {x},{y}")
        for _ in range(clicks):
            user32.mouse_event(down, 0, 0, 0, 0)
            user32.mouse_event(up, 0, 0, 0, 0)
            time.sleep(0.05)

    def hold_button(self, button="left", x=None, y=None):
        self._modifier_guard()
        user32 = self._user32()
        if x is not None and y is not None:
            self.move(x, y)
        flags = self._BUTTON_FLAGS.get(str(button).lower())
        if flags is None:
            raise DriverError(f"unknown mouse button: {button!r}")
        down, _up = flags
        user32.mouse_event(down, 0, 0, 0, 0)
        self._held_buttons = getattr(self, "_held_buttons", set())
        self._held_buttons.add(str(button).lower())

    def release_button(self, button="left", x=None, y=None):
        user32 = self._user32()
        flags = self._BUTTON_FLAGS.get(str(button).lower())
        if flags is None:
            raise DriverError(f"unknown mouse button: {button!r}")
        _down, up = flags
        user32.mouse_event(up, 0, 0, 0, 0)
        getattr(self, "_held_buttons", set()).discard(
            str(button).lower())

    def hold_key(self, combo):
        user32 = self._user32()
        for code in parse_combo(combo):
            user32.keybd_event(code, 0, 0, 0)
        self._held_keys = getattr(self, "_held_keys", set())
        for part in str(combo).lower().split("+"):
            self._held_keys.add(part.strip())

    def release_key(self, combo):
        user32 = self._user32()
        for code in reversed(parse_combo(combo)):
            user32.keybd_event(code, 0, 0x0002, 0)
        for part in str(combo).lower().split("+"):
            getattr(self, "_held_keys", set()).discard(part.strip())

    def release_all(self):
        held = {"keys": sorted(getattr(self, "_held_keys", set())),
                "buttons": sorted(
                    getattr(self, "_held_buttons", set()))}
        for name in list(held["keys"]):
            try:
                self.release_key(name)
            except Exception as _exc:
                log.warning('suppressed error in windows: %s',_exc)
        for button in list(held["buttons"]):
            try:
                self.release_button(button)
            except Exception as _exc:
                log.warning('suppressed error in windows: %s',_exc)
        return held

    def pointer_position(self):
        if self._platform != "win32":
            return None
        try:
            import ctypes
            from ctypes import wintypes
            point = wintypes.POINT()
            if self._user32().GetCursorPos(ctypes.byref(point)):
                return int(point.x), int(point.y)
        except Exception as _exc:
            log.warning('suppressed error in windows: %s',_exc)
        return None

    def scroll(self, x, y, direction="down"):
        dy = {"down": 360, "up": -360}.get(direction, 0)
        dx = {"right": 360, "left": -360}.get(direction, 0)
        self.scroll_axes(x, y, dx=dx, dy=dy)

    def scroll_axes(self, x, y, dx=0, dy=0):
        self._modifier_guard()
        user32 = self._user32()
        user32.SetCursorPos(int(x), int(y))
        if dy:
            # MOUSEEVENTF_WHEEL, signed delta, positive is up.
            delta = -int(dy)
            user32.mouse_event(0x0800, 0, 0,
                               delta & 0xFFFFFFFF, 0)
        if dx:
            # MOUSEEVENTF_HWHEEL, positive is right.
            user32.mouse_event(0x1000, 0, 0,
                               int(dx) & 0xFFFFFFFF, 0)

    def type_text(self, text):
        self._modifier_guard()
        self._require_windows()
        import ctypes
        from ctypes import wintypes

        class KeybdInput(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                        ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

        # The union must be as large as MOUSEINPUT, the biggest
        # member: 32 bytes on 64-bit Windows, 28 on 32-bit.
        union_size = 32 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28

        class Input(ctypes.Structure):
            class _Union(ctypes.Union):
                _fields_ = [("ki", KeybdInput),
                            ("padding", ctypes.c_byte * union_size)]
            _anonymous_ = ("u",)
            _fields_ = [("type", wintypes.DWORD), ("u", _Union)]

        user32 = self._user32()
        # Prevalidate and build every event first, including
        # surrogate pairs for astral characters, then send once.
        units = str(text).encode("utf-16-le", "surrogatepass")
        codes = [int.from_bytes(units[i:i + 2], "little")
                 for i in range(0, len(units), 2)]
        events = []
        for code in codes:
            for flags in (0x0004, 0x0004 | 0x0002):
                event = Input(type=1)
                event.ki = KeybdInput(wVk=0, wScan=code,
                                      dwFlags=flags, time=0,
                                      dwExtraInfo=None)
                events.append(event)
        if events:
            array = (Input * len(events))(*events)
            sent = user32.SendInput(len(events), array,
                                    ctypes.sizeof(Input))
            if sent != len(events):
                raise DriverError(
                    "windows driver: SendInput was refused")

    def key(self, combo):
        self._modifier_guard()
        user32 = self._user32()
        codes = parse_combo(combo)
        for code in codes:
            user32.keybd_event(code, 0, 0, 0)
        for code in reversed(codes):
            user32.keybd_event(code, 0, 0x0002, 0)   # KEYEVENTF_KEYUP

    # -- system ----------------------------------------------------------
    def launch(self, command):
        self._require_windows()
        if not str(command).strip():
            raise ValueError("launch needs a non-empty command")
        from ..safety import _command_app_denial
        reason = _command_app_denial(str(command)) \
            or shell_denial_reason(str(command))
        if reason:
            raise DriverError(reason)
        import shlex
        argv = shlex.split(str(command), posix=False)
        argv = [a.strip('"') for a in argv]
        if not argv:
            raise ValueError("launch needs a non-empty command")
        if is_denied_app(os.path.basename(argv[0])):
            raise DriverError(app_denial_reason(argv[0]) or
                              "denied app")
        _keep = ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP",
                 "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                 "PROGRAMFILES", "PROGRAMDATA", "LANG", "TZ")
        env = {k: os.environ[k] for k in _keep if k in os.environ}
        subprocess.Popen(argv, shell=False, env=env,
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         creationflags=getattr(
                             subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        return command

    def screenshot(self, path):
        self._require_windows()
        if is_denied_app(self.active_window_title()):
            raise DriverError(
                "DeskDora never captures a password manager or "
                "secure prompt")
        try:
            from PIL import ImageGrab
        except ImportError as exc:
            raise CapabilityError(
                "windows screenshots need the Pillow package") from exc
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        ImageGrab.grab(all_screens=True).save(path)
        from ..actions import strip_image_metadata
        strip_image_metadata(path)
        return path

    def read_clipboard(self):
        self._require_windows()
        import ctypes
        user32 = self._user32()
        kernel32 = ctypes.windll.kernel32
        if not user32.OpenClipboard(None):
            raise DriverError("windows driver: clipboard is busy")
        try:
            handle = user32.GetClipboardData(13)   # CF_UNICODETEXT
            if not handle:
                return ""
            locked = kernel32.GlobalLock(handle)
            try:
                size = kernel32.GlobalSize(handle)
                text = ctypes.wstring_at(locked)
                return text[:20000]
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()

    def active_window_title(self):
        if self._platform != "win32":
            return ""
        import ctypes
        user32 = self._user32()
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value

    def activate_window(self, title):
        if self._platform != "win32" or not title or \
                is_denied_app(title):
            return False
        import ctypes
        user32 = self._user32()
        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p,
                            ctypes.c_void_p)
        def visit(hwnd, _param):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                if buffer.value == title:
                    found.append(hwnd)
                    return False
            return True

        user32.EnumWindows(visit, None)
        if not found:
            return False
        user32.ShowWindow(found[0], 9)   # SW_RESTORE
        return bool(user32.SetForegroundWindow(found[0]))
