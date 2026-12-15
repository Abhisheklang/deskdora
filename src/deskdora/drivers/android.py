"""Android driver: adb plus the uiautomator hierarchy dump.

The host can be any machine with adb; the controlled device is a
phone or emulator with USB debugging on. Observation parses the
uiautomator XML hierarchy into the shared perception model, input
goes through ``adb shell input``. Every adb call is an argv list.

Honest gaps: Android gives adb no clipboard read, and there is no
window to raise by title, so those two methods are not claimed in
``implemented``. Without adb or a connected device every
operation raises CapabilityError with the reason.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET

from ..perception import Element, Observation
from .base import ALL_METHODS, CapabilityError, DesktopDriver, DriverError

CLASS_ROLES = {
    "android.widget.Button": "button",
    "android.widget.ImageButton": "button",
    "android.widget.CheckBox": "check box",
    "android.widget.RadioButton": "radio button",
    "android.widget.EditText": "text",
    "android.widget.Spinner": "combo box",
    "android.widget.Switch": "toggle button",
    "android.widget.ToggleButton": "toggle button",
    "android.widget.SeekBar": "slider",
    "android.widget.TextView": "label",
    "android.widget.ImageView": "image",
    "android.view.View": "element",
}

KEY_EVENTS = {
    "return": "KEYCODE_ENTER", "enter": "KEYCODE_ENTER",
    "tab": "KEYCODE_TAB", "escape": "KEYCODE_ESCAPE",
    "back": "KEYCODE_BACK", "home": "KEYCODE_HOME",
    "space": "KEYCODE_SPACE", "backspace": "KEYCODE_DEL",
    "delete": "KEYCODE_FORWARD_DEL",
    "up": "KEYCODE_DPAD_UP", "down": "KEYCODE_DPAD_DOWN",
    "left": "KEYCODE_DPAD_LEFT", "right": "KEYCODE_DPAD_RIGHT",
    "menu": "KEYCODE_MENU", "search": "KEYCODE_SEARCH",
}

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
_COMPONENT_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9_.]*/\.?[A-Za-z][A-Za-z0-9_.]*$")


def parse_bounds(bounds):
    """'[x1,y1][x2,y2]' to (x, y, w, h), or None."""
    match = _BOUNDS_RE.match(str(bounds or "").strip())
    if not match:
        return None
    x1, y1, x2, y2 = (int(v) for v in match.groups())
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2 - x1, y2 - y1


def role_for_class(class_name, password=False):
    if password:
        return "password text"
    return CLASS_ROLES.get(class_name, "element")


def escape_input_text(text):
    """Escape text for `adb shell input text`.

    The device shell parses the argument again, so spaces become
    %s (the input tool's own convention) and shell characters are
    backslash-escaped. Newlines become the enter keycode's job,
    they are not sent as text."""
    out = []
    for char in str(text):
        if char == " ":
            out.append("%s")
        elif char == "%":
            out.append("%%")
        elif char in "\\\"'`$&;|<>*?~#(){}[]!":
            out.append("\\" + char)
        elif char in "\n\r":
            continue
        else:
            out.append(char)
    return "".join(out)


def key_event_for(combo):
    """One key name to an Android keycode name. Combinations are
    refused: `input keyevent` takes one key at a time and faking
    a chord would be a lie."""
    parts = [p.strip().lower() for p in str(combo).split("+") if p.strip()]
    if len(parts) != 1:
        raise CapabilityError(
            "android driver: key combinations are not supported, "
            "send one key at a time")
    key = parts[0]
    if key in KEY_EVENTS:
        return KEY_EVENTS[key]
    if len(key) == 1 and key.isalpha():
        return f"KEYCODE_{key.upper()}"
    if len(key) == 1 and key.isdigit():
        return f"KEYCODE_{key}"
    raise CapabilityError(f"android driver: unknown key {key!r}")


def parse_hierarchy(xml_text):
    """uiautomator dump XML to an Observation."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise DriverError(
            f"android driver: hierarchy dump did not parse: {exc}"
        ) from exc
    elements = []
    texts = {}
    packages = []

    def walk(node, path):
        if len(elements) >= 400:
            return
        attrs = node.attrib
        package = attrs.get("package", "")
        if package and package not in packages:
            packages.append(package)
        bounds = parse_bounds(attrs.get("bounds", ""))
        name = attrs.get("text") or attrs.get("content-desc") or ""
        clickable = attrs.get("clickable") == "true"
        editable = attrs.get("class") == "android.widget.EditText"
        if bounds and (clickable or editable or name):
            x, y, w, h = bounds
            elements.append(Element(
                idx=len(elements), app=package,
                window=packages[0] if packages else "",
                role=role_for_class(
                    attrs.get("class", ""),
                    password=attrs.get("password") == "true"),
                name=name, x=x, y=y, w=w, h=h,
                editable=editable,
                focused=attrs.get("focused") == "true",
                sensitive=attrs.get("enabled", "true") == "true",
                path=tuple(path)))
        if name and package:
            current = texts.get(package, "")
            if len(current) < 20000:
                texts[package] = (current + "\n" + name)[:20000]
        for i, child in enumerate(node):
            walk(child, path + [i])

    walk(root, [])
    return Observation(elements=elements, windows=packages,
                       texts=texts, taken_at=time.time())


def parse_focused_package(dumpsys_window):
    """The focused package out of `dumpsys window windows` text."""
    for line in str(dumpsys_window or "").splitlines():
        if "mCurrentFocus" in line or "mFocusedApp" in line:
            match = re.search(r"([A-Za-z][A-Za-z0-9_.]*)/", line)
            if match:
                return match.group(1)
    return ""


class AndroidDriver(DesktopDriver):
    id = "android"
    display_name = "Android (adb + uiautomator)"
    implemented = ALL_METHODS - {"read_clipboard", "activate_window"}
    verified_on_hardware = False
    hardware_note = ("Controls a phone or emulator over adb with "
                     "USB debugging on; the clipboard cannot be "
                     "read through adb.")

    def __init__(self, serial=None, adb_path=None, runner=None):
        self.serial = serial or os.environ.get("DESKDORA_ANDROID_SERIAL")
        self._adb_path = adb_path
        self._runner = runner

    def _adb_binary(self):
        binary = self._adb_path or shutil.which("adb")
        if not binary:
            raise CapabilityError(
                "android driver needs adb on this machine; install "
                "the Android platform tools")
        return binary

    def _adb(self, *args, timeout=30, binary_output=False):
        argv = [self._adb_binary()]
        if self.serial:
            argv += ["-s", self.serial]
        argv += list(args)
        run = self._runner or subprocess.run
        try:
            res = run(argv, capture_output=True,
                      text=not binary_output, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DriverError(f"adb could not run: {exc}") from exc
        if res.returncode != 0:
            stderr = res.stderr if isinstance(res.stderr, str) else \
                res.stderr.decode("utf-8", "replace")
            detail = stderr.strip().splitlines()
            raise DriverError(
                "adb failed: " + (detail[-1] if detail else
                                  f"exit code {res.returncode}"))
        return res.stdout

    def _require_device(self):
        out = self._adb("devices", timeout=15)
        ready = []
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                ready.append(parts[0])
        if self.serial:
            if self.serial not in ready:
                raise CapabilityError(
                    f"android device {self.serial} is not connected "
                    "or not authorised for USB debugging")
        elif not ready:
            raise CapabilityError(
                "no Android device is connected over adb; connect "
                "one with USB debugging on")
        elif len(ready) > 1:
            raise CapabilityError(
                "more than one Android device is connected; set "
                "DESKDORA_ANDROID_SERIAL to pick one")

    # -- observation ---------------------------------------------------
    def observe(self):
        self._require_device()
        remote = "/sdcard/deskdora-hierarchy.xml"
        dumped = self._adb("shell", "uiautomator", "dump", remote,
                           timeout=60)
        if "dumped" not in dumped.lower():
            # uiautomator can fail with exit code 0; reading the
            # file anyway would hand back a stale hierarchy.
            raise DriverError(
                f"android driver: hierarchy dump failed: "
                f"{dumped.strip()}")
        xml_text = self._adb("shell", "cat", remote, timeout=30)
        return parse_hierarchy(xml_text)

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
        self._require_device()
        self._adb("shell", "input", "tap", str(int(x)), str(int(y)))

    def double_click(self, x, y):
        self.click(x, y)
        time.sleep(0.12)
        self._adb("shell", "input", "tap", str(int(x)), str(int(y)))

    def type_text(self, text):
        self._require_device()
        escaped = escape_input_text(text)
        if escaped:
            self._adb("shell", "input", "text", escaped)

    def key(self, combo):
        self._require_device()
        self._adb("shell", "input", "keyevent", key_event_for(combo))

    def scroll(self, x, y, direction="down"):
        self._require_device()
        offset = 400 if direction == "down" else -400
        self._adb("shell", "input", "swipe", str(int(x)), str(int(y)),
                  str(int(x)), str(int(y) - offset), "300")

    # -- system ----------------------------------------------------------
    def launch(self, command):
        self._require_device()
        target = str(command).strip()
        if _COMPONENT_RE.match(target):
            self._adb("shell", "am", "start", "-n", target, timeout=30)
        elif _PACKAGE_RE.match(target):
            out = self._adb("shell", "monkey", "-p", target,
                            "-c", "android.intent.category.LAUNCHER",
                            "1", timeout=30)
            if "No activities found" in out or "monkey aborted" in out:
                raise DriverError(
                    f"android driver: no launchable app for {target}")
        else:
            raise ValueError(
                "android launch needs a package name like "
                "com.example.app or a component like "
                "com.example.app/.MainActivity")
        return command

    def screenshot(self, path):
        self._require_device()
        data = self._adb("exec-out", "screencap", "-p",
                         timeout=30, binary_output=True)
        if not data:
            raise DriverError("android driver: screencap returned nothing")
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def active_window_title(self):
        try:
            self._require_device()
            out = self._adb("shell", "dumpsys", "window", "windows",
                            timeout=30)
        except (CapabilityError, DriverError):
            return ""
        return parse_focused_package(out)
