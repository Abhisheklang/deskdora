"""Guide mode: draw on the screen, never act on it.

Guide mode is the read-only sibling of Drive mode.  The planner may
point, circle, label and explain, but every acting verb (click,
type, key, launch, ...) is refused here, in code, not just in the
prompt.  This module is the pure model behind the drawing surface:
validation, limits, erase, answer cards and the render spec the
overlay window paints.  It imports no GUI toolkit, so the rules are
testable headless on Linux, Windows and macOS alike; each platform
renderer only has to paint ``render_spec()`` and forward hover,
click and right-click back in.

Safety rules that live here rather than in a renderer:

* Drawings never cover a password field.  The caller supplies the
  current password rectangles and any drawing whose box touches one
  is refused.  Password values are never read by this module.
* Drawing or answer text that asks the user for a secret (a
  password, one-time code, PIN, card number, seed phrase, API key)
  is refused outright.
* Links in answer cards are inert.  Markdown links, autolinks and
  raw HTML are flattened to plain text segments; nothing in an
  answer card is clickable.
"""
from __future__ import annotations

import math
import re
import time
import uuid

# Canonical shapes and the aliases planners naturally emit.
SHAPES = (
    "point", "box", "highlight", "circle", "ellipse", "line",
    "arrow", "stroke", "badge", "label", "card", "text", "pen",
    "marker",
)
ALIASES = {
    "rect": "box",
    "rectangle": "box",
    "oval": "ellipse",
    "ring": "circle",
    "polyline": "stroke",
    "freehand": "stroke",
    "highlighter": "highlight",
    "step": "badge",
    "step_badge": "badge",
    "callout": "card",
    "note": "card",
    "eraser": "erase",
    "erase": "erase",
    "clear": "clear",
    "answer": "answer",
}

# Verbs Guide mode accepts.  Everything else is an acting verb and
# is refused, including verbs this build does not know: fail closed.
GUIDE_VERBS = frozenset({
    "draw", "erase", "clear", "answer", "point", "say", "ask",
    "done", "wait", "inspect", "describe",
})
ACTING_VERBS = frozenset({
    "click", "double_click", "right_click", "click_at", "type",
    "key", "press", "hotkey", "scroll", "drag", "launch", "open",
    "move", "hold", "release", "set_value", "toggle", "submit",
    "delete", "send", "pay", "mcp_tool", "browser_goto",
})

TEXT_LIMITS = {"label": 120, "text": 120, "card": 600}
ANSWER_LIMIT = 4000
BADGE_MIN, BADGE_MAX = 1, 99
STROKE_MIN_POINTS, STROKE_MAX_POINTS = 2, 48
WIDTH_MIN, WIDTH_MAX = 1, 24
MIN_ALPHA = 0.35
SPEEDS = {"slow": 0.5, "normal": 1.0, "fast": 2.0}
SPEED_MIN, SPEED_MAX = 0.1, 8.0
ICONS = frozenset({
    "info", "check", "warning", "question", "star", "pin",
    "arrow", "eye", "hand",
})

_COLOURS = {
    "red": (220, 38, 38), "orange": (234, 88, 12),
    "amber": (217, 119, 6), "yellow": (202, 138, 4),
    "green": (22, 163, 74), "lime": (101, 163, 13),
    "teal": (13, 148, 136), "blue": (37, 99, 235),
    "purple": (147, 51, 234), "pink": (219, 39, 119),
    "black": (17, 24, 39), "white": (249, 250, 251),
}
DEFAULT_COLOUR = (37, 99, 235, 1.0)

_SECRET_NOUNS = (
    r"password|passphrase|one[- ]?time (?:code|password)|otp|pin|"
    r"secret|api[- ]?key|access token|credit card|card number|cvv|"
    r"seed phrase|recovery (?:code|phrase)|bank (?:details|account)"
)
_SECRET_ASK = re.compile(
    r"\b(?:type|enter|share|tell|send|give|provide|paste|write|"
    r"read out|show|reveal|confirm)\b[^.\n]{0,60}\b(?:"
    + _SECRET_NOUNS + r")\b",
    re.IGNORECASE)
_SECRET_ASK_REVERSE = re.compile(
    r"\bwhat(?:'s| is) your\b[^.\n]{0,30}\b(?:" + _SECRET_NOUNS
    + r")\b", re.IGNORECASE)
# A credential pasted into a drawing is refused too, whoever wrote it.
_SECRET_VALUE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{16,}\b|\bghp_[A-Za-z0-9]{20,}\b|"
    r"\b(?:password|api[- ]?key|secret|token)\s*[:=]\s*\S+|"
    r"\b\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{4}\b)",
    re.IGNORECASE)

_LINK_MD = re.compile(r"\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_LINK_HTML = re.compile(r"<a\b[^>]*>(.*?)</a>", re.IGNORECASE | re.S)
_TAG = re.compile(r"<[^>]+>")
_AUTOLINK = re.compile(r"\b(?:https?://|www\.)[^\s<>()\[\]]+")


class GuideError(ValueError):
    """A drawing or answer was refused.  ``code`` is stable for
    callers and tests; the message is plain words for the user."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def canonical_shape(name):
    low = str(name or "").strip().lower().replace("-", "_")
    if low in SHAPES:
        return low
    if low in ALIASES:
        return ALIASES[low]
    raise GuideError("unknown_shape", f"Unknown drawing shape: {name!r}.")


def ensure_guide_verb(verb):
    """Refuse acting verbs in Guide mode.  Returns the verb when it
    is a guide verb; unknown verbs are refused as well."""
    low = str(verb or "").strip().lower().replace("-", "_")
    if low in GUIDE_VERBS:
        return low
    raise GuideError(
        "acting_verb_refused",
        f"Guide mode never acts, so '{verb}' is refused. "
        "Switch to Drive mode to act on the screen.")


def check_text_safe(text, limit, what="Drawing text"):
    text = "" if text is None else str(text)
    if len(text) > limit:
        raise GuideError(
            "text_too_long",
            f"{what} is limited to {limit} characters "
            f"(got {len(text)}).")
    if _SECRET_ASK.search(text) or _SECRET_ASK_REVERSE.search(text):
        raise GuideError(
            "secret_request_refused",
            "Guide drawings must not ask for a password, code or "
            "other secret. Point at the field and let the user "
            "type it themselves.")
    if _SECRET_VALUE.search(text):
        raise GuideError(
            "secret_value_refused",
            "That text looks like it contains a secret value, so "
            "it will not be drawn on screen.")
    return text


def parse_colour(value):
    """Colour name or hex (#rgb, #rrggbb, #rrggbbaa) to an RGBA
    tuple.  Alpha below the floor is refused: a nearly invisible
    drawing guides nobody and can hide what it covers."""
    if value is None:
        return DEFAULT_COLOUR
    if isinstance(value, (list, tuple)) and len(value) in (3, 4):
        try:
            r, g, b = (int(value[0]), int(value[1]), int(value[2]))
            a = float(value[3]) if len(value) == 4 else 1.0
        except (TypeError, ValueError):
            raise GuideError("bad_colour", f"Bad colour: {value!r}.")
    else:
        text = str(value).strip().lower()
        if text in _COLOURS:
            r, g, b = _COLOURS[text]
            a = 1.0
        elif re.fullmatch(r"#[0-9a-f]{3}", text):
            r, g, b = (int(c * 2, 16) for c in text[1:])
            a = 1.0
        elif re.fullmatch(r"#[0-9a-f]{6}", text):
            r, g, b = (int(text[i:i + 2], 16) for i in (1, 3, 5))
            a = 1.0
        elif re.fullmatch(r"#[0-9a-f]{8}", text):
            r, g, b = (int(text[i:i + 2], 16) for i in (1, 3, 5))
            a = int(text[7:9], 16) / 255.0
        else:
            raise GuideError(
                "bad_colour",
                f"Unknown colour: {value!r}. Use a colour name "
                "or a hex value like #2563eb.")
    if not all(0 <= c <= 255 for c in (r, g, b)):
        raise GuideError("bad_colour", f"Bad colour: {value!r}.")
    if a < MIN_ALPHA or a > 1.0:
        raise GuideError(
            "colour_too_faint",
            f"Drawing colour alpha must be at least {MIN_ALPHA} "
            "so the drawing stays clearly visible.")
    return (r, g, b, round(a, 3))


def parse_speed(value):
    if value is None:
        return 1.0
    if isinstance(value, str) and value.strip().lower() in SPEEDS:
        return SPEEDS[value.strip().lower()]
    try:
        speed = float(value)
    except (TypeError, ValueError):
        raise GuideError(
            "bad_speed",
            "Drawing speed must be slow, normal, fast or a number.")
    if not SPEED_MIN <= speed <= SPEED_MAX:
        raise GuideError(
            "bad_speed",
            f"Drawing speed must be between {SPEED_MIN} and "
            f"{SPEED_MAX}.")
    return speed


def parse_width(value):
    if value is None:
        return 3
    try:
        width = float(value)
    except (TypeError, ValueError):
        raise GuideError("bad_width", "Drawing width must be a number.")
    if not WIDTH_MIN <= width <= WIDTH_MAX:
        raise GuideError(
            "bad_width",
            f"Drawing width must be between {WIDTH_MIN} and "
            f"{WIDTH_MAX}.")
    return int(width) if width == int(width) else width


def parse_icon(value):
    if value is None:
        return None
    low = str(value).strip().lower()
    # No brand marks on drawings: a logo next to guidance reads as
    # an endorsement and can be used to fake a trusted prompt.
    if any(word in low for word in ("logo", "brand", "deskdora",
                                    "skydive", "trademark")):
        raise GuideError(
            "brand_icon_refused",
            "Brand logos are not allowed on guide drawings.")
    if low not in ICONS:
        raise GuideError(
            "unknown_icon",
            f"Unknown drawing icon: {value!r}. Use one of: "
            + ", ".join(sorted(ICONS)) + ".")
    return low


def _num(geometry, key, required=True, default=None):
    value = geometry.get(key, default)
    if value is None:
        if required:
            raise GuideError(
                "missing_geometry",
                f"This drawing needs a '{key}' coordinate.")
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise GuideError(
            "bad_geometry", f"Coordinate '{key}' must be a number.")
    if not math.isfinite(number):
        raise GuideError(
            "bad_geometry", f"Coordinate '{key}' must be finite.")
    return int(number) if number == int(number) else number


def _points(geometry):
    raw = geometry.get("points")
    if not isinstance(raw, (list, tuple)):
        raise GuideError(
            "missing_geometry",
            "This drawing needs a 'points' list of [x, y] pairs.")
    if not STROKE_MIN_POINTS <= len(raw) <= STROKE_MAX_POINTS:
        raise GuideError(
            "bad_points",
            f"A stroke needs {STROKE_MIN_POINTS} to "
            f"{STROKE_MAX_POINTS} points (got {len(raw)}).")
    points = []
    for item in raw:
        if isinstance(item, dict):
            points.append((_num(item, "x"), _num(item, "y")))
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            points.append((_num({"x": item[0]}, "x"),
                           _num({"y": item[1]}, "y")))
        else:
            raise GuideError(
                "bad_points", "Each point must be an [x, y] pair.")
    return points


def normalise_geometry(shape, geometry):
    """Validate geometry for a shape and return a plain dict.
    Rectangles accept x/y/w/h or x1/y1/x2/y2; circles accept a
    centre plus radius or a top-left plus radius."""
    g = dict(geometry or {})
    if shape in ("point", "badge"):
        return {"x": _num(g, "x"), "y": _num(g, "y")}
    if shape in ("box", "highlight", "marker", "card", "label",
                 "text"):
        if "w" not in g and "x2" in g:
            x, y = _num(g, "x", default=g.get("x1")), _num(
                g, "y", default=g.get("y1"))
            x2, y2 = _num(g, "x2"), _num(g, "y2")
            g = {"x": min(x, x2), "y": min(y, y2),
                 "w": abs(x2 - x), "h": abs(y2 - y)}
        default_w = 220 if shape in ("card", "label", "text") else None
        default_h = 64 if shape == "card" else 36
        out = {"x": _num(g, "x"), "y": _num(g, "y"),
               "w": _num(g, "w", required=default_w is None,
                         default=default_w),
               "h": _num(g, "h", required=False, default=default_h)}
        if out["w"] <= 0 or out["h"] <= 0:
            raise GuideError(
                "bad_geometry", "A rectangle needs a positive "
                "width and height.")
        return out
    if shape == "circle":
        r = _num(g, "r", required=False, default=g.get("radius"))
        if r is None:
            raise GuideError("missing_geometry",
                             "A circle needs a radius 'r'.")
        if "cx" in g or "cy" in g:
            cx, cy = _num(g, "cx"), _num(g, "cy")
        else:
            cx, cy = _num(g, "x") + r, _num(g, "y") + r
        if r <= 0:
            raise GuideError("bad_geometry",
                             "A circle radius must be positive.")
        return {"cx": cx, "cy": cy, "r": r}
    if shape == "ellipse":
        rx = _num(g, "rx", required=False, default=g.get("w", 0) / 2
                  if g.get("w") else None)
        ry = _num(g, "ry", required=False, default=g.get("h", 0) / 2
                  if g.get("h") else None)
        if rx is None or ry is None:
            raise GuideError("missing_geometry",
                             "An ellipse needs 'rx' and 'ry'.")
        if "cx" in g or "cy" in g:
            cx, cy = _num(g, "cx"), _num(g, "cy")
        else:
            cx, cy = _num(g, "x") + rx, _num(g, "y") + ry
        if rx <= 0 or ry <= 0:
            raise GuideError("bad_geometry",
                             "Ellipse radii must be positive.")
        return {"cx": cx, "cy": cy, "rx": rx, "ry": ry}
    if shape in ("line", "arrow"):
        out = {"x1": _num(g, "x1"), "y1": _num(g, "y1"),
               "x2": _num(g, "x2"), "y2": _num(g, "y2")}
        if shape == "arrow":
            out["straight"] = bool(g.get("straight", True))
        return out
    if shape in ("stroke", "pen"):
        return {"points": _points(g)}
    raise GuideError("unknown_shape", f"Unknown drawing shape: {shape!r}.")


def geometry_bbox(shape, g):
    """Axis-aligned box (x, y, w, h) a drawing occupies.  Used for
    password-field refusal, erase-by-rectangle and hit testing."""
    if shape == "point":
        return (g["x"] - 10, g["y"] - 10, 20, 20)
    if shape == "badge":
        return (g["x"] - 14, g["y"] - 14, 28, 28)
    if shape in ("box", "highlight", "marker", "card", "label",
                  "text"):
        return (g["x"], g["y"], g["w"], g["h"])
    if shape == "circle":
        return (g["cx"] - g["r"], g["cy"] - g["r"],
                2 * g["r"], 2 * g["r"])
    if shape == "ellipse":
        return (g["cx"] - g["rx"], g["cy"] - g["ry"],
                2 * g["rx"], 2 * g["ry"])
    if shape in ("line", "arrow"):
        x, y = min(g["x1"], g["x2"]), min(g["y1"], g["y2"])
        return (x, y, abs(g["x2"] - g["x1"]) or 1,
                abs(g["y2"] - g["y1"]) or 1)
    if shape in ("stroke", "pen"):
        xs = [p[0] for p in g["points"]]
        ys = [p[1] for p in g["points"]]
        return (min(xs), min(ys), max(xs) - min(xs) or 1,
                max(ys) - min(ys) or 1)
    raise GuideError("unknown_shape", f"Unknown drawing shape: {shape!r}.")


def _rects_touch(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh \
        and by < ay + ah


def _shift_geometry(shape, g, dx, dy):
    g = dict(g)
    if shape in ("point", "badge", "box", "highlight", "marker",
                 "card", "label", "text"):
        g["x"] += dx
        g["y"] += dy
    elif shape in ("circle", "ellipse"):
        g["cx"] += dx
        g["cy"] += dy
    elif shape in ("line", "arrow"):
        g["x1"] += dx
        g["x2"] += dx
        g["y1"] += dy
        g["y2"] += dy
    elif shape in ("stroke", "pen"):
        g["points"] = [(x + dx, y + dy) for x, y in g["points"]]
    return g


def _path_length(points):
    return sum(math.hypot(b[0] - a[0], b[1] - a[1])
               for a, b in zip(points, points[1:]))


class Drawing:
    """One validated drawing.  ``anchor`` ties it to an element or
    window so it follows movement and disappears with its window;
    plain coordinates anchor to the screen."""

    def __init__(self, shape, geometry, text="", number=None,
                 colour=None, width=None, speed=None, keep=False,
                 icon=None, drawing_id=None, anchor=None,
                 created_at=0.0):
        self.shape = canonical_shape(shape)
        if self.shape in ("erase", "clear", "answer"):
            raise GuideError(
                "not_a_drawing",
                f"'{shape}' is a board command, not a drawing.")
        self.geometry = normalise_geometry(self.shape, geometry)
        self.id = str(drawing_id) if drawing_id else \
            uuid.uuid4().hex[:12]
        self.keep = bool(keep)
        self.colour = parse_colour(colour)
        self.width = parse_width(width)
        self.speed = parse_speed(speed)
        self.icon = parse_icon(icon)
        self.created_at = created_at
        self.anchor = self._check_anchor(anchor)
        self.number = None
        self.text = ""
        if self.shape == "badge":
            raw = number if number is not None else text
            try:
                value = int(raw)
            except (TypeError, ValueError):
                raise GuideError(
                    "bad_badge",
                    f"A step badge needs a number from {BADGE_MIN} "
                    f"to {BADGE_MAX}.")
            if not BADGE_MIN <= value <= BADGE_MAX:
                raise GuideError(
                    "bad_badge",
                    f"A step badge number must be {BADGE_MIN} to "
                    f"{BADGE_MAX} (got {value}).")
            self.number = value
            self.text = str(value)
        elif self.shape in TEXT_LIMITS:
            self.text = check_text_safe(
                text, TEXT_LIMITS[self.shape],
                f"A {self.shape} drawing")
            if not self.text.strip():
                raise GuideError(
                    "missing_text",
                    f"A {self.shape} drawing needs text.")
        elif text:
            self.text = check_text_safe(text, TEXT_LIMITS["label"])

    @staticmethod
    def _check_anchor(anchor):
        if not anchor:
            return {"type": "coords"}
        if not isinstance(anchor, dict):
            raise GuideError("bad_anchor", "Anchor must be an object.")
        kind = str(anchor.get("type") or "coords").lower()
        if kind == "coords":
            return {"type": "coords"}
        if kind in ("element", "window"):
            ref = anchor.get("element_id") if kind == "element" \
                else anchor.get("window_id")
            ref = ref if ref is not None else anchor.get("id")
            if ref is None or str(ref) == "":
                raise GuideError(
                    "bad_anchor",
                    f"A {kind} anchor needs the {kind} id.")
            return {"type": kind, "id": ref}
        raise GuideError(
            "bad_anchor",
            "Anchor type must be coords, element or window.")

    @property
    def bbox(self):
        return geometry_bbox(self.shape, self.geometry)

    def animation_seconds(self):
        """How long the draw-on animation runs.  Pen and stroke
        move at a readable pace along their path; other shapes get
        a short settle.  Speed scales both."""
        if self.shape in ("pen", "stroke"):
            seconds = _path_length(self.geometry["points"]) / 240.0
            seconds = max(0.25, min(seconds, 6.0))
        elif self.shape in ("line", "arrow"):
            g = self.geometry
            seconds = max(0.2, min(
                math.hypot(g["x2"] - g["x1"],
                           g["y2"] - g["y1"]) / 480.0, 2.0))
        else:
            seconds = 0.35
        return round(seconds / self.speed, 3)

    def aria_label(self):
        if self.shape == "badge":
            return f"Step {self.number}"
        if self.text:
            return self.text
        return f"{self.shape} guide drawing"

    def render(self, z=0):
        r, g, b, a = self.colour
        x, y, w, h = self.bbox
        geometry = dict(self.geometry)
        if "points" in geometry:
            geometry["points"] = [list(p) for p in geometry["points"]]
        return {
            "id": self.id, "shape": self.shape,
            "geometry": geometry, "bbox": [x, y, w, h],
            "text": self.text, "number": self.number,
            "colour": [r, g, b, a],
            "css_colour": f"rgba({r}, {g}, {b}, {a})",
            "width": self.width, "speed": self.speed,
            "animation_seconds": self.animation_seconds(),
            "keep": self.keep, "icon": self.icon,
            "anchor": dict(self.anchor), "z": z,
            "aria_label": self.aria_label(),
            "close_button": [x + w - 18, y - 9, 18, 18],
        }


def inert_answer_segments(markdown):
    """Flatten answer markdown to plain-text segments.  Markdown
    links keep their words and drop the address, autolinks stay
    visible as text, no segment is clickable, and raw HTML is
    stripped rather than rendered."""
    text = "" if markdown is None else str(markdown)
    text = _LINK_HTML.sub(lambda m: m.group(1), text)
    text = _LINK_MD.sub(
        lambda m: m.group(1) if m.group(1) else m.group(2), text)
    text = _TAG.sub("", text)
    # Autolinks stay visible as text; the segment type is what a
    # renderer keys clickability off, and it is always "text".
    return [{"type": "text", "text": text, "link": None}] \
        if text else []


class AnswerCard:
    """A markdown answer shown as a card.  Copy is always allowed;
    insert into the field the user was in is a user action the
    surface offers, never something the planner triggers."""

    def __init__(self, markdown, card_id=None, rect=None,
                 created_at=0.0):
        text = check_text_safe(markdown, ANSWER_LIMIT, "An answer")
        if not text.strip():
            raise GuideError("missing_text", "An answer needs text.")
        self.id = str(card_id) if card_id else uuid.uuid4().hex[:12]
        self.segments = inert_answer_segments(text)
        self.plain_text = "".join(s["text"] for s in self.segments)
        self.rect = None
        if rect is not None:
            g = normalise_geometry("card", rect)
            self.rect = (g["x"], g["y"], g["w"], g["h"])
        self.created_at = created_at
        self.dismissed = False

    def render(self):
        return {
            "id": self.id, "kind": "answer",
            "segments": [dict(s) for s in self.segments],
            "plain_text": self.plain_text,
            "rect": list(self.rect) if self.rect else None,
            "can_copy": True, "can_insert": True,
            "links_inert": True,
            "aria_label": "Answer: " + self.plain_text[:120],
        }


class GuideBoard:
    """The drawings on screen plus their limits.

    Limits are per turn, per rolling 10 seconds, kept drawings and
    total on screen.  Replacing a drawing by id counts against the
    rate limits but not the on-screen count.  A paused board
    refuses new drawings while erase and clear keep working, so
    the user can always tidy up.
    """

    def __init__(self, screen=None, max_per_turn=12,
                 max_per_10s=20, max_kept=8, max_on_screen=24,
                 clock=time.monotonic):
        self.screen = tuple(screen) if screen else None
        self.max_per_turn = max_per_turn
        self.max_per_10s = max_per_10s
        self.max_kept = max_kept
        self.max_on_screen = max_on_screen
        self._clock = clock
        self._drawings = {}
        self._order = []
        self._answers = {}
        self._password_rects = []
        self._turn_id = None
        self._turn_count = 0
        self._recent = []
        self.paused = False

    # -- state ----------------------------------------------------
    def set_password_rects(self, rects):
        """Current password-field rectangles, from perception.
        Only geometry is kept; values are never passed here."""
        cleaned = []
        for rect in rects or []:
            if isinstance(rect, dict):
                g = normalise_geometry("box", rect)
                cleaned.append((g["x"], g["y"], g["w"], g["h"]))
            else:
                x, y, w, h = rect
                cleaned.append((x, y, w, h))
        self._password_rects = cleaned
        # A field that just became a password field must not stay
        # covered by an older drawing.
        removed = [d.id for d in self._drawings.values()
                   if self._covers_password(d.bbox)]
        for drawing_id in removed:
            self.erase(drawing_id=drawing_id)
        return removed

    def begin_turn(self, turn_id=None):
        self._turn_id = turn_id
        self._turn_count = 0

    def set_paused(self, paused):
        self.paused = bool(paused)
        return self.paused

    @property
    def drawings(self):
        return [self._drawings[i] for i in self._order
                if i in self._drawings]

    @property
    def answers(self):
        return [a for a in self._answers.values() if not a.dismissed]

    def _covers_password(self, bbox):
        return any(_rects_touch(bbox, rect)
                   for rect in self._password_rects)

    def _check_limits(self, drawing, replacing, now):
        if self.paused:
            raise GuideError(
                "drawing_paused",
                "Drawing is paused. Resume guide mode to draw "
                "again; erase and clear still work.")
        if self._turn_count >= self.max_per_turn:
            raise GuideError(
                "drawing_limit",
                f"Drawing limit reached for this turn "
                f"({self.max_per_turn}).")
        self._recent = [t for t in self._recent if now - t < 10.0]
        if len(self._recent) >= self.max_per_10s:
            raise GuideError(
                "drawing_limit",
                f"Drawing limit reached: {self.max_per_10s} in "
                "10 seconds. Wait a moment.")
        if not replacing and len(self._drawings) >= self.max_on_screen:
            raise GuideError(
                "drawing_limit",
                f"At most {self.max_on_screen} drawings can be on "
                "screen. Erase some first.")
        kept = sum(1 for d in self._drawings.values()
                   if d.keep and d.id != drawing.id)
        if drawing.keep and kept >= self.max_kept:
            raise GuideError(
                "drawing_limit",
                f"At most {self.max_kept} kept drawings. Erase a "
                "kept drawing first.")

    def _check_placement(self, drawing):
        if self._covers_password(drawing.bbox):
            raise GuideError(
                "covers_password_field",
                "Guide drawings never cover a password field. "
                "Point beside it instead.")
        if self.screen:
            width, height = self.screen
            x, y, w, h = drawing.bbox
            if x < 0 or y < 0 or x + w > width or y + h > height:
                raise GuideError(
                    "off_screen",
                    "That drawing falls outside the screen.")

    # -- commands -------------------------------------------------
    def draw(self, shape, geometry=None, now=None, **options):
        now = self._clock() if now is None else now
        drawing = Drawing(shape, geometry or {},
                          created_at=now, **options)
        replacing = drawing.id in self._drawings
        self._check_limits(drawing, replacing, now)
        self._check_placement(drawing)
        if not replacing:
            self._order.append(drawing.id)
        self._drawings[drawing.id] = drawing
        self._turn_count += 1
        self._recent.append(now)
        return drawing

    def answer(self, markdown, rect=None, card_id=None, now=None):
        now = self._clock() if now is None else now
        card = AnswerCard(markdown, card_id=card_id, rect=rect,
                          created_at=now)
        if card.rect and self._covers_password(card.rect):
            raise GuideError(
                "covers_password_field",
                "An answer card must not cover a password field.")
        self._answers[card.id] = card
        return card

    def erase(self, drawing_id=None, rect=None):
        """Erase by id, or every drawing touching a rectangle.
        Returns the erased ids.  Unknown ids erase nothing."""
        if drawing_id is not None:
            if drawing_id in self._drawings:
                del self._drawings[drawing_id]
                self._order = [i for i in self._order
                               if i != drawing_id]
                return [drawing_id]
            if drawing_id in self._answers:
                self._answers[drawing_id].dismissed = True
                return [drawing_id]
            return []
        if rect is not None:
            if isinstance(rect, dict):
                g = normalise_geometry("box", rect)
                box = (g["x"], g["y"], g["w"], g["h"])
            else:
                box = tuple(rect)
            hit = [d.id for d in self.drawings
                   if _rects_touch(d.bbox, box)]
            for drawing_id in hit:
                self.erase(drawing_id=drawing_id)
            return hit
        raise GuideError("missing_geometry",
                         "Erase needs a drawing id or a rectangle.")

    def clear(self, only_transient=False):
        """Clear drawings.  With only_transient, kept drawings
        survive (that is what a single Esc and a turn change do);
        a plain clear removes everything, kept included."""
        removed = []
        for drawing in list(self.drawings):
            if only_transient and drawing.keep:
                continue
            removed.append(drawing.id)
            self.erase(drawing_id=drawing.id)
        if not only_transient:
            for card in self.answers:
                card.dismissed = True
                removed.append(card.id)
        return removed

    def apply(self, command, now=None):
        """One planner command dict.  Acting verbs are refused
        before anything is drawn."""
        if not isinstance(command, dict):
            raise GuideError("bad_command",
                             "A guide command must be an object.")
        verb = command.get("verb") or command.get("action")
        shape = command.get("shape") or command.get("type")
        if verb:
            ensure_guide_verb(verb)
        if shape is None and verb in ("erase", "clear", "answer"):
            shape = verb
        if shape is None:
            raise GuideError("bad_command",
                             "A guide command needs a shape.")
        kind = canonical_shape(shape)
        if kind == "erase":
            return {"erased": self.erase(
                drawing_id=command.get("id"),
                rect=command.get("rect"))}
        if kind == "clear":
            return {"cleared": self.clear(
                only_transient=bool(command.get("only_transient")))}
        if kind == "answer":
            card = self.answer(
                command.get("text") or command.get("markdown") or "",
                rect=command.get("rect"),
                card_id=command.get("id"), now=now)
            return {"answer": card.render()}
        geometry = dict(command.get("geometry") or {})
        for key in ("x", "y", "w", "h", "x1", "y1", "x2", "y2",
                    "cx", "cy", "r", "radius", "rx", "ry", "points",
                    "straight"):
            if key in command and key not in geometry:
                geometry[key] = command[key]
        drawing = self.draw(
            kind, geometry, now=now,
            text=command.get("text") or "",
            number=command.get("number"),
            colour=command.get("colour", command.get("color")),
            width=command.get("width"),
            speed=command.get("speed"),
            keep=bool(command.get("keep")),
            icon=command.get("icon"),
            drawing_id=command.get("id"),
            anchor=command.get("anchor"))
        return {"drawing": drawing.render(
            z=self._order.index(drawing.id))}

    # -- following the desktop ------------------------------------
    def update_anchors(self, positions):
        """Move anchored drawings with their element or window.
        ``positions`` maps (type, id) or plain id to a new rect;
        drawings shift by the rect's movement from their box."""
        moved = []
        for drawing in self.drawings:
            anchor = drawing.anchor
            if anchor["type"] == "coords":
                continue
            rect = positions.get((anchor["type"], anchor["id"]),
                                 positions.get(anchor["id"]))
            if rect is None:
                continue
            if isinstance(rect, dict):
                g = normalise_geometry("box", rect)
                rect = (g["x"], g["y"], g["w"], g["h"])
            x, y, _, _ = drawing.bbox
            dx, dy = rect[0] - x, rect[1] - y
            if dx or dy:
                candidate = _shift_geometry(
                    drawing.shape, drawing.geometry, dx, dy)
                if self._covers_password(geometry_bbox(
                        drawing.shape, candidate)):
                    # Following would cover a password field:
                    # drop the drawing rather than cover it.
                    self.erase(drawing_id=drawing.id)
                    continue
                drawing.geometry = candidate
                moved.append(drawing.id)
        return moved

    def on_window_event(self, window_id, event):
        """A closed or minimised window takes its drawings with
        it.  Restoring the window does not resurrect them."""
        if str(event).lower() not in ("closed", "close",
                                      "minimised", "minimized",
                                      "minimise", "minimize"):
            return []
        removed = [d.id for d in self.drawings
                   if d.anchor["type"] == "window"
                   and d.anchor["id"] == window_id]
        for drawing_id in removed:
            self.erase(drawing_id=drawing_id)
        return removed

    # -- user interaction -----------------------------------------
    def _topmost_at(self, x, y):
        for drawing in reversed(self.drawings):
            bx, by, bw, bh = drawing.bbox
            if bx <= x <= bx + bw and by <= y <= by + bh:
                return drawing
        return None

    def hover(self, x, y):
        drawing = self._topmost_at(x, y)
        if drawing is None:
            return None
        spec = drawing.render(z=self._order.index(drawing.id))
        return {"id": drawing.id, "show_close": True,
                "close_button": spec["close_button"],
                "aria_label": spec["aria_label"]}

    def click(self, x, y):
        """A user click dismisses the drawing under it, kept or
        not: keep protects against turn changes, not the user."""
        drawing = self._topmost_at(x, y)
        if drawing is None:
            return None
        self.erase(drawing_id=drawing.id)
        return drawing.id

    def right_click(self, x, y):
        drawing = self._topmost_at(x, y)
        if drawing is None:
            return None
        return {"id": drawing.id,
                "menu": [{"action": "erase", "label": "Erase"}]}

    def render_spec(self):
        return {
            "paused": self.paused,
            "drawings": [d.render(z=i)
                         for i, d in enumerate(self.drawings)],
            "answers": [a.render() for a in self.answers],
        }
