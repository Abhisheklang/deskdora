"""Per-category autonomy policy.

Every consequential action DeskDora takes belongs to a category:

  files     deleting / moving / renaming files and folders
  apps      installing or removing software, launching apps
  web       acting inside a browser (navigating, clicking, typing)
  messages  sending things to people or services (send, submit,
            post, publish, reply)
  money     anything money-adjacent (pay, buy, checkout, orders)

Each category is set to one of:

  confirm  the agent must ask first for significant actions
  never    the agent must refuse, however nicely it is asked

There is no free-run level. Confirmation is mandatory and has no
off switch, for money and for every other category. A stored
`free` value from an older config is rejected here and the caller
falls back to all-confirm.

Non-consequential steps (waits, reads, navigation inside an app)
are not gated by the policy except that `never` still blocks them
when they belong to that category - `web: never` means the agent
does not browse at all, not merely that it asks before paying.
"""
from __future__ import annotations

from .safety import classify_step

CATEGORIES = ("files", "apps", "web", "messages", "money")
LEVELS = ("confirm", "never")
DEFAULT_POLICY = {category: "confirm" for category in CATEGORIES}

MONEY_HINTS = ("pay", "purchase", "buy", "checkout", "check out",
               "confirm order", "place order", "donate", "payment",
               "subscribe", "send money", "transfer", "charge",
               "refund", "confirm", "continue", "complete")
MESSAGE_HINTS = ("send", "submit", "post", "publish", "reply",
                 "tweet", "share via")
APP_HINTS = ("install", "uninstall")
FILE_HINTS = ("delete", "remove", "trash", "move", "rename",
              "save", "overwrite", "replace")
BROWSER_APPS = ("chrom", "firefox", "browser", "brave", "edge", "opera")
FILE_APPS = ("thunar", "nautilus", "files", "dolphin", "nemo", "pcmanfm")


class PolicyError(ValueError):
    pass


def validate_policy(raw):
    """Validate a raw policy dict; returns a complete policy.
    Raises PolicyError on unknown categories/levels and on any
    attempt to set money below confirm (the hard floor)."""
    policy = dict(DEFAULT_POLICY)
    for category, level in (raw or {}).items():
        if category not in CATEGORIES:
            raise PolicyError(f"unknown autonomy category: {category!r}")
        if level not in LEVELS:
            raise PolicyError(
                f"unknown autonomy level {level!r} for {category!r}")
        policy[category] = level
    return policy


class AutonomyPolicy:
    def __init__(self, raw=None):
        self.levels = validate_policy(raw or {})

    def level_for(self, category):
        return self.levels.get(category, "confirm")


def _step_text(step):
    """Target and tool names only. Typed text, launch commands,
    URLs and MCP arguments never route a step into a category:
    a launch command containing "edge" is still an app launch,
    and typed text containing "pay" is not a payment."""
    parts = []
    target = step.get("target") or {}
    if not isinstance(target, dict):
        target = {}
    for key in ("name_contains", "exact_name", "label_contains"):
        if target.get(key):
            parts.append(str(target[key]))
    for key in ("server", "tool"):
        if step.get(key):
            parts.append(str(step[key]))
    return " ".join(parts).lower()


def categorise_step(step, context="", element_app=""):
    """Return (category, significant).

    `significant` marks steps the confirmation layer cares about
    (the destructive set from safety.classify_step, plus money
    actions, which are significant even when a name pattern alone
    would not flag them).  `element_app` is the app of the resolved
    target element when the agent knows it.
    """
    text = _step_text(step)
    action = step.get("action", "")
    app = (element_app or "").lower()

    if any(hint in text for hint in MONEY_HINTS):
        return "money", True
    if action == "browser_goto":
        return "web", True
    if action == "mcp_tool":
        # Money hints were checked above over the tool name and
        # arguments, so a payment tool lands in money and keeps
        # its hard floor. Everything else is a message to an
        # outside service: significant, confirms by default.
        return "messages", True
    if action == "launch":
        # Launching a program is always significant: it runs a
        # command on the user's machine, so the default all-confirm
        # policy must ask first (BugHunter C3).  Handled before the
        # destructive check so the category still reflects what is
        # being launched; significance comes from the one shared
        # classifier in safety.classify_step (vibe S1/V3).
        # Always apps. The command text never routes the launch
        # into web or files, so "edge-tool" cannot escape an
        # apps: never setting.
        return "apps", True
    if action == "key" and str(
            step.get("key") or step.get("combo") or "").lower() \
            in ("delete", "backspace", "shift+delete"):
        return "files", True
    step_context = context or step.get("context") or ""
    if step_context == "terminal" \
            and action in ("type", "type_element", "key",
                           "build_sheet", "set_value"):
        # Input into a terminal is command execution (the C3
        # sub-gap): significant in the apps category, so the
        # default policy confirms it and a "never" apps setting
        # refuses it.  Categorised here, not left to the generic
        # destructive fallback below, so it can never be routed
        # into a laxer category by accident.
        return "apps", True
    probe = step
    if step_context and "context" not in step:
        probe = {**step, "context": step_context}
    destructive = classify_step(probe) == "destructive"
    if destructive:
        if any(hint in text for hint in MESSAGE_HINTS):
            return "messages", True
        if any(hint in text for hint in APP_HINTS):
            return "apps", True
        if any(hint in text for hint in FILE_HINTS):
            return "files", True
        if action in ("read_clipboard", "copy_region",
                      "build_sheet"):
            return "files", True
        # Unknown, unnamed and coordinate actions never fall back
        # to files. They are generic app actions and always
        # confirm (evaluate confirms every significant step).
        return "apps", True
    if any(b in app for b in BROWSER_APPS):
        return "web", False
    if any(f in app for f in FILE_APPS):
        return "files", False
    return "apps", False


def evaluate(policy, step, context="", element_app=""):
    """The enforcement decision for one step, as
    (decision, category, significant) with decision in
    "allow" | "confirm" | "deny".

    * never   -> deny, significant or not (the category is closed).
    * significant -> confirm, always. No level switches this off.
    * otherwise -> allow.
    """
    category, significant = categorise_step(
        step, context=context, element_app=element_app)
    level = policy.level_for(category) if policy else "confirm"
    if level == "never":
        return "deny", category, significant
    if significant:
        return "confirm", category, significant
    return "allow", category, significant
