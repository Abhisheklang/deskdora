"""Floating control overlay: the pure state mapping.

The GTK window in deskdora.window renders what this module
decides.  Keeping the mapping free of GTK imports makes the
behaviour testable: given a /api/status payload, what should the
overlay show, and which controls should it offer?

Control semantics are the service's own (the overlay's buttons call
the same /api/kill, /api/pause, /api/resume and /api/reset endpoints
as the companion):

* Freeze = pause at a step boundary (never mid-action).
* Resume continues a frozen run, or - after a kill - the queue.
  A kill-stopped run itself is never resumed; it offers Reset.
* Reset clears a finished/stopped run back to idle, which hides
  the overlay.
* A successful finish shows a DONE state (goal + steps + time)
  from the server's completion payload (v3.7.2) - it stays until
  Reset (its dismiss) or the next run.  Failed and killed runs
  keep the plain finished state; DONE is success-only.
"""
from __future__ import annotations

HIDDEN = {"visible": False, "mode": "hidden", "goal": "",
          "percent": None, "steps_text": "", "status_text": "",
          "planner_display": "",
          "can_stop": False, "can_freeze": False,
          "can_resume": False, "can_reset": False}


def overlay_state(status):
    """Map a /api/status payload to the overlay's view state."""
    status = status or {}
    state = status.get("state") or {}
    progress = status.get("progress") or {}
    result = state.get("result")
    goal = progress.get("goal") or state.get("goal") or ""
    disp = progress.get("planner_display") or ""

    if state.get("running"):
        paused = bool(progress.get("paused"))
        total = progress.get("step_total") or 0
        done = progress.get("steps_done") or 0
        status_text = ("PAUSED - AT A STEP BOUNDARY" if paused
                       else (progress.get("current_action")
                             or "WORKING"))
        eta = progress.get("eta_seconds")
        if eta and not paused:
            status_text += f" · ~{max(1, round(eta / 60))} MIN LEFT (EST.)"
        return {
            "visible": True,
            "mode": "paused" if paused else "running",
            "goal": goal,
            "percent": progress.get("percent") or 0,
            "steps_text": (f"STEP {done}/{total}" if total
                           else "PLANNING"),
            "status_text": status_text,
            "planner_display": disp,
            "can_stop": True,
            "can_freeze": not paused,
            "can_resume": paused,
            "can_reset": False,
        }

    completion = state.get("completion")
    if completion:
        # DONE (v3.7.2): a successful finish gets its own state,
        # rendered from the server's completion payload - goal,
        # steps and elapsed as measured by the service.  It stays
        # until Reset (the overlay's dismiss) or the next run.
        steps = int(completion.get("steps") or 0)
        steps_text = f"{steps} STEP" + ("" if steps == 1 else "S")
        elapsed = completion.get("elapsed_seconds")
        if elapsed:
            mins, secs = divmod(int(round(elapsed)), 60)
            steps_text += f" · {mins}:{secs:02d}"
        queue_waiting = bool(progress.get("queue_total")) and bool(
            progress.get("queue_halted")
            or progress.get("queue_paused"))
        return {
            "visible": True,
            "mode": "done",
            "goal": completion.get("goal") or goal,
            "percent": 100,
            "steps_text": steps_text,
            "status_text": "DONE",
            "planner_display": disp,
            "can_stop": False,
            "can_freeze": False,
            # Same rule as the finished state: resume only ever
            # continues a waiting queue, never this run.
            "can_resume": queue_waiting,
            "can_reset": True,
        }

    if result:
        queue_waiting = bool(progress.get("queue_total")) and bool(
            progress.get("queue_halted")
            or progress.get("queue_paused"))
        return {
            "visible": True,
            "mode": "finished",
            "goal": goal,
            "percent": progress.get("percent") or 0,
            "steps_text": "",
            "status_text": (result.get("status") or "done").upper(),
            "planner_display": disp,
            "can_stop": False,
            "can_freeze": False,
            # Only meaningful when a halted/paused queue is waiting:
            # resume then continues the queue, never this run.
            "can_resume": queue_waiting,
            "can_reset": True,
        }

    if progress.get("queue_total"):
        halted = bool(progress.get("queue_halted"))
        qpaused = bool(progress.get("queue_paused"))
        return {
            "visible": True,
            "mode": "queued",
            "goal": "Task queue",
            "percent": None,
            "steps_text": f"{progress.get('queue_total', 0)} WAITING",
            "status_text": ("STOPPED" if halted
                            else "PAUSED" if qpaused else "QUEUED"),
            "planner_display": disp,
            "can_stop": True,
            "can_freeze": not (halted or qpaused),
            "can_resume": halted or qpaused,
            "can_reset": False,
        }

    return dict(HIDDEN)


def overlay_enabled(config):
    """Features panel: the floating control window's master switch.
    Default on; only an explicit False hides it for good."""
    return bool((config or {}).get("feature_overlay", True))


def overlay_theme(config):
    """Appearance (v3.5) for the floating window: the config theme,
    normalised.  Only an exact "dark" is dark - a missing or
    hand-edited value falls back to the product default, light,
    so the overlay can never end up themeless."""
    return "dark" if (config or {}).get("theme") == "dark" else "light"


# ---------------------------------------------------------------------
# Edge light: a click-through neon border around the screen edges.
# Same state signal as the floating window:
#   running               -> lime (flowing / gently pulsing)
#   awaiting confirmation -> amber, pulsing faster
#   paused / frozen       -> amber, steady
#   finished / idle       -> off
# The user's style setting (off|single|double|flow) gates everything:
# "off" disables the overlay completely.
# ---------------------------------------------------------------------
EDGE_STYLES = ("off", "single", "double", "flow")


def edge_state(status, setting="single"):
    """Map a /api/status payload + the edge-light setting to the
    edge overlay's view state."""
    hidden = {"visible": False, "mode": "off", "style": setting,
              "animated": False}
    if setting not in EDGE_STYLES or setting == "off":
        return hidden
    status = status or {}
    state = status.get("state") or {}
    progress = status.get("progress") or {}

    if status.get("pending_confirmation"):
        return {"visible": True, "mode": "amber-fast",
                "style": setting, "animated": True}
    if state.get("running"):
        if progress.get("paused"):
            return {"visible": True, "mode": "amber-steady",
                    "style": setting, "animated": False}
        return {"visible": True, "mode": "lime",
                "style": setting, "animated": True}
    if progress.get("queue_paused") and progress.get("queue_total"):
        return {"visible": True, "mode": "amber-steady",
                "style": setting, "animated": False}
    return hidden


# ---------------------------------------------------------------------
# Confirmation pill: a small cursor-anchored ask with a countdown.
#
# The rules are the safety layer's, rendered: confirmation cannot
# be switched off, hovering pauses the countdown so the user can
# read, and a timeout means no - never yes.  Return confirms and
# Esc cancels from the keyboard.  This is the pure model; the
# window paints render() and forwards hover and keys.
# ---------------------------------------------------------------------
import math as _math
import re as _re
import time as _time

_SECRET_IN_SUMMARY = _re.compile(
    r"\b(password|api[- ]?key|secret|token|otp|pin)\s*[:=]\s*\S+",
    _re.IGNORECASE)


def _scrub_summary(text):
    return _SECRET_IN_SUMMARY.sub(r"\1: [hidden]", str(text or ""))


class ConfirmationPill:
    def __init__(self, summary, detail="", countdown_seconds=15,
                 cursor=None, screen=None, clock=_time.monotonic,
                 now=None):
        if not str(summary or "").strip():
            raise ValueError("A confirmation needs a summary.")
        if countdown_seconds < 3 or countdown_seconds > 120:
            raise ValueError(
                "Confirmation countdown must be 3 to 120 seconds.")
        self.summary = _scrub_summary(summary)
        self.detail = _scrub_summary(detail)
        self.countdown_seconds = float(countdown_seconds)
        self.cursor = tuple(cursor) if cursor else None
        self.screen = tuple(screen) if screen else None
        self._clock = clock
        self._started = self._clock() if now is None else now
        self._hover_started = None
        self._hover_total = 0.0
        self.state = "pending"  # pending|approved|denied
        self.decided_by = None  # button|keyboard|timeout

    @property
    def hovering(self):
        return self._hover_started is not None

    def remaining(self, now=None):
        now = self._clock() if now is None else now
        hover = self._hover_total
        if self._hover_started is not None:
            hover += now - self._hover_started
        elapsed = now - self._started - hover
        return max(0.0, self.countdown_seconds - elapsed)

    def tick(self, now=None):
        """Advance time.  Running out denies: timeout means no."""
        if self.state == "pending" and not self.hovering \
                and self.remaining(now) <= 0:
            self.state = "denied"
            self.decided_by = "timeout"
        return self.render(now=now)

    def hover_start(self, now=None):
        now = self._clock() if now is None else now
        # Hovering after the countdown already ran out cannot
        # revive it: the timeout denial lands first.
        self.tick(now=now)
        if self.state == "pending" and self._hover_started is None:
            self._hover_started = now
        return self.render(now=now)

    def hover_end(self, now=None):
        now = self._clock() if now is None else now
        if self._hover_started is not None:
            self._hover_total += now - self._hover_started
            self._hover_started = None
        return self.tick(now=now)

    def approve(self, by="button"):
        self.tick()
        if self.state == "pending":
            self.state = "approved"
            self.decided_by = by
        return self.render()

    def deny(self, by="button"):
        self.tick()
        if self.state == "pending":
            self.state = "denied"
            self.decided_by = by
        return self.render()

    def keyboard(self, key):
        """Return confirms, Esc cancels, everything else is
        ignored so stray typing cannot decide."""
        name = str(key or "").strip().lower()
        if name in ("return", "enter"):
            return self.approve(by="keyboard")
        if name in ("escape", "esc"):
            return self.deny(by="keyboard")
        return self.render()

    def _position(self, width=340, height=96):
        if not self.cursor:
            return None
        x = self.cursor[0] + 16
        y = self.cursor[1] + 16
        if self.screen:
            x = max(8, min(x, self.screen[0] - width - 8))
            y = max(8, min(y, self.screen[1] - height - 8))
        return [x, y, width, height]

    def render(self, now=None):
        remaining = self.remaining(now)
        return {
            "kind": "confirmation_pill",
            "state": self.state,
            "decided_by": self.decided_by,
            "summary": self.summary,
            "detail": self.detail,
            "rect": self._position(),
            "countdown_seconds": self.countdown_seconds,
            "remaining_seconds": round(remaining, 2),
            "countdown_fraction": round(
                remaining / self.countdown_seconds, 3),
            "hover_paused": self.hovering,
            "timeout_means": "no",
            "confirmation_mandatory": True,
            "buttons": [
                {"action": "approve", "label": "Yes, do it",
                 "key": "Return"},
                {"action": "deny", "label": "No", "key": "Esc"},
            ],
            "aria_label": (
                f"Confirmation needed: {self.summary}. "
                f"{round(remaining)} seconds left; no answer "
                "means no. Press Return to approve, Esc to "
                "cancel."),
        }


# ---------------------------------------------------------------------
# Buddy companion and label pill.
#
# The buddy is a small cursor companion: it follows the pointer,
# flies to a target when the agent points at one, ripples on a
# click and carries a speech bubble.  State is shown by glyph and
# colour and announced for screen readers.  Reduce-motion snaps
# instead of flying.  The label pill is the compact state-plus-stop
# surface anchored near the cursor.
# ---------------------------------------------------------------------
BUDDY_STATES = {
    "idle": {"glyph": "dot", "colour": "#6b7280",
             "label": "Idle"},
    "listening": {"glyph": "ear", "colour": "#2563eb",
                  "label": "Listening"},
    "thinking": {"glyph": "spinner", "colour": "#7c3aed",
                 "label": "Thinking"},
    "working": {"glyph": "hand", "colour": "#16a34a",
                "label": "Working"},
    "waiting": {"glyph": "hourglass", "colour": "#d97706",
                "label": "Waiting for you"},
    "paused": {"glyph": "pause", "colour": "#d97706",
               "label": "Paused"},
    "error": {"glyph": "cross", "colour": "#dc2626",
              "label": "Something went wrong"},
    "done": {"glyph": "check", "colour": "#16a34a",
             "label": "Done"},
}


class BuddyModel:
    def __init__(self, x=0, y=0, follow_cursor=True,
                 reduce_motion=False, speed_px_s=900,
                 clock=_time.monotonic):
        self.x, self.y = x, y
        self.follow_cursor = bool(follow_cursor)
        self.reduce_motion = bool(reduce_motion)
        self.speed_px_s = speed_px_s
        self._clock = clock
        self.state = "idle"
        self._target = None
        self._bubble = None
        self._bubble_until = 0.0
        self._ripples = []
        self._shake_until = 0.0
        self._burst_until = 0.0
        self.announcements = []

    def set_state(self, state, now=None):
        if state not in BUDDY_STATES:
            raise ValueError(
                f"Buddy state must be one of: "
                f"{', '.join(BUDDY_STATES)}.")
        now = self._clock() if now is None else now
        if state != self.state:
            self.state = state
            self.announcements.append(BUDDY_STATES[state]["label"])
            self.announcements = self.announcements[-20:]
            if state == "error":
                self._shake_until = now + (0 if self.reduce_motion
                                           else 0.45)
            if state == "done":
                self._burst_until = now + (0 if self.reduce_motion
                                           else 0.8)
        return self.render(now=now)

    def cursor_moved(self, x, y):
        if self.follow_cursor and self._target is None:
            self.x, self.y = x, y
        return self.render()

    def fly_to(self, x, y):
        if self.reduce_motion:
            self.x, self.y = x, y
            self._target = None
        else:
            self._target = (x, y)
        return self.render()

    def click_ripple(self, x, y, now=None):
        now = self._clock() if now is None else now
        if not self.reduce_motion:
            self._ripples.append({"x": x, "y": y, "at": now})
        return self.render(now=now)

    def say(self, text, ttl_seconds=4.0, now=None):
        now = self._clock() if now is None else now
        self._bubble = _scrub_summary(text)[:240]
        self._bubble_until = now + ttl_seconds
        if self._bubble:
            self.announcements.append(self._bubble)
        return self.render(now=now)

    def tick(self, dt_seconds, now=None):
        now = self._clock() if now is None else now
        if self._target is not None:
            tx, ty = self._target
            dx, dy = tx - self.x, ty - self.y
            distance = _math.hypot(dx, dy)
            step = self.speed_px_s * max(0.0, dt_seconds)
            if distance <= step or distance == 0:
                self.x, self.y = tx, ty
                self._target = None
            else:
                self.x += dx / distance * step
                self.y += dy / distance * step
        self._ripples = [r for r in self._ripples
                         if now - r["at"] < 0.6]
        return self.render(now=now)

    def render(self, now=None):
        now = self._clock() if now is None else now
        spec = BUDDY_STATES[self.state]
        bubble = self._bubble if now < self._bubble_until else None
        return {
            "kind": "buddy",
            "state": self.state,
            "glyph": spec["glyph"],
            "colour": spec["colour"],
            "label": spec["label"],
            "x": round(self.x, 1), "y": round(self.y, 1),
            "flying": self._target is not None,
            "bubble": bubble,
            "ripples": [dict(r) for r in self._ripples
                        if now - r["at"] < 0.6],
            "shaking": now < self._shake_until,
            "done_burst": now < self._burst_until,
            "reduce_motion": self.reduce_motion,
            "aria_label": spec["label"]
            + (f": {bubble}" if bubble else ""),
            "announcements": list(self.announcements),
        }


def label_pill(state="idle", mode="drive", recipient=None,
               running=False, cursor=None):
    """Compact label near the cursor: state, mode, where screen
    data is going, and a stop button whenever a run is active."""
    spec = BUDDY_STATES.get(state, BUDDY_STATES["idle"])
    sending = (f"Sending to {recipient}" if recipient
               else "On this computer")
    return {
        "kind": "label_pill",
        "state": state,
        "glyph": spec["glyph"],
        "colour": spec["colour"],
        "label": spec["label"],
        "mode": mode,
        "mode_label": {"guide": "Guide", "drive": "Drive",
                       "background": "Background"}.get(mode, mode),
        "sending_indicator": sending,
        "recipient": recipient,
        "cursor": list(cursor) if cursor else None,
        "stop": {"action": "stop", "label": "Stop",
                 "enabled": bool(running)},
        "aria_label": f"{spec['label']}, {mode} mode. {sending}.",
    }


# ---------------------------------------------------------------------
# Tray / menu-bar compact surface.
#
# One model for the macOS menu bar, the Windows tray and Linux
# tray where the desktop offers one.  Where no tray exists (some
# Linux desktops) the model says so and falls back to a compact
# window with the same contents - it never pretends a tray icon
# is showing when it is not.
# ---------------------------------------------------------------------
def compact_surface(status=None, recent_tasks=None, mode="drive",
                    recipient=None, platform="linux",
                    tray_available=None, mic_available=True,
                    background_available=False,
                    background_reason=None):
    status = status or {}
    state = status.get("state") or {}
    progress = status.get("progress") or {}
    running = bool(state.get("running"))
    paused = bool(progress.get("paused"))
    if status.get("pending_confirmation"):
        buddy_state = "waiting"
    elif running and paused:
        buddy_state = "paused"
    elif running:
        buddy_state = "working"
    elif (state.get("result") or {}).get("status") == "error":
        buddy_state = "error"
    elif state.get("completion"):
        buddy_state = "done"
    else:
        buddy_state = "idle"

    platform = str(platform or "linux").lower()
    if tray_available is None:
        # Windows and macOS always have the surface; Linux depends
        # on the desktop, so the caller must probe and pass it in.
        tray_available = platform in ("windows", "macos")
    if platform == "macos" and tray_available:
        surface, fallback_reason = "menu_bar", None
    elif tray_available:
        surface, fallback_reason = "tray", None
    else:
        surface = "compact_window"
        fallback_reason = ("This desktop offers no tray or "
                           "menu-bar surface, so DeskDora uses a "
                           "compact window instead.")

    modes = []
    for name in ("guide", "drive", "background"):
        entry = {"mode": name, "label": name.title(),
                 "selected": name == mode, "enabled": True,
                 "reason": None}
        if name == "background" and not background_available:
            entry["enabled"] = False
            entry["reason"] = background_reason or (
                "Background mode is not available on this system.")
        modes.append(entry)

    recent = []
    for task in (recent_tasks or [])[:5]:
        if isinstance(task, dict):
            recent.append({
                "title": str(task.get("title")
                             or task.get("goal") or "Task")[:80],
                "status": str(task.get("status") or ""),
            })
        else:
            recent.append({"title": str(task)[:80], "status": ""})

    spec = BUDDY_STATES[buddy_state]
    return {
        "kind": "compact_surface",
        "surface": surface,
        "fallback_reason": fallback_reason,
        "platform": platform,
        "icon": {"glyph": spec["glyph"], "colour": spec["colour"],
                 "state": buddy_state, "label": spec["label"]},
        "ask": {"enabled": True, "placeholder": "Ask DeskDora"},
        "talk": {"enabled": bool(mic_available),
                 "reason": None if mic_available else
                 "No microphone is available.",
                 "push_to_talk": True},
        "modes": modes,
        "status_text": spec["label"],
        "goal": progress.get("goal") or state.get("goal") or "",
        "recent_tasks": recent,
        "stop": {"action": "stop", "label": "Stop",
                 "enabled": running,
                 "shortcut": "Esc twice"},
        "open_full_window": {"action": "open", "label": "Open "
                             "DeskDora"},
        "sending_indicator": (f"Sending to {recipient}"
                              if recipient
                              else "On this computer"),
        "recipient": recipient,
        "aria_label": f"DeskDora: {spec['label']}, {mode} mode.",
    }
