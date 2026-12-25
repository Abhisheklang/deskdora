"""Actions: perform input on the X display with xdotool, capture
screenshots with scrot, and launch applications.

Everything here is deliberately thin and synchronous so the agent loop can
re-observe after every single action and verify what actually happened.
"""
from __future__ import annotations
import logging

import atexit
import os
import re
import shlex
import struct
import subprocess
import time

from .safety import (_command_app_denial, app_denial_reason,
                     is_denied_app, is_secure_role,
                     shell_denial_reason)

log=logging.getLogger(__name__)


class DeniedTargetError(PermissionError):
    """Input was aimed at a password manager, a secure prompt or a
    secure field.  Refused before any input is posted; there is no
    confirmation that can approve it."""


def _guard_target(app=None, role=None):
    reason = app_denial_reason(app)
    if reason:
        raise DeniedTargetError(reason)
    if is_secure_role(role):
        raise DeniedTargetError(
            "DeskDora never reads or types into a password field; "
            "enter the password yourself")


def _xdotool(*args, check=True):
    res = subprocess.run(["xdotool", *args], capture_output=True, text=True,
                         timeout=30)
    if check and res.returncode != 0:
        raise RuntimeError(f"xdotool {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout.strip()


BUTTONS = {"left": 1, "middle": 2, "right": 3}


def _button_number(button):
    if isinstance(button, str):
        number = BUTTONS.get(button.strip().lower())
        if number is None:
            raise ValueError(f"unknown mouse button: {button!r}")
        return number
    number = int(button)
    if number not in (1, 2, 3):
        raise ValueError(f"unknown mouse button: {button!r}")
    return number


def click(x, y, button=1, count=1, app=None, role=None):
    """Click at a point.  button is 1/2/3 or left/middle/right,
    count is the multi-click count (2 = double, 3 = triple)."""
    _guard_target(app, role)
    count = max(1, min(int(count), 5))
    args = ["mousemove", str(int(x)), str(int(y)), "click"]
    if count > 1:
        args += ["--repeat", str(count), "--delay", "90"]
    args.append(str(_button_number(button)))
    _xdotool(*args)


def double_click(x, y, app=None, role=None):
    click(x, y, button=1, count=2, app=app, role=role)


def right_click(x, y, app=None, role=None):
    click(x, y, button=3, app=app, role=role)


def middle_click(x, y, app=None, role=None):
    click(x, y, button=2, app=app, role=role)


def move(x, y, app=None):
    _guard_target(app)
    _xdotool("mousemove", str(int(x)), str(int(y)))


def drag(x1, y1, x2, y2, button=1, duration=0.45, steps=18,
         app=None, role=None):
    """Press at one point, move in small steps, release at the other.
    The button is released even when a step fails, so a drag can never
    leave the pointer holding something."""
    _guard_target(app, role)
    number = _button_number(button)
    steps = max(2, min(int(steps), 80))
    pause = max(0.0, min(float(duration), 5.0)) / steps
    _xdotool("mousemove", str(int(x1)), str(int(y1)))
    _xdotool("mousedown", str(number))
    _held_buttons.add(number)
    try:
        for i in range(1, steps + 1):
            x = x1 + (x2 - x1) * i / steps
            y = y1 + (y2 - y1) * i / steps
            _xdotool("mousemove", str(int(round(x))),
                     str(int(round(y))))
            if pause:
                time.sleep(pause)
    finally:
        try:
            _xdotool("mouseup", str(number))
        finally:
            _held_buttons.discard(number)


def type_text(text, delay_ms=12, app=None, role=None):
    _guard_target(app, role)
    # Typed text goes through stdin, never argv: argv is visible
    # in the process list while typing.
    res = subprocess.run(
        ["xdotool", "type", "--clearmodifiers", "--delay",
         str(delay_ms), "--file", "-"],
        input=str(text), capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        raise RuntimeError(f"xdotool type failed: {res.stderr.strip()}")


def key(combo, app=None, role=None):
    """combo is xdotool syntax: 'Return', 'ctrl+a', 'alt+F4', 'Tab' ..."""
    _guard_target(app, role)
    _xdotool("key", "--clearmodifiers", combo)


def scroll(x, y, direction="down", clicks=3, app=None):
    """Wheel clicks in one direction: up, down, left or right."""
    _guard_target(app)
    button = {"down": "5", "up": "4", "left": "6",
              "right": "7"}.get(str(direction).lower())
    if button is None:
        raise ValueError(f"unknown scroll direction: {direction!r}")
    _xdotool("mousemove", str(int(x)), str(int(y)),
             "click", "--repeat", str(max(1, int(clicks))), button)


def scroll_axes(x, y, dx=0, dy=0, app=None):
    """Pixel-delta scroll on both axes.  Roughly 40 px per wheel notch;
    positive dy scrolls down, positive dx scrolls right."""
    _guard_target(app)
    for delta, down_button, up_button in ((dy, "5", "4"), (dx, "7", "6")):
        notches = int(round(abs(delta) / 40.0))
        if delta and notches == 0:
            notches = 1
        if notches:
            _xdotool("mousemove", str(int(x)), str(int(y)), "click",
                     "--repeat", str(notches),
                     down_button if delta > 0 else up_button)


# Held input.  A hold is only useful paired with a release, and a run
# that ends or dies must not leave a key or button down: everything held
# through here is tracked and released by release_all(), which also runs
# at interpreter exit.
_held_keys: set[str] = set()
_held_buttons: set[int] = set()


def hold_key(combo, app=None, role=None):
    _guard_target(app, role)
    _xdotool("keydown", combo)
    _held_keys.add(combo)


def release_key(combo):
    _xdotool("keyup", combo)
    _held_keys.discard(combo)


def hold_button(button=1, x=None, y=None, app=None, role=None):
    _guard_target(app, role)
    number = _button_number(button)
    if x is not None and y is not None:
        _xdotool("mousemove", str(int(x)), str(int(y)))
    _xdotool("mousedown", str(number))
    _held_buttons.add(number)


def release_button(button=1):
    number = _button_number(button)
    _xdotool("mouseup", str(number))
    _held_buttons.discard(number)


def held_input():
    return {"keys": sorted(_held_keys), "buttons": sorted(_held_buttons)}


def release_all():
    """Release every held key and button.  Best effort, never raises:
    it runs on stop paths and at exit, where raising helps nobody."""
    for combo in list(_held_keys):
        try:
            _xdotool("keyup", combo)
        except Exception as _exc:
            log.warning('suppressed error in actions: %s',_exc)
        _held_keys.discard(combo)
    for number in list(_held_buttons):
        try:
            _xdotool("mouseup", str(number))
        except Exception as _exc:
            log.warning('suppressed error in actions: %s',_exc)
        _held_buttons.discard(number)


atexit.register(release_all)


def launch(command, wait=1.5):
    """Launch a GUI application detached from our process group.

    The command is parsed with shlex and executed as an argv list
    with no shell, so shell metacharacters in a planner-supplied
    command are inert arguments, never shell syntax (BugHunter C3).
    """
    argv = shlex.split(command)
    if not argv:
        raise ValueError("launch needs a non-empty command")
    # A password manager is never launched for operation, and dangerous
    # shell text is refused even though no shell would run it: the same
    # text typed into a terminal later must not become runnable.
    reason = _command_app_denial(command) \
        or shell_denial_reason(command)
    if reason:
        raise DeniedTargetError(reason)
    # Scrubbed environment: launched programs never receive
    # DeskDora's API keys or tokens.
    _keep = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "USER",
             "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
             "XDG_SESSION_TYPE", "DBUS_SESSION_BUS_ADDRESS",
             "XAUTHORITY", "TMPDIR", "SHELL", "TERM")
    env = {k: os.environ[k] for k in _keep if k in os.environ}
    subprocess.Popen(argv, shell=False, env=env,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    if wait:
        time.sleep(wait)
    return command


def active_window_title():
    try:
        return _xdotool("getactivewindow", "getwindowname", check=False)
    except Exception:
        return ""


def activate_window(title):
    """Best-effort raise of the window with this title, so a click lands
    on the app it was aimed at even if another window (e.g. DeskDora's
    own confirmation UI) was raised in between.  Never raises."""
    if not title or is_denied_app(title):
        return False
    try:
        # The title is data, not a pattern (CR6): escape it so a
        # title with regex characters matches itself literally
        # instead of matching nothing, the wrong window, or being
        # an invalid pattern altogether.  re.escape also escapes
        # the characters POSIX ERE (xdotool) treats specially.
        pattern = f"^{re.escape(title)}$"
        res = subprocess.run(
            ["xdotool", "search", "--name", pattern, "windowactivate"],
            capture_output=True, text=True, timeout=10)
        if res.returncode == 0:
            time.sleep(0.35)
            return True
    except Exception as _exc:
        log.warning('suppressed error in actions: %s',_exc)
    return False


# PNG chunk types that can carry text or embedded profiles.  A screenshot
# DeskDora keeps, logs or sends to the companion carries pixels only:
# no title, no comment, no software tag, nothing a capture tool chose
# to stamp into the file.
_PNG_METADATA_CHUNKS = {b"tEXt", b"zTXt", b"iTXt", b"tIME", b"iCCP",
                        b"eXIf"}


def strip_image_bytes(data):
    """PNG/JPEG bytes with text and EXIF metadata removed.

    Returns the cleaned bytes, or the input unchanged when there is
    nothing to strip or the shape is not recognised. Every capture
    path (file, companion frame, MCP observe) runs through here or
    strip_image_metadata, so no screenshot keeps a title, comment
    or software tag a capture tool stamped into it."""
    cleaned = None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        out = [data[:8]]
        offset = 8
        changed = False
        while offset + 8 <= len(data):
            length = struct.unpack(">I", data[offset:offset + 4])[0]
            kind = data[offset + 4:offset + 8]
            end = offset + 12 + length
            if end > len(data):
                return data
            if kind in _PNG_METADATA_CHUNKS:
                changed = True
            else:
                out.append(data[offset:end])
            offset = end
            if kind == b"IEND":
                break
        if changed:
            cleaned = b"".join(out)
    elif data.startswith(b"\xff\xd8"):
        out = [data[:2]]
        offset = 2
        changed = False
        while offset + 4 <= len(data) and data[offset] == 0xFF:
            marker = data[offset + 1]
            if marker == 0xDA:      # start of scan: image data follows
                out.append(data[offset:])
                offset = len(data)
                break
            length = struct.unpack(">H", data[offset + 2:offset + 4])[0]
            end = offset + 2 + length
            if end > len(data):
                return data
            # APP1 (EXIF/XMP) and COM segments carry the metadata.
            if marker in (0xE1, 0xFE):
                changed = True
            else:
                out.append(data[offset:end])
            offset = end
        if changed and offset >= len(data):
            cleaned = b"".join(out)
    return cleaned if cleaned is not None else data


def strip_image_metadata(path):
    """Remove text and EXIF metadata from a PNG or JPEG in place.

    Returns True when the file was rewritten.  Unknown or malformed
    files are left alone rather than corrupted."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return False
    cleaned = strip_image_bytes(data)
    if cleaned == data:
        return False
    with open(path, "wb") as fh:
        fh.write(cleaned)
    return True


def screenshot(path):
    """Capture the full display to a PNG file. Returns the path.
    Metadata chunks are stripped before the file is kept or shared."""
    title = active_window_title()
    if title and is_denied_app(title):
        raise DeniedTargetError(
            "DeskDora never captures a password manager or "
            "secure prompt")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    res = subprocess.run(["scrot", "-o", path], capture_output=True, text=True,
                         timeout=30)
    if res.returncode != 0 or not os.path.exists(path):
        raise RuntimeError(f"scrot failed: {res.stderr.strip()}")
    strip_image_metadata(path)
    return path


def copy_region_to_clipboard(x, y, w, h, app=None):
    """Copy a screen rectangle to the clipboard as a PNG image.

    Uses scrot's area capture into a temp file, strips metadata, then
    hands the bytes to xclip, xsel or wl-copy, whichever exists."""
    _guard_target(app)
    title = active_window_title()
    if title and is_denied_app(title):
        raise DeniedTargetError(
            "DeskDora never captures a password manager or "
            "secure prompt")
    if w <= 0 or h <= 0:
        raise ValueError("copy region needs a positive width and height")
    import tempfile
    fd, path = tempfile.mkstemp(suffix=".png", prefix="deskdora-region-")
    os.close(fd)
    try:
        area = f"{int(x)},{int(y)},{int(w)},{int(h)}"
        res = subprocess.run(["scrot", "-o", "-a", area, path],
                             capture_output=True, text=True, timeout=30)
        if res.returncode != 0 or not os.path.exists(path):
            raise RuntimeError(f"scrot failed: {res.stderr.strip()}")
        strip_image_metadata(path)
        with open(path, "rb") as fh:
            png = fh.read()
    finally:
        try:
            os.unlink(path)
        except OSError as _exc:
            log.warning('suppressed error in actions: %s',_exc)
    for argv in (["xclip", "-selection", "clipboard", "-t", "image/png"],
                 ["xsel", "--clipboard", "--input"],
                 ["wl-copy", "--type", "image/png"]):
        try:
            proc = subprocess.run(argv, input=png, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            return {"bytes": len(png), "via": argv[0]}
    raise RuntimeError(
        "no clipboard tool found (xclip, xsel or wl-copy); "
        "the region was captured but not copied")


def pointer_position():
    """(x, y) from xdotool, or None when it cannot be read."""
    try:
        out = _xdotool("getmouselocation", "--shell", check=False)
    except Exception:
        return None
    values = {}
    for line in out.splitlines():
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    try:
        return int(values["X"]), int(values["Y"])
    except (KeyError, ValueError):
        return None


def sleep(seconds):
    time.sleep(seconds)
