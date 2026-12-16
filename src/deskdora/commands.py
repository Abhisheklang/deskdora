"""The DeskDora command language: one command per line, parsed leniently,
checked against safety and risk before anything runs.

Grammar (options may appear as key=value after the verb):

    move 400 300                  hover is an alias
    click 400 300                 click left|right|middle, count=2
    doubleclick 400 300           rightclick, middleclick, tap too
    click element 3               also: click @3, press element 3,
                                  focus element 3, type into element 3 "hi"
    click element 3@12            element 3 from frame 12; a frame that
                                  is not current is refused as stale
    drag 100 100 to 400 300
    scroll down 3                 scroll up|left|right, 2 pages, half page
    scroll 0 -240                 pixel deltas on both axes
    type "hello"                  write is an alias
    key ctrl+shift+t              hotkey and press are aliases
    hold key shift                hold button left, release key shift,
                                  release button left, release all
    wait 1.5                      sleep is an alias, capped
    inspect 0 0 400 300           inspect element 3
    say "Done"                    spoken reply
    task add Book flights         task activate 2, task done 2
    note The user prefers aisle seats
    point 400 300 Save button     point element 3, point "the save icon"
    open Firefox                  open app Firefox, open folder ~/Docs
    copy region 0 0 400 300       screen region to the clipboard
    done Summary                  finish is an alias; fail and ask too
    space normalized              pixels | normalized | grid (0-1000)

Parsing is forgiving about presentation (bullets, numbering, backticks,
code fences, commas, smart quotes) and strict about meaning: unknown
verbs, bad coordinates, over-long text and stale elements are rejected
with a named error code and a recovery hint, never guessed at.  Every
command converts to a plan step (to_step) so the existing confirmation
gate and risk scoring judge it; a denied step stays denied.
"""
from __future__ import annotations

import re
import shlex
import time
from dataclasses import dataclass, field

from .risk import score_step
from .safety import app_denial_reason, is_denied_app, is_secure_role

MAX_TYPE_CHARS = 2000
MAX_SAY_CHARS = 500
MAX_NOTE_CHARS = 1000
MAX_LABEL_CHARS = 120
MAX_WAIT_SECONDS = 60.0
REPEAT_WINDOW_SECONDS = 15.0

COORDINATE_SPACES = ("pixels", "normalized", "grid")

ALIASES = {
    "doubleclick": "double_click",
    "double-click": "double_click",
    "rightclick": "right_click",
    "right-click": "right_click",
    "middleclick": "middle_click",
    "middle-click": "middle_click",
    "hover": "move",
    "tap": "click",
    "hotkey": "key",
    "sleep": "wait",
    "finish": "done",
    "write": "type",
    "launch": "open",
    "releaseall": "release_all",
    "question": "ask",
}

# Verb classes.  Mutating verbs change the desktop; show verbs draw or
# speak without acting; read-only verbs only look or record.
MUTATING_VERBS = {
    "click", "double_click", "right_click", "middle_click", "drag",
    "scroll", "type", "key", "hold_key", "hold_button", "open",
    "copy_region", "click_element", "press_element", "type_element",
}
SHOW_VERBS = {"point", "say"}
READ_ONLY_VERBS = {
    "move", "wait", "inspect", "done", "fail", "ask", "task_add",
    "task_activate", "task_done", "task_list", "note", "focus_element",
    "release_key", "release_button", "release_all", "space",
}

ERROR_HINTS = {
    "bad_command": "Rephrase as one command per line, for example "
                   "'click 400 300' or 'scroll down 3'.",
    "stale_target": "The screen changed since that element table. "
                    "Take a fresh observation and use its numbers.",
    "no_frame_mapping": "Coordinates cannot be mapped without a frame. "
                        "Observe the screen first, then retry.",
    "no_target_app": "No target app is bound. Open or focus the app "
                     "first, then retry.",
    "off_target_window": "That point is outside the target window. "
                         "Re-observe and aim inside the window.",
    "off_target_element": "That point misses the element it named. "
                          "Re-observe and use the element number.",
    "element_disabled": "The element is greyed out. Wait for it to "
                        "enable, or choose another control.",
    "element_not_found": "No element with that number in the current "
                         "table. Re-observe and use a listed number.",
    "out_of_bounds": "The point or region falls outside the screen. "
                     "Check the coordinate space and retry.",
    "denied_app": "DeskDora never operates a password manager or "
                  "secure prompt. Do that step yourself.",
    "secure_field": "DeskDora never reads or types into a password "
                    "field. Enter the password yourself.",
    "shell_denied": "That shell text is refused outright. Use the "
                    "app's own controls instead.",
    "confirmation_declined": "The user said no. Stop, or ask what "
                             "they would prefer instead.",
    "timeout": "The app did not respond in time. Re-observe before "
               "trying anything else.",
}


class CommandError(ValueError):
    """A rejected command line, with a stable code and recovery hint."""

    def __init__(self, code, message, line_no=0, raw=""):
        self.code = code
        self.hint = ERROR_HINTS.get(code, ERROR_HINTS["bad_command"])
        self.line_no = line_no
        self.raw = raw
        super().__init__(f"{code}: {message} Hint: {self.hint}")

    def to_dict(self):
        return {"code": self.code, "message": str(self),
                "hint": self.hint, "line_no": self.line_no,
                "raw": self.raw}


def recovery_hint(code):
    return ERROR_HINTS.get(code, ERROR_HINTS["bad_command"])


@dataclass
class Command:
    verb: str
    args: dict = field(default_factory=dict)
    raw: str = ""
    line_no: int = 0
    space: str = "pixels"
    source: str = "grammar"       # grammar | instant

    @property
    def category(self):
        if self.verb in MUTATING_VERBS:
            return "mutating"
        if self.verb in SHOW_VERBS:
            return "show"
        return "read_only"

    @property
    def is_mutating(self):
        return self.verb in MUTATING_VERBS

    def resolve_point(self, x, y, screen_size=None):
        """Convert a point from this command's coordinate space to
        screen pixels, with bounds validation."""
        return resolve_point(x, y, self.space, screen_size,
                             line_no=self.line_no, raw=self.raw)

    def to_step(self, screen_size=None, table=None):
        """The plan step this command would run, for the gate and the
        risk scorer.  Element references are checked against `table`
        when one is given: stale, disabled, secure and denied targets
        raise CommandError here, before any input is posted."""
        verb, args = self.verb, self.args
        step = {"action": verb, "space": self.space}
        element = None
        if "element" in args:
            step["element"] = args["element"]
            if args.get("frame") is not None:
                step["frame"] = args["frame"]
            if table is not None:
                element = table.resolve(args["element"],
                                        frame=args.get("frame"),
                                        line_no=self.line_no,
                                        raw=self.raw)
                step["target"] = {
                    "role": element.role,
                    "name_contains": element.name,
                    "label_contains": element.label,
                    "app_contains": element.app,
                }
                step["element_app"] = element.app
                step["x"], step["y"] = element.center
        if "x" in args and "y" in args:
            step["x"], step["y"] = self.resolve_point(
                args["x"], args["y"], screen_size)
        if verb == "drag":
            step["x1"], step["y1"] = self.resolve_point(
                args["x1"], args["y1"], screen_size)
            step["x2"], step["y2"] = self.resolve_point(
                args["x2"], args["y2"], screen_size)
            step["button"] = args.get("button", "left")
            step["duration"] = args.get("duration", 0.45)
        elif verb in ("click", "double_click", "right_click",
                      "middle_click"):
            button = args.get("button", "left")
            count = args.get("count", 1)
            step["button"] = button
            step["count"] = count
            if "element" in args:
                step["action"] = "click_element"
            elif "x" in args:
                step["action"] = {"left": "click_at",
                                  "right": "right_click_at",
                                  "middle": "middle_click_at"}[button]
                if count > 1 and button == "left":
                    step["action"] = "multi_click_at"
            else:
                step["action"] = "click_at"
                step["at_pointer"] = True
        elif verb == "scroll":
            step.update({k: args[k] for k in
                         ("dx", "dy", "direction", "amount", "unit")
                         if k in args})
        elif verb == "type":
            step["text"] = args.get("text", "")
            if "element" in args:
                step["action"] = "type_element"
        elif verb == "key":
            step["key"] = args.get("key", "")
        elif verb in ("hold_key", "release_key"):
            step["key"] = args.get("key", "")
        elif verb in ("hold_button", "release_button"):
            step["button"] = args.get("button", "left")
        elif verb == "wait":
            step["seconds"] = args.get("seconds", 0)
        elif verb in ("inspect", "copy_region"):
            if "w" in args:
                x, y = self.resolve_point(args["x"], args["y"],
                                          screen_size)
                x2, y2 = self.resolve_point(args["x"] + args["w"],
                                            args["y"] + args["h"],
                                            screen_size)
                step["region"] = {"x": x, "y": y,
                                  "w": x2 - x, "h": y2 - y}
                step["x"], step["y"] = x, y
        elif verb == "say":
            step["text"] = args.get("text", "")
        elif verb in ("done", "fail", "ask", "note", "task_add"):
            step["text"] = args.get("text", "")
        elif verb in ("task_activate", "task_done"):
            step["task"] = args.get("task")
        elif verb == "point":
            step["label"] = args.get("label", "")
            if args.get("instruction"):
                step["instruction"] = args["instruction"]
        elif verb == "open":
            name = args.get("name", "")
            reason = app_denial_reason(name)
            if reason:
                raise CommandError("denied_app", reason,
                                   line_no=self.line_no, raw=self.raw)
            step["name"] = name
            step["kind"] = args.get("kind", "app")
            step["command"] = name
        return step

    def assess(self, screen_size=None, table=None, context=""):
        """(step, RiskAssessment) for this command.  Instant commands go
        through exactly the same gate as model-written ones."""
        step = self.to_step(screen_size=screen_size, table=table)
        element = None
        if table is not None and "element" in self.args:
            element = table.elements[self.args["element"]]
        return step, score_step(step, element=element, context=context)


def resolve_point(x, y, space="pixels", screen_size=None,
                  line_no=0, raw=""):
    """Convert one point to screen pixels.

    pixels: as given.  normalized and grid: 0-1000 across the screen,
    with values at or below 1.0 read as fractions.  Without a screen
    size a normalized point cannot be mapped and is refused rather
    than guessed."""
    if space not in COORDINATE_SPACES:
        raise CommandError("bad_command",
                           f"unknown coordinate space {space!r}",
                           line_no=line_no, raw=raw)
    if space == "pixels":
        px, py = int(round(x)), int(round(y))
    else:
        if not screen_size:
            raise CommandError(
                "no_frame_mapping",
                "normalized coordinates need a screen size",
                line_no=line_no, raw=raw)
        width, height = screen_size
        fx = x if abs(x) <= 1.0 else x / 1000.0
        fy = y if abs(y) <= 1.0 else y / 1000.0
        px = int(round(fx * (width - 1)))
        py = int(round(fy * (height - 1)))
    if px < 0 or py < 0:
        raise CommandError("out_of_bounds",
                           f"point ({px}, {py}) is off the screen",
                           line_no=line_no, raw=raw)
    if screen_size:
        width, height = screen_size
        if px >= width or py >= height:
            raise CommandError(
                "out_of_bounds",
                f"point ({px}, {py}) is outside {width}x{height}",
                line_no=line_no, raw=raw)
    return px, py


@dataclass
class ElementTable:
    """A versioned, numbered element table tied to one frame.

    Numbers only mean something inside the frame that produced them.
    A reference carrying another frame number, or an element whose
    signature changed under the same number, is refused as stale
    instead of clicking whatever moved into its place."""
    elements: list
    frame_seq: int = 0
    version: int = 1
    taken_at: float = 0.0
    truncated: bool = False
    total: int = 0

    @classmethod
    def from_observation(cls, observation, frame_seq=0, limit=120):
        elements = list(getattr(observation, "elements", []) or [])
        return cls(elements=elements[:limit], frame_seq=int(frame_seq),
                   taken_at=getattr(observation, "taken_at", 0.0) or
                   time.time(),
                   truncated=len(elements) > limit,
                   total=len(elements))

    def resolve(self, idx, frame=None, expected_signature=None,
                line_no=0, raw=""):
        if frame is not None and int(frame) != self.frame_seq:
            raise CommandError(
                "stale_target",
                f"element {idx} is from frame {frame}, "
                f"the current frame is {self.frame_seq}",
                line_no=line_no, raw=raw)
        if not isinstance(idx, int) or idx < 0 \
                or idx >= len(self.elements):
            raise CommandError(
                "element_not_found",
                f"element {idx} is not in the current table",
                line_no=line_no, raw=raw)
        element = self.elements[idx]
        if expected_signature is not None \
                and element.signature() != tuple(expected_signature):
            raise CommandError(
                "stale_target",
                f"element {idx} changed since it was listed",
                line_no=line_no, raw=raw)
        if is_secure_role(element.role):
            raise CommandError("secure_field",
                               "that element is a password field",
                               line_no=line_no, raw=raw)
        if is_denied_app(element.app):
            raise CommandError("denied_app",
                               app_denial_reason(element.app) or
                               "that app is never operated",
                               line_no=line_no, raw=raw)
        if not getattr(element, "sensitive", True):
            raise CommandError(
                "element_disabled",
                f"element {idx} ({element.name or element.role}) "
                "is greyed out", line_no=line_no, raw=raw)
        return element

    def to_prompt(self, limit=None):
        """The table as planner text, with its version, frame and a
        truncation flag so the model knows when it sees a partial list."""
        elements = self.elements if limit is None \
            else self.elements[:limit]
        truncated = self.truncated or len(elements) < len(self.elements)
        lines = [f"Elements v{self.version} frame {self.frame_seq}"
                 + (" (truncated)" if truncated else "") + ":"]
        for el in elements:
            bits = f"[{el.idx}] {el.role}"
            if el.name:
                bits += f" '{el.name}'"
            if el.label:
                bits += f" (label: {el.label})"
            if el.editable:
                bits += " <editable>"
            if el.text and el.role == "text" \
                    and not is_denied_app(el.app):
                bits += f" = '{el.text[:40]}'"
            lines.append(bits)
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_SMART_QUOTES = {"“": '"', "”": '"', "‘": "'", "’": "'"}
_PREFIX_RE = re.compile(r"^\s*(?:[-*•>]|\d+[.)])\s+")
_ELEMENT_RE = re.compile(r"^(?:@|#|el)?(\d+)(?:@(\d+))?$", re.I)
_KEY_ALIASES = {
    "control": "ctrl", "command": "cmd", "meta": "cmd", "super": "cmd",
    "option": "alt", "esc": "escape", "return": "enter",
    "del": "delete", "pgup": "page_up", "pgdn": "page_down",
    "pageup": "page_up", "pagedown": "page_down",
}
_KNOWN_KEYS = {
    "enter", "escape", "tab", "space", "backspace", "delete", "home",
    "end", "left", "right", "up", "down", "page_up", "page_down",
    "ctrl", "alt", "shift", "cmd",
} | {f"f{i}" for i in range(1, 13)}


def normalize_key(combo, line_no=0, raw=""):
    parts = [p.strip().lower() for p in str(combo).split("+") if p.strip()]
    if not parts:
        raise CommandError("bad_command", "empty key combo",
                           line_no=line_no, raw=raw)
    normalized = []
    for part in parts:
        part = _KEY_ALIASES.get(part, part)
        if not re.fullmatch(r"[a-z0-9_]+", part):
            raise CommandError("bad_command",
                               f"bad key name {part!r}",
                               line_no=line_no, raw=raw)
        normalized.append(part)
    return "+".join(normalized)


def _clean_line(line):
    text = str(line or "")
    for smart, plain in _SMART_QUOTES.items():
        text = text.replace(smart, plain)
    text = text.strip().strip("`").strip()
    text = _PREFIX_RE.sub("", text)
    return text.rstrip(",;").strip()


def _unquote(text):
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _tokens(text, line_no, raw):
    try:
        return shlex.split(text.replace(",", " "))
    except ValueError:
        raise CommandError("bad_command", "unbalanced quotes",
                           line_no=line_no, raw=raw) from None


def _extract_options(tokens):
    args, rest = {}, []
    for token in tokens:
        match = re.fullmatch(r"(space|button|count|duration|unit)=(\S+)",
                             token, re.I)
        if match:
            args[match.group(1).lower()] = match.group(2)
        else:
            rest.append(token)
    return args, rest


def _number(token, line_no, raw):
    try:
        value = float(token)
    except (TypeError, ValueError):
        raise CommandError("bad_command",
                           f"expected a number, got {token!r}",
                           line_no=line_no, raw=raw) from None
    return int(value) if value == int(value) else value


def _point(tokens, index, line_no, raw):
    if index + 1 >= len(tokens):
        raise CommandError("bad_command", "expected an x y point",
                           line_no=line_no, raw=raw)
    return (_number(tokens[index], line_no, raw),
            _number(tokens[index + 1], line_no, raw), index + 2)


def _element_ref(tokens, index, line_no, raw):
    """Parse 'element 3', 'element 3@12', '@3' at tokens[index].
    Returns (args, next_index) or (None, index)."""
    if index >= len(tokens):
        return None, index
    token = tokens[index]
    if token.lower() in ("element", "el") and index + 1 < len(tokens):
        match = _ELEMENT_RE.fullmatch(tokens[index + 1])
        if match:
            args = {"element": int(match.group(1))}
            if match.group(2) is not None:
                args["frame"] = int(match.group(2))
            return args, index + 2
        raise CommandError("bad_command",
                           "expected an element number",
                           line_no=line_no, raw=raw)
    match = re.fullmatch(r"[@#](\d+)(?:@(\d+))?", token)
    if match:
        args = {"element": int(match.group(1))}
        if match.group(2) is not None:
            args["frame"] = int(match.group(2))
        return args, index + 1
    return None, index


def _check_text(text, cap, what, line_no, raw):
    if len(text) > cap:
        raise CommandError(
            "bad_command",
            f"{what} is {len(text)} chars, the cap is {cap}",
            line_no=line_no, raw=raw)
    return text


def parse_line(line, line_no=0, space="pixels"):
    """Parse one command line.  Blank lines, comments and code fences
    return None; a bad line raises CommandError with the reason."""
    raw = str(line or "")
    text = _clean_line(line)
    if not text or text.startswith("#") or text.startswith("```"):
        return None
    head, _, rest = text.partition(" ")
    verb_word = head.lower().strip(":")
    verb = ALIASES.get(verb_word, verb_word)
    rest = rest.strip()

    def bad(message):
        return CommandError("bad_command", message,
                            line_no=line_no, raw=raw)

    # Text-carrying verbs keep the rest of the line verbatim.
    if verb in ("say", "note", "done", "fail", "ask"):
        caps = {"say": MAX_SAY_CHARS, "note": MAX_NOTE_CHARS}
        value = _check_text(_unquote(rest), caps.get(verb, MAX_NOTE_CHARS),
                            verb, line_no, raw)
        return Command(verb, {"text": value}, raw, line_no, space)
    if verb == "task":
        sub, _, tail = rest.partition(" ")
        sub = sub.lower()
        if sub == "add":
            value = _check_text(_unquote(tail.strip()), MAX_NOTE_CHARS,
                                "task", line_no, raw)
            if not value:
                raise bad("task add needs a title")
            return Command("task_add", {"text": value}, raw, line_no, space)
        if sub in ("activate", "done"):
            tokens = _tokens(tail, line_no, raw)
            if not tokens or not tokens[0].isdigit():
                raise bad(f"task {sub} needs a task number")
            return Command(f"task_{sub}", {"task": int(tokens[0])},
                           raw, line_no, space)
        if sub in ("list", ""):
            return Command("task_list", {}, raw, line_no, space)
        raise bad(f"unknown task command {sub!r}")
    if verb == "open":
        kind = "app"
        body = rest
        first, _, tail = rest.partition(" ")
        if first.lower() in ("app", "folder", "file"):
            kind, body = first.lower(), tail.strip()
        name = _unquote(body)
        if not name:
            raise bad("open needs an app, folder or file name")
        if re.search(r"[;|&$`<>]", name):
            raise bad("open takes a plain name, not shell syntax")
        return Command("open", {"name": name, "kind": kind},
                       raw, line_no, space)
    if verb == "type":
        # type into element 3 "text" | type element 3 text | type text
        match = re.match(r"(?:into\s+)?(?:element|el)\s+(\d+)(?:@(\d+))?"
                         r"\s+(.*)$", rest, re.I | re.S)
        args = {}
        body = rest
        if match:
            args["element"] = int(match.group(1))
            if match.group(2) is not None:
                args["frame"] = int(match.group(2))
            body = match.group(3)
        value = _check_text(_unquote(body.strip()), MAX_TYPE_CHARS,
                            "typed text", line_no, raw)
        args["text"] = value
        return Command("type", args, raw, line_no, space)
    if verb == "point":
        tokens = _tokens(rest, line_no, raw)
        ref, nxt = _element_ref(tokens, 0, line_no, raw)
        if ref:
            label = _check_text(" ".join(tokens[nxt:]), MAX_LABEL_CHARS,
                                "label", line_no, raw)
            return Command("point", {**ref, "label": label},
                           raw, line_no, space)
        if len(tokens) >= 2 and _is_number(tokens[0]) \
                and _is_number(tokens[1]):
            x, y, nxt = _point(tokens, 0, line_no, raw)
            label = _check_text(" ".join(tokens[nxt:]), MAX_LABEL_CHARS,
                                "label", line_no, raw)
            return Command("point", {"x": x, "y": y, "label": label},
                           raw, line_no, space)
        instruction = _check_text(_unquote(rest), MAX_NOTE_CHARS,
                                  "point instruction", line_no, raw)
        if not instruction:
            raise bad("point needs coordinates, an element or an "
                      "instruction")
        return Command("point", {"instruction": instruction, "label": ""},
                       raw, line_no, space)

    tokens = _tokens(rest, line_no, raw)
    options, tokens = _extract_options(tokens)
    cmd_space = options.pop("space", space).lower()
    if cmd_space not in COORDINATE_SPACES:
        raise bad(f"unknown coordinate space {cmd_space!r}")
    args = {}

    if verb == "space":
        if not tokens or tokens[0].lower() not in COORDINATE_SPACES:
            raise bad("space needs pixels, normalized or grid")
        return Command("space", {"space": tokens[0].lower()},
                       raw, line_no, tokens[0].lower())
    if verb == "move":
        x, y, _ = _point(tokens, 0, line_no, raw)
        args = {"x": x, "y": y}
    elif verb in ("click", "double_click", "right_click", "middle_click"):
        button = {"double_click": "left", "right_click": "right",
                  "middle_click": "middle"}.get(verb, "left")
        count = 2 if verb == "double_click" else 1
        index = 0
        while index < len(tokens):
            token = tokens[index].lower()
            if token in ("left", "right", "middle"):
                button, index = token, index + 1
            elif token in ("double", "triple"):
                count = 2 if token == "double" else 3
                index += 1
            elif re.fullmatch(r"x[1-5]", token):
                count, index = int(token[1]), index + 1
            elif token == "at":
                index += 1
            else:
                break
        ref, nxt = _element_ref(tokens, index, line_no, raw)
        if ref:
            args.update(ref)
            index = nxt
        elif index < len(tokens):
            x, y, index = _point(tokens, index, line_no, raw)
            args.update({"x": x, "y": y})
        if "button" in options:
            button = options["button"].lower()
            if button not in ("left", "right", "middle"):
                raise bad(f"unknown mouse button {button!r}")
        if "count" in options:
            count = int(_number(options["count"], line_no, raw))
        if not 1 <= count <= 5:
            raise bad("click count must be between 1 and 5")
        args.update({"button": button, "count": count})
        verb = "click"
    elif verb in ("press", "focus"):
        ref, nxt = _element_ref(tokens, 0, line_no, raw)
        if ref:
            verb = "press_element" if verb == "press" else "focus_element"
            args.update(ref)
        elif verb == "press" and tokens:
            verb = "key"
            args["key"] = normalize_key(tokens[0], line_no, raw)
        else:
            raise bad(f"{verb} needs an element number")
    elif verb == "drag":
        x1, y1, index = _point(tokens, 0, line_no, raw)
        if index < len(tokens) and tokens[index].lower() == "to":
            index += 1
        x2, y2, index = _point(tokens, index, line_no, raw)
        args = {"x1": x1, "y1": y1, "x2": x2, "y2": y2,
                "button": options.get("button", "left").lower(),
                "duration": float(options.get("duration", 0.45))}
        if args["button"] not in ("left", "right", "middle"):
            raise bad(f"unknown mouse button {args['button']!r}")
    elif verb == "scroll":
        args = _parse_scroll(tokens, options, line_no, raw)
    elif verb == "key":
        if not tokens:
            raise bad("key needs a combo, for example ctrl+t")
        args["key"] = normalize_key(tokens[0], line_no, raw)
    elif verb in ("hold", "release"):
        args, verb = _parse_hold_release(verb, tokens, line_no, raw)
    elif verb == "release_all":
        args = {}
    elif verb == "wait":
        if not tokens:
            raise bad("wait needs a number of seconds")
        seconds = float(_number(tokens[0], line_no, raw))
        if seconds < 0 or seconds > MAX_WAIT_SECONDS:
            raise bad(f"wait must be between 0 and "
                      f"{int(MAX_WAIT_SECONDS)} seconds")
        args = {"seconds": seconds}
    elif verb in ("inspect", "copy"):
        index = 0
        if index < len(tokens) and tokens[index].lower() == "region":
            index += 1
        ref, nxt = _element_ref(tokens, index, line_no, raw)
        if ref and verb == "inspect":
            args.update(ref)
        else:
            if index + 3 >= len(tokens):
                raise bad(f"{verb} needs x y width height")
            x, y, index = _point(tokens, index, line_no, raw)
            w = _number(tokens[index], line_no, raw)
            h = _number(tokens[index + 1], line_no, raw)
            if w <= 0 or h <= 0:
                raise bad("region width and height must be positive")
            args = {"x": x, "y": y, "w": w, "h": h}
        if verb == "copy":
            verb = "copy_region"
    else:
        raise bad(f"unknown command {verb_word!r}")
    return Command(verb, args, raw, line_no, cmd_space)


def _is_number(token):
    try:
        float(token)
        return True
    except (TypeError, ValueError):
        return False


def _parse_scroll(tokens, options, line_no, raw):
    args = {"dx": 0, "dy": 0}
    index = 0
    direction = None
    if index < len(tokens) and tokens[index].lower() in (
            "up", "down", "left", "right"):
        direction = tokens[index].lower()
        index += 1
    amount, unit = None, options.get("unit", "notches").lower()
    if index < len(tokens) and tokens[index].lower() == "half" \
            and index + 1 < len(tokens) \
            and tokens[index + 1].lower().startswith("page"):
        amount, unit, index = 0.5, "pages", index + 2
    elif index < len(tokens) and _is_number(tokens[index]):
        first = _number(tokens[index], line_no, raw)
        index += 1
        if direction is None and index < len(tokens) \
                and _is_number(tokens[index]):
            # scroll dx dy, pixel deltas on both axes.
            args = {"dx": first,
                    "dy": _number(tokens[index], line_no, raw),
                    "unit": "pixels"}
            index += 1
            amount = None
        else:
            amount = first
            if index < len(tokens) and tokens[index].lower() in (
                    "page", "pages", "notch", "notches", "px", "pixels",
                    "lines"):
                unit = tokens[index].lower()
                index += 1
    if direction is not None:
        if amount is None:
            amount = 3
        args["direction"] = direction
        args["amount"] = amount
        args["unit"] = unit
        pixels = {"notches": 120, "notch": 120, "lines": 40,
                  "pages": 800, "page": 800, "px": 1,
                  "pixels": 1}.get(unit, 120)
        delta = int(round(amount * pixels))
        if direction == "down":
            args["dy"] = delta
        elif direction == "up":
            args["dy"] = -delta
        elif direction == "right":
            args["dx"] = delta
        else:
            args["dx"] = -delta
    if index < len(tokens) and tokens[index].lower() == "at":
        x, y, index = _point(tokens, index + 1, line_no, raw)
        args["x"], args["y"] = x, y
    if direction is None and not (args.get("dx") or args.get("dy")):
        raise CommandError(
            "bad_command",
            "scroll needs a direction or dx dy deltas",
            line_no=line_no, raw=raw)
    return args


def _parse_hold_release(verb, tokens, line_no, raw):
    if not tokens:
        raise CommandError("bad_command",
                           f"{verb} needs a key, a button or all",
                           line_no=line_no, raw=raw)
    head = tokens[0].lower()
    if verb == "release" and head == "all":
        return {}, "release_all"
    if head == "button":
        button = tokens[1].lower() if len(tokens) > 1 else "left"
        if button not in ("left", "right", "middle"):
            raise CommandError("bad_command",
                               f"unknown mouse button {button!r}",
                               line_no=line_no, raw=raw)
        args = {"button": button}
        rest = tokens[2:]
        if rest and rest[0].lower() == "at":
            x, y, _ = _point(rest, 1, line_no, raw)
            args["x"], args["y"] = x, y
        return args, f"{verb}_button"
    if head == "key":
        if len(tokens) < 2:
            raise CommandError("bad_command", f"{verb} key needs a key",
                               line_no=line_no, raw=raw)
        return {"key": normalize_key(tokens[1], line_no, raw)}, \
            f"{verb}_key"
    if head in ("left", "right", "middle"):
        return {"button": head}, f"{verb}_button"
    return {"key": normalize_key(tokens[0], line_no, raw)}, f"{verb}_key"


@dataclass
class ParseResult:
    command: object = None        # Command or None
    error: object = None          # CommandError or None
    line_no: int = 0
    raw: str = ""

    @property
    def ok(self):
        return self.error is None


@dataclass
class ParseBatch:
    commands: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    @property
    def ok(self):
        return not self.errors


class IncrementalParser:
    """Feed text as it streams in; complete lines parse immediately.

    Rejected lines come back as ParseResult errors with reasons, in
    order, and never stop the lines after them.  A `space` directive
    applies to the lines that follow it."""

    def __init__(self, space="pixels"):
        self.space = space
        self._buffer = ""
        self._line_no = 0
        self._in_fence = False

    def feed(self, chunk):
        self._buffer += str(chunk or "")
        results = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            result = self._line(line)
            if result is not None:
                results.append(result)
        return results

    def flush(self):
        if not self._buffer.strip():
            self._buffer = ""
            return []
        line, self._buffer = self._buffer, ""
        result = self._line(line)
        return [result] if result is not None else []

    def _line(self, line):
        self._line_no += 1
        if line.strip().startswith("```"):
            self._in_fence = not self._in_fence
            return None
        try:
            command = parse_line(line, line_no=self._line_no,
                                 space=self.space)
        except CommandError as exc:
            return ParseResult(error=exc, line_no=self._line_no, raw=line)
        if command is None:
            return None
        if command.verb == "space":
            self.space = command.args["space"]
        return ParseResult(command=command, line_no=self._line_no,
                           raw=line)


def parse_commands(text, space="pixels"):
    """Parse a whole block, collecting commands and rejected lines."""
    parser = IncrementalParser(space=space)
    results = parser.feed(str(text or "") + "\n") + parser.flush()
    batch = ParseBatch()
    for result in results:
        if result.ok:
            batch.commands.append(result.command)
        else:
            batch.errors.append(result.error)
    return batch


# ---------------------------------------------------------------------------
# Instant grammar: short spoken-style commands handled without a model
# call.  They produce the same Command objects and pass the same gate.
# ---------------------------------------------------------------------------

_SCROLL_WORDS = {"a bit": 2, "a little": 2, "a lot": 10, "lots": 10,
                 "more": 5, "": 3}


def _instant(verb, args, raw):
    return Command(verb, args, raw=raw, source="instant")


def parse_instant(text, last=None, last_at=None, now=None):
    """Match a short natural command, or return None when it needs the
    planner.  `last` and `last_at` enable 'again' and 'a little more'
    within REPEAT_WINDOW_SECONDS of the previous instant command."""
    raw = str(text or "").strip()
    lowered = re.sub(r"\s+", " ", raw.lower()).strip(" .!").strip()
    if not lowered:
        return None
    now = time.time() if now is None else now

    if lowered in ("again", "repeat", "do that again", "a little more",
                   "a bit more", "more", "same again"):
        if last is None or last_at is None \
                or now - last_at > REPEAT_WINDOW_SECONDS:
            return None
        args = dict(last.args)
        if lowered in ("a little more", "a bit more") \
                and last.verb == "scroll":
            args["dx"] = int(args.get("dx", 0) / 2) or args.get("dx", 0)
            args["dy"] = int(args.get("dy", 0) / 2) or args.get("dy", 0)
            if "amount" in args:
                args["amount"] = max(1, args["amount"] / 2)
        return Command(last.verb, args, raw=raw, space=last.space,
                       source="instant")

    match = re.fullmatch(
        r"scroll (up|down|left|right)(?:\s+(.*?))?", lowered)
    if match:
        direction, tail = match.group(1), (match.group(2) or "").strip()
        if tail in ("half a page", "half page"):
            amount, unit = 0.5, "pages"
        elif tail in ("a page", "one page", "page"):
            amount, unit = 1, "pages"
        elif re.fullmatch(r"\d+(?:\.\d+)?\s*(pages?|notches|lines)?",
                          tail or ""):
            parts = tail.split()
            amount = float(parts[0])
            unit = parts[1] if len(parts) > 1 else "notches"
        elif tail in _SCROLL_WORDS:
            amount, unit = _SCROLL_WORDS[tail], "notches"
        else:
            return None
        parsed = _parse_scroll([direction, str(amount), unit], {}, 0, raw)
        return _instant("scroll", parsed, raw)

    if lowered in ("next tab", "switch tab", "tab next"):
        return _instant("key", {"key": "ctrl+tab"}, raw)
    if lowered in ("previous tab", "prev tab", "last tab"):
        return _instant("key", {"key": "ctrl+shift+tab"}, raw)
    if lowered in ("zoom in", "zoom out"):
        key = "ctrl+plus" if lowered == "zoom in" else "ctrl+minus"
        return _instant("key", {"key": key}, raw)
    if lowered in ("go back", "back"):
        return _instant("key", {"key": "alt+left"}, raw)
    if lowered in ("go forward", "forward"):
        return _instant("key", {"key": "alt+right"}, raw)

    match = re.fullmatch(r"(double click|right click|middle click|"
                         r"click)(?: here)?", lowered)
    if match:
        button = {"double click": "left", "right click": "right",
                  "middle click": "middle", "click": "left"}[match.group(1)]
        count = 2 if match.group(1) == "double click" else 1
        return _instant("click", {"button": button, "count": count}, raw)

    match = re.match(r"(?:open|launch|start)\s+(.+)$", raw, re.I)
    if match:
        name = match.group(1).strip(" .!")
        if name and not re.search(r"[;|&$`<>]", name):
            return _instant("open", {"name": name, "kind": "app"}, raw)
        return None

    match = re.match(r"type\s+(.+)$", raw, re.I | re.S)
    if match:
        value = _unquote(match.group(1).strip())
        if len(value) <= MAX_TYPE_CHARS:
            return _instant("type", {"text": value}, raw)
        return None

    match = re.fullmatch(r"press\s+(.+)", lowered)
    if match:
        words = match.group(1).replace("-", " ").split()
        parts = [_KEY_ALIASES.get(w, w) for w in words]
        if parts and all(p in _KNOWN_KEYS or len(p) == 1 for p in parts):
            return _instant("key", {"key": "+".join(parts)}, raw)
        return None
    return None
