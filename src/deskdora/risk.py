"""Risk scoring for plan steps and command-language lines.

Every mutating action gets a score from 0 to 100 with plain reasons.
Two rules sit on top of the arithmetic and cannot be tuned away:

* The risky-target floor.  A click or press aimed at a Delete, Send,
  Submit or Pay style target scores at least FLOOR_SCORE and always
  needs a human confirmation, whatever autonomy level or model opinion
  says.  Confirmation has no off switch.
* Hard denies stay denies.  A password manager, a secure field or
  dangerous shell text scores 100 and is refused, never confirmed.

Safe navigation and clipboard-read combos (Tab, arrows, Ctrl+C, find,
zoom, tab switching) score near zero and skip the check, so the gate
only interrupts when interrupting matters.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .safety import (DESTRUCTIVE_NAME_HINTS, classify_step,
                     is_secure_role, is_terminal_app, step_denial_reason)

CONFIRM_THRESHOLD = 50
FLOOR_SCORE = 75

# Target names that always confirm, however the step was phrased.
RISKY_TARGET_HINTS = (
    "delete", "send", "submit", "pay", "buy", "checkout", "check out",
    "place order", "purchase", "payment", "donate", "transfer money",
    "send money", "erase", "discard", "uninstall", "format", "install",
    "publish", "post", "reply", "share", "confirm order", "empty trash",
    "remove", "confirm", "continue", "complete", "subscribe",
    "charge", "refund", "transfer", "replace", "overwrite",
)

# Combos that only move focus, look, or copy.  They skip risk scoring.
SAFE_KEY_COMBOS = {
    "tab", "shift+tab", "left", "right", "up", "down", "home", "end",
    "page_up", "page_down", "pageup", "pagedown", "escape", "esc",
    "ctrl+c", "ctrl+a", "ctrl+f", "ctrl+tab", "ctrl+shift+tab",
    "ctrl+page_up", "ctrl+page_down", "ctrl+plus", "ctrl+minus",
    "ctrl+0",
    "cmd+c", "cmd+a", "cmd+f", "alt+tab",
}

_READ_ONLY_ACTIONS = {
    "move", "hover", "scroll", "wait", "inspect", "say", "point",
    "note", "task", "task_add", "task_activate", "task_done", "done",
    "fail", "ask", "focus_element", "release_key", "release_button",
    "release_all", "extract", "status",
}
_MUTATING_ACTIONS = {
    "click", "double_click", "right_click", "middle_click",
    "multi_click", "click_at", "right_click_at", "middle_click_at",
    "multi_click_at", "click_element", "press_element", "drag",
    "type", "type_element", "key", "hold_key", "hold_button",
    "launch", "open", "open_app", "browser_goto", "mcp_tool",
    "build_sheet", "copy_region", "read_clipboard", "set_value",
    "toggle", "browser_click", "browser_type",
}


@dataclass
class RiskAssessment:
    score: int
    level: str                    # low | medium | high | denied
    reasons: list = field(default_factory=list)
    requires_confirmation: bool = False
    denied: bool = False
    floor_applied: bool = False
    skipped: bool = False         # safe combo, check skipped

    def to_dict(self):
        return {
            "score": self.score, "level": self.level,
            "reasons": list(self.reasons),
            "requires_confirmation": self.requires_confirmation,
            "denied": self.denied, "floor_applied": self.floor_applied,
            "skipped": self.skipped,
        }


def _target_name(step, element=None):
    if element is not None:
        name = getattr(element, "name", "") or ""
        label = getattr(element, "label", "") or ""
        if name or label:
            return f"{name} {label}".strip().lower()
    target = step.get("target") if isinstance(step.get("target"), dict) \
        else {}
    parts = []
    for key in ("name_contains", "exact_name", "label_contains", "name"):
        value = target.get(key) or step.get(key)
        if isinstance(value, str) and value:
            parts.append(value)
    return " ".join(parts).lower()


def _level(score, denied=False):
    if denied:
        return "denied"
    if score >= FLOOR_SCORE:
        return "high"
    if score >= CONFIRM_THRESHOLD:
        return "medium"
    return "low"


def score_step(step, element=None, context=""):
    """Score one plan step.  `element` is the resolved target when the
    caller has it, so a numbered click is judged by the real button
    name, not by the absence of one.  `context` names where input lands
    ('terminal', 'files') when the step does not carry it."""
    if not isinstance(step, dict):
        return RiskAssessment(
            score=FLOOR_SCORE, level="high",
            reasons=["the step shape cannot be proven safe"],
            requires_confirmation=True)
    action = step.get("action") or ""
    step_context = context or step.get("context") or ""
    element_app = getattr(element, "app", "") if element is not None else ""
    probe = dict(step)
    if step_context and "context" not in probe:
        probe["context"] = step_context
    if element_app and "element_app" not in probe:
        probe["element_app"] = element_app
    if element is not None and is_secure_role(getattr(element, "role", "")):
        target = probe.get("target")
        probe["target"] = {**(target if isinstance(target, dict) else {}),
                           "role": element.role}

    denial = step_denial_reason(probe)
    if denial is not None:
        return RiskAssessment(score=100, level="denied",
                              reasons=[denial],
                              requires_confirmation=False, denied=True)

    # Safe navigation and clipboard-read combos skip the check.
    if action == "key":
        combo = "+".join(p.strip() for p in
                         str(step.get("key") or "").lower().split("+"))
        if combo in SAFE_KEY_COMBOS and step_context != "terminal":
            return RiskAssessment(score=0, level="low",
                                  reasons=["safe navigation or copy combo"],
                                  skipped=True)

    score = 0
    reasons = []
    floor = False
    name = _target_name(step, element)

    if action in _READ_ONLY_ACTIONS:
        score = 5
        reasons.append("read-only or show-only action")
    elif action in ("click", "double_click", "right_click",
                    "middle_click", "multi_click", "click_element",
                    "press_element"):
        score = 30
        reasons.append("clicking a named control")
        if not name:
            score = 60
            reasons.append("the click target has no resolvable name")
    elif action in ("click_at", "right_click_at", "middle_click_at",
                    "multi_click_at"):
        score = 65
        reasons.append("coordinate click with no element name to judge")
    elif action == "drag":
        score = 60
        reasons.append("a drag can move, drop or bin something")
    elif action in ("type", "type_element"):
        score = 25
        reasons.append("typing into a field")
        text = step.get("text") if isinstance(step.get("text"), str) else ""
        if "\n" in text.strip("\n"):
            score = max(score, 60)
            reasons.append("multiline typing presses Return between lines")
        if len(text) > 500:
            score = max(score, 45)
            reasons.append("a long block of typed text")
    elif action == "key":
        combo = str(step.get("key") or "").lower()
        score = 20
        reasons.append("a key press")
        if combo in ("return", "enter"):
            score = 55
            reasons.append("Return can submit or run what is focused")
        if "delete" in combo or "backspace" in combo:
            score = max(score, 55)
            reasons.append("a delete key can remove the selection")
            if step_context == "files":
                score = max(score, FLOOR_SCORE)
                floor = True
                reasons.append("deleting in a file manager")
        if combo in ("ctrl+alt+t", "alt+f2"):
            score = max(score, 70)
            reasons.append("opens a command surface")
    elif action in ("hold_key", "hold_button"):
        score = 55
        reasons.append("held input keeps acting until released")
    elif action in ("launch", "open", "open_app"):
        score = 70
        reasons.append("launching runs a program on this machine")
    elif action == "browser_goto":
        score = 55
        reasons.append("navigating the browser leaves the desktop")
    elif action == "mcp_tool":
        score = 65
        reasons.append("an external tool call can change things elsewhere")
    elif action == "copy_region":
        score = 55
        reasons.append("copying a screen region writes the clipboard")
    elif action == "read_clipboard":
        score = 60
        reasons.append("the clipboard can hold a copied password")
    elif action in ("set_value", "toggle"):
        score = 55
        reasons.append("setting a value or toggling a control")
    elif action == "build_sheet":
        score = 65
        reasons.append("typing and confirming cell by cell")
    elif action in _MUTATING_ACTIONS:
        score = 50
        reasons.append("a mutating action")
    else:
        score = 40
        reasons.append("an action with no specific risk profile")

    if step_context == "terminal" and action in (
            "type", "type_element", "key", "build_sheet"):
        score = max(score, 80)
        reasons.append("input lands in a terminal, where Return runs it")
    if element_app and is_terminal_app(element_app) and action in (
            "type", "type_element", "key"):
        score = max(score, 80)
        reasons.append("the target app is a terminal")

    # The risky-target floor: Delete, Send, Submit, Pay and friends
    # always confirm, even when the base score or an autonomy setting
    # would let them through.
    risky = [hint for hint in RISKY_TARGET_HINTS if hint in name]
    if risky and action in _MUTATING_ACTIONS:
        if score < FLOOR_SCORE:
            score = FLOOR_SCORE
        floor = True
        reasons.append(
            f"risky target name ({risky[0]}): always confirmed")
    elif name and any(hint in name for hint in DESTRUCTIVE_NAME_HINTS) \
            and action in _MUTATING_ACTIONS:
        score = max(score, CONFIRM_THRESHOLD)
        reasons.append("the target name reads as destructive")

    # Never score below the shared classifier: a step it calls
    # destructive confirms here too.
    if classify_step(probe) == "destructive":
        score = max(score, CONFIRM_THRESHOLD)

    score = max(0, min(100, int(score)))
    return RiskAssessment(
        score=score, level=_level(score), reasons=reasons,
        requires_confirmation=score >= CONFIRM_THRESHOLD,
        floor_applied=floor)


def requires_confirmation(step, element=None, context=""):
    """True when the step must reach a human, or is denied outright."""
    assessment = score_step(step, element=element, context=context)
    return assessment.denied or assessment.requires_confirmation
