"""Modes: Guide, Drive and Background, plus dry-run and takeover.

One gate decides what a run may do, so the planner prompt is never
the only thing standing between a model and the desktop:

* Guide draws and explains.  Acting verbs are refused.
* Drive acts on the desktop with the pointer and keyboard.
* Background acts inside one bound app through its accessibility
  actions.  The pointer stays put, the user's keyboard focus is
  untouched, and there is no fallback to foreground input: when the
  platform backend cannot act in the background, the action is
  refused with the reason, never quietly done another way.

Confirmation cannot be switched off.  Risky targets (Delete, Send,
Submit, Pay and friends) always confirm in every mode that acts,
and a dry run reports that a step would have asked instead of
asking, because nothing is executed.

This module is the pure decision layer.  Platform backends (UI
Automation on Windows, Accessibility actions on macOS, AT-SPI
actions on Linux) plug into ``BackgroundSession``; where a backend
is missing the capability report says so plainly.
"""
from __future__ import annotations

import hashlib
import json
import math
import time

from .guide import GUIDE_VERBS, GuideError, ensure_guide_verb
from .hotkey import EscTwiceDetector

MODES = ("guide", "drive", "background")

# Verbs that change something.  Unknown verbs are treated as
# mutating and refused by the gate: fail closed.
MUTATING_VERBS = frozenset({
    "click", "double_click", "right_click", "middle_click",
    "click_at", "right_click_at", "middle_click_at",
    "multi_click_at", "move", "copy_region",
    "click_element", "press_element", "type", "type_into_element",
    "type_element", "key", "press", "hotkey", "scroll",
    "scroll_element", "drag",
    "launch", "open", "set_value", "toggle", "focus_element",
    "hold", "release", "hold_key", "release_key", "hold_button",
    "release_button", "release_all", "submit", "delete", "send",
    "mcp_tool", "browser_goto", "build_sheet",
    "task_add", "task_activate", "task_done",
})
READ_ONLY_VERBS = frozenset({
    "wait", "inspect", "describe", "extract", "done", "fail",
    "read_clipboard", "say", "ask", "note",
}) | GUIDE_VERBS

# Background mode may only use element actions.  Coordinate clicks,
# raw typing and key chords would move the pointer or steal focus,
# which is exactly what the mode promises not to do.
BACKGROUND_VERBS = frozenset({
    "click_element", "press_element", "type_into_element",
    "type_element", "set_value", "toggle", "focus_element",
    "scroll_element",
})

# Target names that always confirm, however safe the verb looks.
RISKY_TARGET_HINTS = (
    "delete", "remove", "trash", "erase", "discard", "send",
    "submit", "pay", "buy", "purchase", "checkout", "place order",
    "install", "uninstall", "format", "transfer", "donate",
)
ALWAYS_CONFIRM_VERBS = frozenset({
    "launch", "open", "delete", "send", "submit", "mcp_tool",
    "browser_goto", "click_at", "right_click_at",
    "middle_click_at", "multi_click_at", "drag", "copy_region",
    "read_clipboard", "hold_key", "hold_button", "hold",
    "set_value", "toggle", "build_sheet", "type_element",
    "type_into_element", "browser_click", "browser_type",
    "observe",
    "screenshot",
})

PASSWORD_ROLES = frozenset({
    "password text", "password", "secure text field",
    "axsecuretextfield",
})


class ModeError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def is_password_role(role):
    from .safety import is_secure_role
    return is_secure_role(role) or \
        str(role or "").strip().lower() in PASSWORD_ROLES


def request_hash(request):
    """Hash binding a confirmation to this exact request."""
    payload = {
        "verb": request.verb, "target_name": request.target_name,
        "target_app": str(request.target_app),
        "element_role": request.element_role,
        "element_id": request.element_id,
        "payload": request.payload,
    }
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, default=str).encode()).hexdigest()


class ConfirmationPolicy:
    """Confirmation is mandatory.  There is no off position: asking
    for one is an error, not a setting."""

    def __init__(self, enabled=True):
        if not enabled:
            raise ModeError(
                "confirmation_mandatory",
                "Confirmation cannot be switched off. Risky "
                "actions always ask first.")
        self.enabled = True

    def requires(self, verb, target_name=""):
        verb = str(verb or "").lower()
        if verb in ALWAYS_CONFIRM_VERBS:
            return True
        name = str(target_name or "").lower()
        return any(hint in name for hint in RISKY_TARGET_HINTS) \
            or any(hint in name for hint in
                   ("confirm", "continue", "complete", "subscribe",
                    "charge", "refund", "replace", "overwrite"))


class ActionRequest:
    def __init__(self, verb, target_name="", target_app=None,
                 element_role="", element_id=None, description="",
                 payload=None):
        self.verb = str(verb or "").strip().lower().replace("-", "_")
        self.target_name = target_name or ""
        self.target_app = target_app
        self.element_role = element_role or ""
        self.element_id = element_id
        self.description = description or self.verb
        self.payload = dict(payload or {})

    @property
    def mutating(self):
        return self.verb in MUTATING_VERBS

    @property
    def known(self):
        return self.verb in MUTATING_VERBS or \
            self.verb in READ_ONLY_VERBS

    def to_dict(self):
        return {"verb": self.verb, "target_name": self.target_name,
                "target_app": self.target_app,
                "element_role": self.element_role,
                "element_id": self.element_id,
                "description": self.description,
                "payload": dict(self.payload)}


def _decision(status, reason, request, would_confirm=False):
    return {"status": status, "reason": reason,
            "verb": request.verb,
            "would_confirm": would_confirm,
            "confirmation_mandatory": True}


class ModeGate:
    """Authorises one action at a time for the current mode.

    ``authorize(request, confirmed=False)`` returns a decision:
    allow, needs_confirmation, refused or simulated (dry-run).
    A needs_confirmation decision becomes allow only when the same
    request comes back with confirmed=True, which the caller sets
    after the human said yes on the confirmation surface.
    """

    def __init__(self, mode="drive", dry_run=False,
                 bound_app=None, background_capability=None,
                 confirmation=None):
        mode = str(mode or "").lower()
        if mode not in MODES:
            raise ModeError(
                "unknown_mode",
                f"Mode must be one of: {', '.join(MODES)}.")
        self.mode = mode
        self.dry_run = bool(dry_run)
        self.bound_app = bound_app
        self.background_capability = background_capability
        self.confirmation = confirmation or ConfirmationPolicy()

    def set_mode(self, mode, bound_app=None,
                 background_capability=None):
        """Switching into Background needs a bound app; switching
        anywhere never drops the confirmation policy."""
        mode = str(mode or "").lower()
        if mode not in MODES:
            raise ModeError(
                "unknown_mode",
                f"Mode must be one of: {', '.join(MODES)}.")
        if mode == "background" and bound_app is None \
                and self.bound_app is None:
            raise ModeError(
                "no_bound_app",
                "Background mode acts in one chosen app. Pick "
                "the app first.")
        self.mode = mode
        if bound_app is not None:
            self.bound_app = bound_app
        if background_capability is not None:
            self.background_capability = background_capability
        return self.mode

    def authorize(self, request, confirmed=False):
        if not isinstance(request, ActionRequest):
            request = ActionRequest(**request) \
                if isinstance(request, dict) else \
                ActionRequest(str(request))
        if not request.known:
            return _decision(
                "refused",
                f"Unknown action '{request.verb}' is refused.",
                request)
        # Denied apps and secure fields refuse in every mode,
        # guide and read-only included. Inspecting a vault is
        # still operating it.
        from .safety import is_denied_app
        app_name = request.target_app
        if isinstance(app_name, dict):
            app_name = app_name.get("name") or \
                app_name.get("bundle_id") or ""
        if app_name and is_denied_app(str(app_name)):
            return _decision(
                "refused",
                "DeskDora never operates a password manager or "
                "secure prompt.", request)
        if is_password_role(request.element_role):
            return _decision(
                "refused",
                "Password fields are never acted on or read. "
                "The user types their own password.", request)
        if self.mode == "guide":
            try:
                ensure_guide_verb(request.verb)
            except GuideError as exc:
                return _decision("refused", str(exc), request)
            return _decision("allow", "Guide mode: drawing only.",
                             request)
        if self.mode == "background":
            refusal = self._background_refusal(request)
            if refusal:
                return _decision("refused", refusal, request)
        needs = (request.mutating
                 or request.verb in ALWAYS_CONFIRM_VERBS) \
            and self.confirmation.requires(
                request.verb, request.target_name)
        # Key/type payloads: Return, Delete and multiline text
        # confirm even though the verb alone looks ordinary.
        payload = request.payload or {}
        key = str(payload.get("key") or "").lower()
        text = str(payload.get("text") or "")
        if request.verb == "key" and key in (
                "return", "enter", "delete", "backspace"):
            needs = True
        if request.verb in ("type", "type_element",
                            "type_into_element") \
                and "\n" in text.strip("\n"):
            needs = True
        if request.verb in ("click", "double_click", "right_click",
                            "middle_click", "click_element",
                            "press_element", "toggle") \
                and not str(request.target_name or "").strip():
            needs = True
        if self.dry_run:
            return _decision(
                "simulated",
                "Dry run: recorded, not executed."
                + (" This step would ask for confirmation."
                   if needs else ""),
                request, would_confirm=needs)
        if needs:
            # Confirmation is bound to this exact request. The
            # caller echoes the hash from the needs_confirmation
            # decision; a bare boolean or a hash for a different
            # request never approves.
            token = request_hash(request)
            if confirmed != token:
                decision = _decision(
                    "needs_confirmation",
                    "This action needs the user's confirmation.",
                    request, would_confirm=True)
                decision["confirmation_token"] = token
                return decision
        return _decision("allow", "Allowed.", request,
                         would_confirm=needs)

    def _background_refusal(self, request):
        if request.verb == "read_clipboard":
            return ("The clipboard is not part of the bound app, "
                    "so background mode does not read it.")
        if not self.bound_app:
            return ("Background mode has no bound app, so it "
                    "refuses every action.")
        if request.verb in READ_ONLY_VERBS:
            # Read-only still stays inside the bound app.
            if request.target_app is None:
                if request.verb in ("inspect", "describe",
                                    "extract"):
                    return ("Background mode cannot tell which "
                            "app that read belongs to, so it "
                            "refuses.")
                return None
            if not _same_app(request.target_app, self.bound_app):
                return ("That element belongs to a different app "
                        "than the one bound for background mode.")
            return None
        if request.verb not in BACKGROUND_VERBS:
            return ("Background mode only uses element actions in "
                    "the bound app; coordinate clicks, raw typing "
                    "and key chords would disturb the user, so "
                    f"'{request.verb}' is refused here.")
        cap = self.background_capability
        if not isinstance(cap, dict) or not cap.get("available"):
            cap = cap if isinstance(cap, dict) else {}
            return ("Background acting is not available on this "
                    "system: " + (cap.get("reason")
                                  or "no backend or capability "
                                     "report.") +
                    " Nothing was done in the foreground instead.")
        if False:
            return ("Background acting is not available on this "
                    "system: " + (cap.get("reason")
                                  or "no backend.") +
                    " Nothing was done in the foreground instead.")
        if request.target_app is None:
            return ("Background mode cannot tell which app that "
                    "element belongs to, so it refuses.")
        if not _same_app(request.target_app, self.bound_app):
            return ("That element belongs to a different app than "
                    "the one bound for background mode.")
        return None


def _same_app(a, b):
    if not a or not b:
        return False
    if isinstance(a, dict) and isinstance(b, dict):
        if a.get("pid") is not None and b.get("pid") is not None:
            return a["pid"] == b["pid"] and \
                a.get("started_at") == b.get("started_at")
        left = a.get("bundle_id") or a.get("name")
        right = b.get("bundle_id") or b.get("name")
        return bool(left) and bool(right) and \
            str(left).strip().lower() == str(right).strip().lower()
    if isinstance(a, dict) or isinstance(b, dict):
        other = b if isinstance(a, dict) else a
        named = a if isinstance(a, dict) else b
        left = named.get("bundle_id") or named.get("name")
        return bool(left) and bool(other) and \
            str(left).strip().lower() == str(other).strip().lower()
    return str(a).strip().lower() == str(b).strip().lower()


# ---------------------------------------------------------------------
# Background mode backend abstraction
# ---------------------------------------------------------------------
_MECHANISMS = {
    "windows": ("UI Automation patterns",
                "Acts through UI Automation invoke, value and "
                "selection patterns without moving the pointer."),
    "macos": ("Accessibility actions",
              "Acts through AXPress and AXValue on the bound "
              "app's elements without moving the pointer."),
    "linux": ("AT-SPI actions",
              "Acts through AT-SPI action and value interfaces "
              "on the bound app without moving the pointer."),
}


def background_capability(platform, backend_present=True,
                          stop_monitor_present=True):
    """Honest capability report.  Background acting needs both a
    platform accessibility backend and a working stop monitor
    (Esc twice / takeover); without either it is unavailable and
    the gate refuses instead of falling back to the foreground."""
    platform = str(platform or "").lower()
    if platform not in _MECHANISMS:
        return {"available": False, "platform": platform,
                "mechanism": None,
                "reason": f"No background backend for "
                          f"'{platform}'."}
    mechanism, note = _MECHANISMS[platform]
    if not backend_present:
        return {"available": False, "platform": platform,
                "mechanism": mechanism,
                "reason": f"The {mechanism} backend is not "
                          "available on this machine."}
    if not stop_monitor_present:
        return {"available": False, "platform": platform,
                "mechanism": mechanism,
                "reason": "No stop monitor is running, so Esc "
                          "twice could not stop background work."}
    return {"available": True, "platform": platform,
            "mechanism": mechanism, "reason": None, "note": note}


class BackgroundSession:
    """Acts in one bound app instance through a backend.

    Backend contract (each platform implements it with its own
    accessibility API):
      identity() -> {"pid":..., "started_at":..., "name":...}
      perform(request_dict) -> {"ok": bool, ...}
      pointer_position() -> (x, y) or None when unknown

    The session re-checks identity before every action, so a
    restarted app (same name, new process) is not acted on by
    mistake, and it verifies the pointer did not move when the
    backend can report it.  A moved pointer pauses the session:
    the promise was broken and a human should look.
    """

    def __init__(self, backend, bound_app, gate=None):
        self.backend = backend
        self.bound_app = bound_app
        self.gate = gate or ModeGate(
            mode="background", bound_app=bound_app,
            background_capability={
                "available": bool(backend is not None and
                                  hasattr(backend, "perform")),
                "reason": None if backend is not None else
                "no backend"})
        self.paused = False
        self.pause_reason = None

    def perform(self, request, confirmed=False):
        if not isinstance(request, ActionRequest):
            request = ActionRequest(**request)
        if self.paused:
            return {"status": "refused",
                    "reason": "Background session is paused: "
                              + str(self.pause_reason),
                    "executed": False}
        identity = None
        try:
            identity = self.backend.identity()
        except Exception:
            identity = None
        if identity is not None and not _same_app(identity,
                                                  self.bound_app):
            self.paused = True
            self.pause_reason = ("the bound app instance changed "
                                 "(it may have restarted)")
            return {"status": "refused", "executed": False,
                    "reason": "The bound app instance changed, so "
                              "nothing was acted on. Rebind the "
                              "app to continue."}
        decision = self.gate.authorize(request, confirmed=confirmed)
        if decision["status"] != "allow":
            return {**decision, "executed": False}
        before = self._pointer()
        try:
            result = self.backend.perform(request.to_dict()) or {}
        except Exception as exc:
            return {"status": "error", "executed": False,
                    "reason": f"Background action failed: {exc}"}
        after = self._pointer()
        pointer_moved = before is not None and after is not None \
            and tuple(before) != tuple(after)
        if pointer_moved:
            self.paused = True
            self.pause_reason = "the pointer moved during a " \
                                "background action"
        return {"status": "ok" if result.get("ok", True) else "error",
                "executed": True, "pointer_moved": pointer_moved,
                "pointer_before": before, "pointer_after": after,
                "result": result}

    def _pointer(self):
        probe = getattr(self.backend, "pointer_position", None)
        if probe is None:
            return None
        try:
            pos = probe()
        except Exception:
            return None
        return tuple(pos) if pos is not None else None

    def resume(self):
        self.paused = False
        self.pause_reason = None
        return True


# ---------------------------------------------------------------------
# Dry-run recording and replay
# ---------------------------------------------------------------------
class DryRunRecorder:
    """Records what a run would do, executing nothing.  There is
    deliberately no executor parameter: a dry run cannot post
    input even by accident.  Confirmations are reported per step
    (would_confirm), never asked."""

    def __init__(self, gate=None, clock=time.monotonic):
        self.gate = gate or ModeGate(mode="drive", dry_run=True)
        if not self.gate.dry_run:
            self.gate = ModeGate(mode=self.gate.mode, dry_run=True,
                                 bound_app=self.gate.bound_app,
                                 background_capability=
                                 self.gate.background_capability)
        self._clock = clock
        self._started = None
        self.steps = []

    def record(self, request, now=None):
        now = self._clock() if now is None else now
        if self._started is None:
            self._started = now
        if not isinstance(request, ActionRequest):
            request = ActionRequest(**request) \
                if isinstance(request, dict) else \
                ActionRequest(str(request))
        decision = self.gate.authorize(request)
        from .safety import scrub_for_log
        step = {
            "index": len(self.steps),
            "at_seconds": round(now - self._started, 3),
            "request": scrub_for_log(request.to_dict()),
            "status": decision["status"],
            "would_confirm": decision["would_confirm"],
            "reason": decision["reason"],
            "executed": False,
        }
        self.steps.append(step)
        return step

    def summary(self):
        return {
            "steps": len(self.steps),
            "would_confirm": sum(1 for s in self.steps
                                 if s["would_confirm"]),
            "refused": sum(1 for s in self.steps
                           if s["status"] == "refused"),
            "executed": 0,
            "dry_run": True,
        }


def replay_history(entries, speed=1.0, gate=None):
    """Replay a past run in dry-run: same decisions, scaled timing,
    nothing executed.  Entries are history dicts with a verb or
    action, an optional target name and an optional offset
    (at_seconds / elapsed_seconds).  Returns the replay timeline."""
    if speed <= 0:
        raise ModeError("bad_speed", "Replay speed must be positive.")
    recorder = DryRunRecorder(gate=gate)
    timeline = []
    for entry in entries or []:
        entry = entry or {}
        verb = entry.get("verb") or entry.get("action") or "wait"
        offset = entry.get("at_seconds",
                           entry.get("elapsed_seconds", 0)) or 0
        request = ActionRequest(
            verb,
            target_name=entry.get("target_name")
            or (entry.get("target") or {}).get("name_contains", "")
            if isinstance(entry.get("target"), dict)
            else entry.get("target_name", ""),
            element_role=entry.get("element_role", ""),
            description=entry.get("description", ""))
        step = recorder.record(request, now=float(offset))
        timeline.append({
            **step,
            "replay_at_seconds": round(float(offset) / speed, 3),
        })
    return {"timeline": timeline, "summary": recorder.summary(),
            "speed": speed, "executed": 0}


# ---------------------------------------------------------------------
# Touch takeover: real input pauses Drive mode
# ---------------------------------------------------------------------
TAKEOVER_TOLERANCES = (0, 4, 8, 16, 32)


class TakeoverMonitor:
    """Watches for the user grabbing mouse or keyboard mid-run.

    Synthetic input (DeskDora's own) is noted so it never counts
    as takeover.  Real pointer movement pauses once it travels
    further than the tolerance from where the agent last put the
    pointer, so a nudge or a shaky desk does not stop a run but
    deliberately taking the mouse does.  Buttons, wheel and any
    real key pause at once.  Resuming is explicit: the monitor
    never un-pauses itself."""

    def __init__(self, tolerance_px=8):
        if tolerance_px < 0 or tolerance_px > 100:
            raise ModeError(
                "bad_tolerance",
                "Pointer tolerance must be 0 to 100 pixels.")
        self.tolerance_px = tolerance_px
        self.paused = False
        self.reason = None
        self._anchor = None

    def note_synthetic(self, x, y):
        self._anchor = (x, y)

    def feed_mouse(self, x, y, synthetic=False, button=False,
                   wheel=False):
        if synthetic:
            self.note_synthetic(x, y)
            return self.snapshot()
        if self.paused:
            return self.snapshot()
        if button or wheel:
            return self._pause("mouse button" if button
                               else "scroll wheel")
        if self._anchor is None:
            self._anchor = (x, y)
            return self.snapshot()
        distance = math.hypot(x - self._anchor[0],
                              y - self._anchor[1])
        if distance > self.tolerance_px:
            return self._pause(
                f"pointer moved {round(distance)} px, past the "
                f"{self.tolerance_px} px tolerance")
        return self.snapshot()

    def feed_keyboard(self, key, synthetic=False):
        if synthetic or self.paused:
            return self.snapshot()
        return self._pause(f"key pressed ({key})")

    def _pause(self, reason):
        self.paused = True
        self.reason = reason
        return self.snapshot()

    def resume(self, x=None, y=None):
        self.paused = False
        self.reason = None
        if x is not None and y is not None:
            self._anchor = (x, y)
        return self.snapshot()

    def snapshot(self):
        return {"paused": self.paused, "reason": self.reason,
                "tolerance_px": self.tolerance_px}


class StopController:
    """Esc handling for a run.  First Esc: clear transient
    drawings, stop speech, cancel any confirmation, dismiss the
    answer card.  Second Esc inside the window: stop everything
    and release held input.  The shortcut itself cannot be
    changed (see hotkey.ShortcutRegistry)."""

    def __init__(self, window_seconds=0.8, clock=time.monotonic):
        self._detector = EscTwiceDetector(
            window_seconds=window_seconds, clock=clock)
        self.stopped = False

    def press_escape(self, now=None):
        outcome = self._detector.press_escape(now=now)
        if outcome == "stop":
            self.stopped = True
            return {"action": "stop_all",
                    "effects": ["stop_run", "release_held_input",
                                "clear_drawings", "stop_speech",
                                "cancel_confirmation",
                                "dismiss_answer"]}
        return {"action": "dismiss",
                "effects": ["clear_transient_drawings",
                            "stop_speech", "cancel_confirmation",
                            "dismiss_answer"]}

    def press_other_key(self):
        self._detector.press_other_key()

    def reset(self):
        self._detector.reset()
        self.stopped = False
