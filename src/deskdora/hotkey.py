"""Global hotkey (v3.7.3): summon DeskDora from anywhere.

The binding lives in the window process (it owns the window it
raises) and is driven by the ``hotkey`` config section:
``{"enabled": bool, "combo": "Ctrl+Alt+D"}``.

Platform truth, stated plainly: on **X11** a global grab works
through libkeybinder (the ``Keybinder`` GObject typelib) while
the app runs.  Under **Wayland**, global hotkeys are restricted
by the compositor - a client cannot grab keys like this, and
the binding will simply not register there.  Nothing in this
module pretends otherwise: when the backend is unavailable,
``available`` is False and no registration is faked.

This module is deliberately split so the logic is testable
without a display: combo parsing/validation is pure, and the
binding talks to a backend object (bind/unbind); the real
backend wraps Keybinder and is imported lazily, only when used.
"""
from __future__ import annotations
import logging
log=logging.getLogger(__name__)

DEFAULT_COMBO = "Ctrl+Alt+D"

_MODIFIERS = {
    "ctrl": "Control", "control": "Control",
    "alt": "Alt", "mod1": "Alt",
    "shift": "Shift",
    "meta": "Meta", "super": "Meta", "win": "Meta", "mod4": "Meta",
    "cmd": "Meta", "command": "Meta", "option": "Alt",
}

# Friendly key name -> GDK key name (what the accelerator wants).
_KEY_NAMES = {
    "space": "space", "tab": "Tab", "enter": "Return",
    "return": "Return", "esc": "Escape", "escape": "Escape",
    "delete": "Delete", "del": "Delete", "backspace": "BackSpace",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "pageup": "Page_Up",
    "pagedown": "Page_Down", "insert": "Insert",
}
_KEY_NAMES.update({f"f{i}": f"F{i}" for i in range(1, 25)})


def parse_combo(text):
    """Validate a combo like "Ctrl+Alt+D" and return its GTK
    accelerator string ("<Control><Alt>d").

    Raises ValueError with a plain-words reason: a global hotkey
    needs at least one modifier (a bare key would hijack normal
    typing everywhere), exactly one key, and known names only.
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("The shortcut is empty.")
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if len(parts) < 2:
        raise ValueError("The shortcut needs a modifier and a key "
                         "(e.g. Ctrl+Alt+D).")
    mods, key = parts[:-1], parts[-1]
    accel_mods = []
    for mod in mods:
        canonical = _MODIFIERS.get(mod.lower())
        if canonical is None:
            raise ValueError(f"Unknown modifier: {mod}. Use Ctrl, "
                             "Alt, Shift or Super.")
        tag = f"<{canonical}>"
        if tag not in accel_mods:
            accel_mods.append(tag)
    low = key.lower()
    if low in _MODIFIERS:
        raise ValueError("The shortcut must end with a key, not "
                         "another modifier.")
    if len(key) == 1 and key.isalnum():
        key_name = low
    elif low in _KEY_NAMES:
        key_name = _KEY_NAMES[low]
    else:
        raise ValueError(f"Unknown key: {key}. Use a letter, a "
                         "digit, or a named key like F5 or Space.")
    return "".join(accel_mods) + key_name


class KeybinderBackend:
    """The real backend: libkeybinder on X11.  Imported lazily so
    this module (and its tests) never needs a display or the
    typelib.  ``available`` is False wherever Keybinder can't
    init - Wayland included."""

    def __init__(self):
        self._kb = None
        try:
            import gi
            gi.require_version("Keybinder", "3.0")
            from gi.repository import Keybinder
            Keybinder.init()
            self._kb = Keybinder
        except Exception:
            self._kb = None

    @property
    def available(self):
        return self._kb is not None

    def bind(self, accel, callback):
        if self._kb is None:
            return False
        try:
            return bool(self._kb.bind(accel, callback, None))
        except Exception:
            return False

    def unbind(self, accel):
        if self._kb is None:
            return
        try:
            self._kb.unbind(accel)
        except Exception as _exc:
            log.warning('suppressed error in hotkey: %s',_exc)


class HotkeyBinding:
    """Owns one global binding: bind a combo to a callback,
    re-bind on change, release on demand.  With the toggle off
    (or an unavailable backend) nothing is registered - the
    release path is the same code the Settings toggle drives."""

    def __init__(self, backend=None):
        self._backend = backend if backend is not None \
            else KeybinderBackend()
        self._accel = None
        self._callback = None

    @property
    def available(self):
        return bool(getattr(self._backend, "available", False))

    @property
    def active_accel(self):
        return self._accel

    def bind(self, combo_text, callback):
        """(Re)bind.  Returns True when a grab is registered.
        Raises ValueError for a malformed combo - validation is
        the caller's first line, this is the second."""
        accel = parse_combo(combo_text)
        if accel == self._accel and self._callback is callback:
            return True
        self.release()
        if not self.available:
            return False
        if not self._backend.bind(accel, callback):
            return False
        self._accel = accel
        self._callback = callback
        return True

    def release(self):
        if self._accel is not None:
            self._backend.unbind(self._accel)
            self._accel = None
            self._callback = None

    def sync(self, config, callback):
        """Make the binding match a hotkey config section -
        what the window's watcher calls as Settings change.
        Returns the registered accelerator, or None."""
        cfg = config or {}
        if not cfg.get("enabled", True):
            self.release()
            return None
        try:
            accel = parse_combo(cfg.get("combo") or DEFAULT_COMBO)
        except ValueError:
            self.release()
            return None
        if accel == self._accel:
            return self._accel
        return accel if self.bind(cfg.get("combo")
                                  or DEFAULT_COMBO, callback) \
            else None


# ---------------------------------------------------------------------
# Shortcut registry, clash handling and the recorder.
#
# Esc twice is the stop shortcut and it cannot be changed or given
# away: it is reserved before any registry is consulted.  Other
# shortcuts are checked against DeskDora's own bindings, a curated
# set of operating-system combos per platform, and any other-app
# combos the caller knows about.  The curated sets are not
# exhaustive - no app can enumerate every OS binding - so a failed
# registration at bind time is also treated as a clash by callers,
# and the notice below is how that is surfaced.
# ---------------------------------------------------------------------
import time as _time

ESC_TWICE_ACTION = "esc_twice_stop"

_MOD_ORDER = ("Ctrl", "Alt", "Shift", "Super")
_MOD_DISPLAY = {"Control": "Ctrl", "Alt": "Alt", "Shift": "Shift",
                "Meta": "Super"}
_KEY_DISPLAY = {v: k.title() for k, v in _KEY_NAMES.items()}
_KEY_DISPLAY.update({"space": "Space", "Return": "Enter",
                     "Escape": "Esc", "BackSpace": "Backspace",
                     "Page_Up": "PageUp", "Page_Down": "PageDown"})

# Well-known system combos, in canonical display form.  "Cmd" is
# accepted as Super on input so macOS wording works in settings.
_SYSTEM_COMBOS = {
    "windows": {
        "Ctrl+Alt+Delete", "Alt+Tab", "Alt+F4", "Super+L",
        "Super+D", "Super+E", "Super+R", "Super+Tab",
        "Ctrl+Shift+Esc", "Super+Shift+S",
    },
    "macos": {
        "Super+Space", "Super+Tab", "Super+Q", "Super+H",
        "Super+Shift+3", "Super+Shift+4", "Super+Shift+5",
        "Ctrl+Super+Q", "Alt+Super+Esc",
    },
    "linux": {
        "Alt+Tab", "Super+L", "Alt+F4", "Ctrl+Alt+T",
        "Ctrl+Alt+Delete", "Alt+F2", "Super+D",
    },
}


def canonical_combo(text):
    """Display form of a combo: "alt+ctrl+d" -> "Ctrl+Alt+D".
    Validation is parse_combo's; this only normalises spelling and
    modifier order so clash checks compare like with like."""
    accel = parse_combo(text)
    mods = []
    rest = accel
    while rest.startswith("<"):
        end = rest.index(">")
        mods.append(_MOD_DISPLAY[rest[1:end]])
        rest = rest[end + 1:]
    mods.sort(key=_MOD_ORDER.index)
    key = _KEY_DISPLAY.get(rest, rest.upper() if len(rest) == 1
                           else rest)
    return "+".join(mods + [key])


def _is_esc_combo(text):
    return str(text or "").strip().lower() in (
        "esc", "escape", "esc+esc", "escape+escape")


class ShortcutRegistry:
    """DeskDora's shortcuts plus what they must not collide with.

    ``register`` returns a result dict.  On a clash with
    ``allow_auto_move`` the binding moves to the nearest free combo
    and the result carries a notice with a Change action, so the
    move is never silent.  Without auto-move the clash is reported
    and nothing is registered.
    """

    def __init__(self, platform="linux", system_combos=None,
                 other_app_combos=None):
        self.platform = str(platform or "linux").lower()
        known = set(_SYSTEM_COMBOS.get(self.platform, set()))
        for combo in system_combos or []:
            known.add(canonical_combo(combo))
        self._system = known
        self._other = {}
        for combo, owner in (other_app_combos or {}).items():
            self._other[canonical_combo(combo)] = str(owner)
        self._bindings = {}

    @property
    def bindings(self):
        return dict(self._bindings)

    def check(self, combo, for_action=None):
        """Conflicts for a combo: list of {source, owner, reason}.
        Empty means free as far as this registry knows."""
        if _is_esc_combo(combo):
            return [{"source": "reserved", "owner": "DeskDora",
                     "reason": "Esc twice stops everything and "
                               "cannot be changed or reassigned."}]
        canonical = canonical_combo(combo)
        conflicts = []
        if canonical in self._system:
            conflicts.append({
                "source": "system", "owner": "operating system",
                "reason": f"{canonical} is used by the operating "
                          "system."})
        if canonical in self._other:
            conflicts.append({
                "source": "other_app",
                "owner": self._other[canonical],
                "reason": f"{canonical} is used by "
                          f"{self._other[canonical]}."})
        for action, bound in self._bindings.items():
            if bound == canonical and action != for_action:
                conflicts.append({
                    "source": "deskdora", "owner": action,
                    "reason": f"{canonical} already runs "
                              f"'{action}' in DeskDora."})
        return conflicts

    def find_free(self, combo, for_action=None):
        """Nearest free combo to the wanted one: add a modifier
        first, then walk the key along.  Deterministic, so tests
        and the notice agree.  None when nothing nearby is free."""
        canonical = canonical_combo(combo)
        parts = canonical.split("+")
        mods, key = parts[:-1], parts[-1]
        candidates = []
        for extra in _MOD_ORDER:
            if extra not in mods:
                candidates.append("+".join(
                    sorted(mods + [extra], key=_MOD_ORDER.index)
                    + [key]))
        if len(key) == 1 and key.isalpha():
            for step in range(1, 26):
                nxt = chr((ord(key) - 65 + step) % 26 + 65)
                candidates.append("+".join(mods + [nxt]))
                for extra in _MOD_ORDER:
                    if extra not in mods:
                        candidates.append("+".join(
                            sorted(mods + [extra],
                                   key=_MOD_ORDER.index) + [nxt]))
        for candidate in candidates:
            if not self.check(candidate, for_action=for_action):
                return candidate
        return None

    def register(self, action, combo, allow_auto_move=False):
        if action == ESC_TWICE_ACTION or _is_esc_combo(combo):
            return {
                "status": "refused", "action": action,
                "combo": None,
                "notice": "Esc twice stops everything and cannot "
                          "be changed.",
                "conflicts": self.check(combo or "Esc",
                                        for_action=action),
            }
        canonical = canonical_combo(combo)
        conflicts = self.check(canonical, for_action=action)
        if not conflicts:
            self._bindings[action] = canonical
            return {"status": "ok", "action": action,
                    "combo": canonical, "notice": None,
                    "conflicts": []}
        if allow_auto_move:
            moved = self.find_free(canonical, for_action=action)
            if moved:
                self._bindings[action] = moved
                return {
                    "status": "moved", "action": action,
                    "combo": moved, "wanted": canonical,
                    "notice": f"{canonical} is already in use, so "
                              f"this shortcut moved to {moved}.",
                    "notice_action": "Change",
                    "conflicts": conflicts,
                }
        return {
            "status": "clash", "action": action, "combo": None,
            "wanted": canonical,
            "notice": conflicts[0]["reason"],
            "notice_action": "Change",
            "conflicts": conflicts,
        }

    def unregister(self, action):
        return self._bindings.pop(action, None)


class ShortcutRecorder:
    """Records one combo from key events, refusing conflicts with
    reasons as they are pressed.  Feed modifier and key presses;
    the recording finishes when a non-modifier key is pressed, and
    ``result`` says whether it can be used."""

    def __init__(self, registry, for_action=None):
        self._registry = registry
        self._for_action = for_action
        self._modifiers = []
        self._key = None
        self.cancelled = False

    def feed(self, key, modifiers=()):
        """One key press.  ``modifiers`` are the modifiers held at
        the time, in any spelling parse_combo accepts."""
        name = str(key or "").strip()
        if name.lower() in _MODIFIERS or name.lower() in (
                "cmd", "command", "option"):
            alias = {"cmd": "Super", "command": "Super",
                     "option": "Alt"}.get(name.lower())
            canonical = alias or _MOD_DISPLAY[
                _MODIFIERS[name.lower()]]
            if canonical not in self._modifiers:
                self._modifiers.append(canonical)
            return self.result()
        held = []
        for mod in modifiers or ():
            low = str(mod).strip().lower()
            if low in ("cmd", "command"):
                held.append("Super")
            elif low == "option":
                held.append("Alt")
            elif low in _MODIFIERS:
                held.append(_MOD_DISPLAY[_MODIFIERS[low]])
        for mod in held:
            if mod not in self._modifiers:
                self._modifiers.append(mod)
        self._key = name
        return self.result()

    def cancel(self):
        self.cancelled = True
        return self.result()

    def result(self):
        if self.cancelled:
            return {"status": "cancelled", "combo": None,
                    "reason": "Recording cancelled."}
        if self._key is None:
            return {"status": "recording", "combo": None,
                    "reason": "Press a key with a modifier."}
        if _is_esc_combo(self._key) and not self._modifiers:
            return {"status": "refused", "combo": None,
                    "reason": "Esc twice stops everything and "
                              "cannot be changed or reassigned."}
        if not self._modifiers:
            return {"status": "refused", "combo": None,
                    "reason": "A shortcut needs a modifier, or it "
                              "would hijack normal typing."}
        mods = sorted(self._modifiers, key=_MOD_ORDER.index)
        raw = "+".join(mods + [self._key])
        try:
            canonical = canonical_combo(raw)
        except ValueError as exc:
            return {"status": "refused", "combo": None,
                    "reason": str(exc)}
        conflicts = self._registry.check(
            canonical, for_action=self._for_action)
        if conflicts:
            return {"status": "refused", "combo": canonical,
                    "reason": conflicts[0]["reason"],
                    "conflicts": conflicts}
        return {"status": "ok", "combo": canonical, "reason": None,
                "conflicts": []}


class EscTwiceDetector:
    """Esc twice, quickly, means stop everything.  A single Esc is
    reported so the caller can clear drawings, stop speech, cancel
    a confirmation and dismiss an answer.  Any other key between
    the two presses breaks the sequence."""

    def __init__(self, window_seconds=0.8, clock=_time.monotonic):
        self.window_seconds = float(window_seconds)
        self._clock = clock
        self._first_at = None

    def press_escape(self, now=None):
        now = self._clock() if now is None else now
        if self._first_at is not None \
                and now - self._first_at <= self.window_seconds:
            self._first_at = None
            return "stop"
        self._first_at = now
        return "first"

    def press_other_key(self):
        self._first_at = None

    def reset(self):
        self._first_at = None

    @property
    def armed(self):
        return self._first_at is not None


class PushToTalk:
    """Hold-to-talk state.  The microphone is open only while the
    shortcut is held: key-down opens it, key-up closes it and
    starts transcription, Esc or a hold timeout closes it and
    discards.  Key auto-repeat while held changes nothing.

    When no microphone is available the state says so plainly and
    key-down is refused rather than pretending to listen."""

    def __init__(self, combo="Ctrl+Alt+Space",
                 max_hold_seconds=60.0, clock=_time.monotonic):
        self.combo = canonical_combo(combo)
        self.max_hold_seconds = float(max_hold_seconds)
        self._clock = clock
        self.state = "idle"  # idle|listening|transcribing|error
        self.mic_open = False
        self.available = True
        self.unavailable_reason = None
        self.partial = ""
        self.transcript = ""
        self._held_since = None

    def set_available(self, available, reason=None):
        self.available = bool(available)
        self.unavailable_reason = None if available else (
            reason or "No microphone is available.")
        if not available and self.state == "listening":
            self._close_mic()
            self.state = "error"
        if available and self.state == "error":
            self.state = "idle"
        return self.snapshot()

    def key_down(self, now=None, repeat=False):
        now = self._clock() if now is None else now
        if repeat or self.state == "listening":
            return self.snapshot()
        if not self.available:
            self.state = "error"
            return self.snapshot()
        if self.state == "transcribing":
            return self.snapshot()
        self.state = "listening"
        self.mic_open = True
        self.partial = ""
        self._held_since = now
        return self.snapshot()

    def key_up(self, now=None):
        if self.state != "listening":
            return self.snapshot()
        self._close_mic()
        self.state = "transcribing"
        return self.snapshot()

    def update_partial(self, text):
        """Partial transcription while held; ignored otherwise, so
        late partials cannot reopen a finished utterance."""
        if self.state == "listening":
            self.partial = str(text or "")
        return self.snapshot()

    def finish_transcription(self, text):
        if self.state == "transcribing":
            self.transcript = str(text or "")
            self.partial = ""
            self.state = "idle"
        return self.snapshot()

    def cancel(self, reason="cancelled"):
        self._close_mic()
        self.partial = ""
        self.state = "idle"
        return {**self.snapshot(), "cancel_reason": reason}

    def tick(self, now=None):
        now = self._clock() if now is None else now
        if self.state == "listening" and self._held_since is not None \
                and now - self._held_since >= self.max_hold_seconds:
            return self.cancel(reason="hold_timeout")
        return self.snapshot()

    def _close_mic(self):
        self.mic_open = False
        self._held_since = None

    def snapshot(self):
        return {
            "state": self.state, "mic_open": self.mic_open,
            "combo": self.combo, "partial": self.partial,
            "transcript": self.transcript,
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
        }
