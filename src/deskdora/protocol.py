"""Versioned wire protocol between DeskDora and its clients.

One envelope shape for every event, a declared schema per event type,
and strict validation: unknown fields are rejected, never ignored.
That is deliberate. A client that sends a field this build does not
know is speaking a different protocol version, and quietly dropping
the field would let the two sides disagree about what was asked.

This module also owns the pieces that travel with the protocol: the
numbered element table tied to a frame, the command-line grammar MCP
clients use to act, the per-action timing breakdown, and the TOML
config file rules (keys are named environment variables, never stored
values).

Standard library only, like the rest of the install.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import struct
import time

PROTOCOL_VERSION = "1.0"
SUPPORTED_VERSIONS = ("1.0",)


class ProtocolError(ValueError):
    """A message, command or config that breaks the protocol."""


class StaleTargetError(ProtocolError):
    """An element number from an old table or frame was used."""

    code = "stale_target"


# ---------------------------------------------------------------------------
# Event schemas
# ---------------------------------------------------------------------------
# Each event type declares its payload fields. A field spec is either a
# type name ("string", "integer", "number", "boolean", "object",
# "array", "any") or (type name, required). Anything not declared is
# rejected by validate_message.

def _f(kind, required=False):
    return (kind, required)


EVENT_SCHEMAS = {
    "session.create": {
        "mode": _f("string", True), "displays": _f("array"),
        "capabilities": _f("array"), "platform": _f("string"),
        "app": _f("object"), "private": _f("boolean"),
    },
    "session.created": {
        "session_id": _f("string", True), "mode": _f("string", True),
        "capabilities": _f("array"), "platform": _f("string"),
    },
    "input.text": {
        "text": _f("string", True), "append": _f("boolean"),
        "replay": _f("boolean"),
    },
    "audio.end": {"utterance_id": _f("string")},
    "command.results": {
        "results": _f("array", True), "observed_via": _f("string"),
        "frame_seq": _f("integer"),
    },
    "input.nack": {
        "reason": _f("string", True), "code": _f("string"),
        "released": _f("array"), "recovery": _f("string"),
    },
    "task.activate": {"task_id": _f("string", True),
                      "title": _f("string")},
    "task.dismiss": {"task_id": _f("string", True)},
    "task.finish": {"task_id": _f("string", True),
                    "status": _f("string"), "summary": _f("string")},
    "task.updated": {"tasks": _f("array", True)},
    "confirm.request": {
        "confirmation_id": _f("string", True),
        "description": _f("string", True),
        "countdown_s": _f("number"), "risk": _f("string"),
        "target": _f("string"),
    },
    "confirm.reply": {
        "confirmation_id": _f("string", True),
        "approved": _f("boolean", True), "via": _f("string"),
    },
    "client.state": {
        "held_input": _f("array"), "pointer": _f("object"),
        "frontmost_app": _f("string"), "focus": _f("string"),
        "mode": _f("string"),
    },
    "frame.metadata": {
        "seq": _f("integer", True), "width": _f("integer", True),
        "height": _f("integer", True), "changed": _f("boolean"),
        "heartbeat": _f("boolean"), "changed_rect": _f("object"),
        "app": _f("string"), "captured_at": _f("number"),
    },
    "live.start": {"provider": _f("string"), "mode": _f("string")},
    "live.stop": {"reason": _f("string")},
    "live.state": {"state": _f("string", True),
                   "provider": _f("string")},
    "live.transcript": {"text": _f("string", True),
                        "final": _f("boolean"),
                        "speaker": _f("string")},
    "live.activity": {"activity": _f("string", True),
                      "detail": _f("string")},
    "accessibility.query": {"app": _f("string"),
                            "frame_seq": _f("integer")},
    "accessibility.result": {"elements": _f("array", True),
                             "table_version": _f("integer", True),
                             "frame_seq": _f("integer"),
                             "truncated": _f("boolean")},
    "accessibility.elements": {"elements": _f("array", True),
                               "table_version": _f("integer", True),
                               "frame_seq": _f("integer"),
                               "truncated": _f("boolean")},
    "memory.set": {"key": _f("string", True), "value": _f("any", True),
                   "private": _f("boolean")},
    "answer.insert": {"text": _f("string", True)},
    "draw": {"shape": _f("string", True), "id": _f("string"),
             "points": _f("array"), "label": _f("string"),
             "colour": _f("string"), "keep": _f("boolean"),
             "element": _f("integer")},
    "draw.cleared": {"ids": _f("array")},
    "draw.dismissed": {"id": _f("string", True)},
    "draw.moved": {"id": _f("string", True),
                   "points": _f("array", True)},
    "draw.paused": {"reason": _f("string")},
    "draw.resumed": {},
    "ink.draw": {"points": _f("array", True),
                 "colour": _f("string"), "width": _f("number")},
    "say": {"text": _f("string", True), "voice": _f("string")},
    "safety.started": {"confirmation_id": _f("string"),
                       "description": _f("string")},
    "safety.finished": {"confirmation_id": _f("string"),
                        "verdict": _f("string", True)},
    "clock.report": {"action": _f("string", True),
                     "phases_ms": _f("object", True),
                     "total_ms": _f("number")},
    "computer.label_updated": {"label": _f("string", True)},
    "computer.commands": {"commands": _f("array", True),
                          "frame_seq": _f("integer"),
                          "table_version": _f("integer")},
    "error": {"code": _f("string", True),
              "message": _f("string", True),
              "recovery": _f("string")},
}

ENVELOPE_FIELDS = {"protocol", "type", "id", "ts", "payload"}

_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float))
    and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "any": lambda v: True,
}


def _major(version):
    return str(version).split(".")[0]


def validate_message(message):
    """Validate one envelope dict. Returns a normalised copy.

    Rejects unknown envelope fields, unknown payload fields, unknown
    event types, missing required fields, wrong field types and a
    protocol major version this build does not speak.
    """
    if not isinstance(message, dict):
        raise ProtocolError("message must be an object")
    unknown = set(message) - ENVELOPE_FIELDS
    if unknown:
        raise ProtocolError(
            f"unknown envelope field(s): {', '.join(sorted(unknown))}")
    version = message.get("protocol")
    if version is None:
        raise ProtocolError("missing protocol version")
    if _major(version) != _major(PROTOCOL_VERSION):
        raise ProtocolError(
            f"unsupported protocol version {version!r}; "
            f"this build speaks {PROTOCOL_VERSION}")
    kind = message.get("type")
    if kind not in EVENT_SCHEMAS:
        raise ProtocolError(f"unknown event type: {kind!r}")
    payload = message.get("payload", {})
    if not isinstance(payload, dict):
        raise ProtocolError("payload must be an object")
    schema = EVENT_SCHEMAS[kind]
    unknown = set(payload) - set(schema)
    if unknown:
        raise ProtocolError(
            f"unknown field(s) for {kind}: "
            f"{', '.join(sorted(unknown))}")
    for name, (ftype, required) in schema.items():
        if name not in payload:
            if required:
                raise ProtocolError(f"{kind} requires field {name!r}")
            continue
        if not _TYPE_CHECKS[ftype](payload[name]):
            raise ProtocolError(
                f"{kind} field {name!r} must be {ftype}")
    if "id" in message and not isinstance(message["id"], (str, int)):
        raise ProtocolError("id must be a string or integer")
    if "ts" in message and not _TYPE_CHECKS["number"](message["ts"]):
        raise ProtocolError("ts must be a number")
    out = {"protocol": PROTOCOL_VERSION, "type": kind,
           "payload": dict(payload)}
    if "id" in message:
        out["id"] = message["id"]
    out["ts"] = message.get("ts", time.time())
    return out


def make_message(kind, payload=None, msg_id=None, ts=None):
    message = {"protocol": PROTOCOL_VERSION, "type": kind,
               "payload": payload or {}}
    if msg_id is not None:
        message["id"] = msg_id
    if ts is not None:
        message["ts"] = ts
    return validate_message(message)


def encode_message(message):
    return json.dumps(validate_message(message),
                      separators=(",", ":")) + "\n"


def decode_message(line):
    try:
        raw = json.loads(line)
    except (ValueError, TypeError) as exc:
        raise ProtocolError(f"not valid JSON: {exc}")
    return validate_message(raw)


def json_schema():
    """The wire protocol as JSON Schema, one definition per event."""
    defs = {}
    for kind, schema in sorted(EVENT_SCHEMAS.items()):
        props = {}
        required = []
        for name, (ftype, req) in schema.items():
            props[name] = {} if ftype == "any" else {"type": ftype}
            if req:
                required.append(name)
        defs[kind] = {"type": "object", "additionalProperties": False,
                      "properties": props, "required": required}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "DeskDora wire protocol",
        "version": PROTOCOL_VERSION,
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "protocol": {"const": PROTOCOL_VERSION},
            "type": {"enum": sorted(EVENT_SCHEMAS)},
            "id": {"type": ["string", "integer"]},
            "ts": {"type": "number"},
            "payload": {"type": "object"},
        },
        "required": ["protocol", "type", "payload"],
        "$defs": defs,
    }


# One valid example payload per event type. Conformance checks run
# over these, so an example that stops validating fails loudly.
EXAMPLES = {
    "session.create": {"mode": "guide", "platform": "linux",
                       "capabilities": ["draw", "capture"],
                       "displays": [{"id": 0, "width": 1920,
                                     "height": 1080}]},
    "session.created": {"session_id": "s1", "mode": "guide"},
    "input.text": {"text": "open the report", "append": False,
                   "replay": False},
    "audio.end": {"utterance_id": "u1"},
    "command.results": {"results": [{"ok": True}],
                        "observed_via": "accessibility",
                        "frame_seq": 12},
    "input.nack": {"reason": "element table is stale",
                   "code": "stale_target", "released": ["shift"],
                   "recovery": "observe again, then retry"},
    "task.activate": {"task_id": "t1", "title": "Fill the form"},
    "task.dismiss": {"task_id": "t1"},
    "task.finish": {"task_id": "t1", "status": "done",
                    "summary": "Form submitted"},
    "task.updated": {"tasks": [{"id": "t1", "state": "active"}]},
    "confirm.request": {"confirmation_id": "c1",
                        "description": "Click Send",
                        "countdown_s": 30, "target": "Send"},
    "confirm.reply": {"confirmation_id": "c1", "approved": False,
                      "via": "ui"},
    "client.state": {"held_input": [], "frontmost_app": "Files",
                     "mode": "guide",
                     "pointer": {"x": 10, "y": 20}},
    "frame.metadata": {"seq": 12, "width": 1280, "height": 720,
                       "changed": True, "heartbeat": False},
    "live.start": {"provider": "gemini", "mode": "guide"},
    "live.stop": {"reason": "user stopped"},
    "live.state": {"state": "listening"},
    "live.transcript": {"text": "scroll down", "final": True,
                        "speaker": "user"},
    "live.activity": {"activity": "thinking"},
    "accessibility.query": {"frame_seq": 12},
    "accessibility.result": {"elements": [], "table_version": 3,
                             "frame_seq": 12, "truncated": False},
    "accessibility.elements": {"elements": [], "table_version": 3},
    "memory.set": {"key": "reports folder", "value": "~/reports",
                   "private": True},
    "answer.insert": {"text": "The total is 42."},
    "draw": {"shape": "box", "id": "d1",
             "points": [[10, 10], [110, 60]], "label": "here"},
    "draw.cleared": {"ids": ["d1"]},
    "draw.dismissed": {"id": "d1"},
    "draw.moved": {"id": "d1", "points": [[20, 20], [120, 70]]},
    "draw.paused": {"reason": "window moved"},
    "draw.resumed": {},
    "ink.draw": {"points": [[1, 2], [3, 4]], "width": 3},
    "say": {"text": "Done."},
    "safety.started": {"confirmation_id": "c1",
                       "description": "Click Send"},
    "safety.finished": {"confirmation_id": "c1",
                        "verdict": "denied"},
    "clock.report": {"action": "click",
                     "phases_ms": {"see": 40, "think": 900,
                                   "act": 12},
                     "total_ms": 952},
    "computer.label_updated": {"label": "Work laptop"},
    "computer.commands": {"commands": ["click 100 200"],
                          "frame_seq": 12, "table_version": 3},
    "error": {"code": "no_frame_mapping",
              "message": "no frame for that sequence",
              "recovery": "observe again"},
}


def run_conformance(messages=None):
    """Validate the built-in examples, or a supplied message list.

    Returns {"ok": bool, "checked": n, "failures": [str]}. Other
    implementations run this against their own output to prove they
    speak the same protocol.
    """
    if messages is None:
        messages = [make_message(kind, payload)
                    for kind, payload in sorted(EXAMPLES.items())]
    failures = []
    for message in messages:
        try:
            validate_message(message)
        except ProtocolError as exc:
            failures.append(str(exc))
    missing = set(EVENT_SCHEMAS) - set(EXAMPLES)
    if missing:
        failures.append(
            f"no example for: {', '.join(sorted(missing))}")
    return {"ok": not failures, "checked": len(messages),
            "failures": failures}


# ---------------------------------------------------------------------------
# Binary media header (screen frames, audio in, voice out)
# ---------------------------------------------------------------------------

MEDIA_KINDS = {"screen": 1, "audio_in": 2, "voice_out": 3}
_MEDIA_MAGIC = b"DDM1"
_MEDIA_STRUCT = struct.Struct(">4sBQqI")  # magic, kind, seq, ts_ms, len


def pack_media(kind, seq, payload, ts=None):
    if kind not in MEDIA_KINDS:
        raise ProtocolError(f"unknown media kind: {kind!r}")
    ts_ms = int((ts if ts is not None else time.time()) * 1000)
    header = _MEDIA_STRUCT.pack(_MEDIA_MAGIC, MEDIA_KINDS[kind],
                                 int(seq), ts_ms, len(payload))
    return header + payload


def unpack_media(blob):
    if len(blob) < _MEDIA_STRUCT.size:
        raise ProtocolError("media packet too short for its header")
    magic, kind_code, seq, ts_ms, length = _MEDIA_STRUCT.unpack(
        blob[:_MEDIA_STRUCT.size])
    if magic != _MEDIA_MAGIC:
        raise ProtocolError("bad media magic")
    kinds = {v: k for k, v in MEDIA_KINDS.items()}
    if kind_code not in kinds:
        raise ProtocolError(f"unknown media kind code {kind_code}")
    payload = blob[_MEDIA_STRUCT.size:]
    if len(payload) != length:
        raise ProtocolError(
            f"media length mismatch: header says {length}, "
            f"packet carries {len(payload)}")
    return {"kind": kinds[kind_code], "seq": seq,
            "ts": ts_ms / 1000.0, "payload": payload}


# ---------------------------------------------------------------------------
# Element table: numbered elements tied to one frame
# ---------------------------------------------------------------------------

SECURE_ROLES = {"password text", "password", "secure text field"}


class ElementTable:
    """A numbered element list bound to a frame sequence.

    Numbers only mean anything inside one table version. Acting on a
    number from an older version, or against a newer frame, is a
    stale target and is refused with a recovery hint instead of
    clicking whatever now sits at that number. Password and secure
    fields are never listed at all, and no element text is carried
    for them.
    """

    _next_version = 0

    def __init__(self, elements, frame_seq=None, limit=200,
                 version=None, ttl_seconds=120):
        if version is None:
            ElementTable._next_version += 1
            version = ElementTable._next_version
        self.version = int(version)
        self.frame_seq = frame_seq
        self.created_at = time.time()
        self.ttl_seconds = float(ttl_seconds)
        self.limit = int(limit)
        self.redacted = 0
        kept = []
        for el in elements or []:
            row = self._row(el)
            if row is None:
                self.redacted += 1
                continue
            kept.append(row)
        self.truncated = len(kept) > self.limit
        self.elements = kept[:self.limit]
        for number, row in enumerate(self.elements, start=1):
            row["number"] = number

    @staticmethod
    def _row(el):
        if isinstance(el, dict):
            get = el.get
        else:
            get = lambda name, default=None: getattr(el, name, default)  # noqa: E731
        from .safety import is_denied_app, is_secure_role
        role = str(get("role", "") or "")
        if is_secure_role(role) or get("secure"):
            return None
        # Denied-app rows never enter the table, whoever supplied
        # them: a backend or client dict cannot smuggle vault
        # item names through this choke point.
        if is_denied_app(str(get("app", "") or "")) or \
                is_denied_app(str(get("window", "") or "")):
            return None
        row = {
            "role": role,
            "name": str(get("name", "") or ""),
            "label": str(get("label", "") or ""),
            "app": str(get("app", "") or ""),
            "window": str(get("window", "") or ""),
            "x": int(get("x", 0) or 0), "y": int(get("y", 0) or 0),
            "w": int(get("w", 0) or 0), "h": int(get("h", 0) or 0),
            "editable": bool(get("editable", False)),
            "enabled": bool(get("sensitive", get("enabled", True))),
        }
        # Element text is content, not identity. It is not
        # carried in the table at all.
        return row

    def resolve(self, number, table_version=None, frame_seq=None,
                mutating=True):
        """The element for a number, or StaleTargetError.
        Mutating refs must prove freshness: table version and
        frame (when the table has one) are required, and the
        table expires."""
        if time.time() - self.created_at > self.ttl_seconds:
            raise StaleTargetError(
                "element table expired; observe again and use "
                "the new numbers.")
        if mutating and table_version is None:
            raise StaleTargetError(
                "mutating element refs need the table_version "
                "from observe; stale numbers are refused.")
        if mutating and self.frame_seq is not None and \
                frame_seq is None:
            raise StaleTargetError(
                "mutating element refs need the frame_seq from "
                "observe; stale numbers are refused.")
        if table_version is not None \
                and int(table_version) != self.version:
            raise StaleTargetError(
                f"element table version {table_version} is stale; "
                f"current version is {self.version}. Observe again "
                "and use the new numbers.")
        if frame_seq is not None and self.frame_seq is not None \
                and int(frame_seq) != int(self.frame_seq):
            raise StaleTargetError(
                f"elements belong to frame {self.frame_seq}, not "
                f"frame {frame_seq}. Observe again.")
        if not isinstance(number, int) or isinstance(number, bool) \
                or not 1 <= number <= len(self.elements):
            raise StaleTargetError(
                f"no element number {number!r} in table version "
                f"{self.version} ({len(self.elements)} elements). "
                "Observe again.")
        row = self.elements[number - 1]
        if not row["enabled"]:
            raise ProtocolError(
                f"element {number} ({row['name'] or row['role']}) "
                "is disabled and cannot be acted on.")
        return dict(row)

    def to_payload(self):
        return {"elements": [dict(e) for e in self.elements],
                "table_version": self.version,
                "frame_seq": self.frame_seq,
                "truncated": self.truncated,
                "redacted": self.redacted}

    @classmethod
    def from_payload(cls, payload):
        allowed = {"elements", "table_version", "frame_seq",
                   "truncated", "redacted"}
        unknown = set(payload) - allowed
        if unknown:
            raise ProtocolError(
                f"unknown element table field(s): "
                f"{', '.join(sorted(unknown))}")
        table = cls(payload.get("elements") or [],
                    frame_seq=payload.get("frame_seq"),
                    limit=max(1, len(payload.get("elements") or [])),
                    version=payload.get("table_version"))
        table.truncated = bool(payload.get("truncated"))
        table.redacted = int(payload.get("redacted") or 0)
        return table

    def summary(self):
        lines = [f"elements v{self.version} frame={self.frame_seq}"
                 + (" (truncated)" if self.truncated else "")]
        for row in self.elements:
            bits = f"[{row['number']}] {row['role']}"
            if row["name"]:
                bits += f" '{row['name']}'"
            if row["label"]:
                bits += f" (label: {row['label']})"
            if not row["enabled"]:
                bits += " <disabled>"
            lines.append(bits)
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Command lines (the raw grammar MCP act accepts)
# ---------------------------------------------------------------------------

# verb -> (kind, min args, max args). kind is mutating (changes the
# desktop), show (draws or speaks, changes nothing) or guide (both
# show and read-only verbs are allowed in guide mode).
_COMMANDS = {
    "click": ("mutating", 2, 4), "double_click": ("mutating", 2, 2),
    "right_click": ("mutating", 2, 2), "move": ("mutating", 2, 2),
    "drag": ("mutating", 4, 4), "scroll": ("mutating", 2, 4),
    "type": ("mutating", 1, 1), "press": ("mutating", 1, 1),
    "hold_key": ("mutating", 1, 1), "release_key": ("mutating", 1, 1),
    "hold_button": ("mutating", 1, 1),
    "release_button": ("mutating", 1, 1),
    "release_all": ("mutating", 0, 0), "wait": ("show", 1, 1),
    "point": ("show", 2, 3), "point_element": ("show", 1, 2),
    "click_element": ("mutating", 1, 1),
    "press_element": ("mutating", 1, 1),
    "type_element": ("mutating", 2, 2),
    "focus_element": ("mutating", 1, 1),
    "open": ("mutating", 1, 1), "inspect": ("show", 4, 4),
    "say": ("show", 1, 1), "done": ("show", 0, 1),
    "task_add": ("show", 1, 1), "task_activate": ("show", 1, 1),
    "task_done": ("show", 1, 1), "note": ("show", 1, 1),
}
_ALIASES = {"doubleclick": "double_click", "rightclick": "right_click",
            "hover": "move", "hotkey": "press", "sleep": "wait",
            "finish": "done", "write": "type"}
_COORD_VERBS = {"click", "double_click", "right_click", "move",
                "point"}
_ELEMENT_VERBS = {"click_element", "press_element", "type_element",
                  "focus_element", "point_element"}


def _clean_line(line):
    text = str(line).strip()
    text = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", text)
    text = text.strip("`").strip()
    text = text.replace("“", '"').replace("”", '"') \
        .replace("‘", "'").replace("’", "'")
    return text.strip()


def parse_command_line(line, screen=None):
    """Parse and validate one raw command line.

    Returns {"verb", "kind", "args", ...} with coordinates checked
    against the screen size when one is given. Bad lines raise
    ProtocolError with a recovery hint; nothing is guessed.
    """
    text = _clean_line(line)
    if not text:
        raise ProtocolError("empty command line")
    # Free-text verbs keep the rest of the line as one argument.
    head, _, rest = text.partition(" ")
    verb = _ALIASES.get(head.lower(), head.lower())
    if verb not in _COMMANDS:
        raise ProtocolError(
            f"unknown command {head!r}. Known commands: "
            + ", ".join(sorted(_COMMANDS)))
    kind, lo, hi = _COMMANDS[verb]
    if verb in ("type", "say", "done", "note", "open", "task_add",
                "task_activate", "task_done"):
        args = [rest.strip().strip('"')] if rest.strip() else []
    elif verb == "type_element":
        parts = rest.split(None, 1)
        args = [parts[0], parts[1].strip().strip('"')] \
            if len(parts) == 2 else parts
    else:
        try:
            args = shlex.split(text)[1:]
        except ValueError as exc:
            raise ProtocolError(f"cannot parse {line!r}: {exc}")
    if not lo <= len(args) <= hi:
        raise ProtocolError(
            f"{verb} takes {lo}" + (f" to {hi}" if hi != lo else "")
            + f" argument(s), got {len(args)}. Example: "
            + _command_example(verb))
    out = {"verb": verb, "kind": kind, "args": args, "raw": text}
    if verb in _COORD_VERBS or verb == "drag" or verb == "inspect":
        nums = []
        count = 4 if verb in ("drag", "inspect") else 2
        for value in args[:count]:
            try:
                nums.append(int(float(value)))
            except ValueError:
                raise ProtocolError(
                    f"{verb} coordinates must be numbers, "
                    f"got {value!r}")
        out["coords"] = nums
        if screen:
            width, height = screen
            points = [(nums[0], nums[1])]
            if verb == "drag":
                points.append((nums[2], nums[3]))
            for x, y in points:
                if not (0 <= x < width and 0 <= y < height):
                    raise ProtocolError(
                        f"point {x},{y} is outside the "
                        f"{width}x{height} screen")
            if verb == "inspect" and (nums[2] <= 0 or nums[3] <= 0
                                      or nums[0] + nums[2] > width
                                      or nums[1] + nums[3] > height):
                raise ProtocolError(
                    "inspect rectangle must sit inside the screen")
    if verb in _ELEMENT_VERBS:
        try:
            out["element"] = int(args[0])
        except ValueError:
            raise ProtocolError(
                f"{verb} needs an element number, got {args[0]!r}")
    if verb == "wait":
        try:
            seconds = float(args[0])
        except ValueError:
            raise ProtocolError("wait needs a number of seconds")
        if not 0 <= seconds <= 60:
            raise ProtocolError("wait is capped at 60 seconds")
        out["seconds"] = seconds
    if verb == "type" and len(args[0]) > 4000:
        raise ProtocolError("type text is capped at 4000 characters")
    if verb == "click" and len(args) > 2:
        button = args[2].lower()
        if button not in ("left", "right", "middle"):
            raise ProtocolError(
                "click button must be left, right or middle")
        out["button"] = button
        if len(args) > 3:
            try:
                out["count"] = int(args[3])
            except ValueError:
                raise ProtocolError("click count must be a number")
            if not 1 <= out["count"] <= 3:
                raise ProtocolError("click count is capped at 3")
    return out


def _command_example(verb):
    return {
        "click": "click 100 200", "type": 'type "hello"',
        "press": "press ctrl+s", "wait": "wait 1",
        "point": "point 100 200 Save button",
        "click_element": "click_element 3",
        "type_element": 'type_element 3 "hello"',
        "drag": "drag 10 10 200 200", "scroll": "scroll 0 -3",
        "open": "open Files", "inspect": "inspect 0 0 400 300",
    }.get(verb, verb)


def parse_command_lines(lines, screen=None):
    """Parse a block of command lines, skipping blanks and fences."""
    if isinstance(lines, str):
        lines = lines.splitlines()
    out = []
    for line in lines:
        if not str(line).strip() or str(line).strip().startswith("```"):
            continue
        out.append(parse_command_line(line, screen=screen))
    if not out:
        raise ProtocolError("no commands given")
    return out


# ---------------------------------------------------------------------------
# Timing breakdown: see, send, think, act, app, check
# ---------------------------------------------------------------------------

TIMING_PHASES = ("see", "send", "think", "act", "app", "check")


class TimingBreakdown:
    """Per-action clocks, kept as JSONL so a run can be replayed
    with its timing table and copied into a bug report."""

    def __init__(self, path=None):
        self.path = path
        self.records = []

    def record(self, action, ts=None, **phases_ms):
        unknown = set(phases_ms) - set(TIMING_PHASES)
        if unknown:
            raise ProtocolError(
                f"unknown timing phase(s): "
                f"{', '.join(sorted(unknown))}; phases are "
                + ", ".join(TIMING_PHASES))
        clean = {}
        for name, value in phases_ms.items():
            value = float(value)
            if value < 0:
                raise ProtocolError(f"timing phase {name} is negative")
            clean[name] = round(value, 3)
        entry = {"ts": ts if ts is not None else time.time(),
                 "kind": "timing", "action": str(action),
                 "phases_ms": clean,
                 "total_ms": round(sum(clean.values()), 3)}
        self.records.append(entry)
        if self.path:
            with open(self.path, "a") as fh:
                fh.write(json.dumps(entry) + "\n")
        return entry

    def summary(self):
        totals = {phase: 0.0 for phase in TIMING_PHASES}
        for entry in self.records:
            for phase, value in entry["phases_ms"].items():
                totals[phase] += value
        return {"actions": len(self.records),
                "phases_ms": {k: round(v, 3)
                              for k, v in totals.items() if v},
                "total_ms": round(sum(totals.values()), 3)}

    def format_table(self):
        header = ("action",) + TIMING_PHASES + ("total",)
        rows = []
        for entry in self.records:
            rows.append([entry["action"][:28]]
                        + [f"{entry['phases_ms'].get(p, 0):.0f}"
                           for p in TIMING_PHASES]
                        + [f"{entry['total_ms']:.0f}"])
        widths = [max(len(str(r[i])) for r in [header] + rows)
                  for i in range(len(header))]
        lines = ["  ".join(str(c).ljust(widths[i])
                            for i, c in enumerate(header))]
        lines += ["  ".join(str(c).ljust(widths[i])
                             for i, c in enumerate(row))
                  for row in rows]
        lines.append("all times in milliseconds")
        return "\n".join(lines)

    def copyable_log(self):
        return "\n".join(json.dumps(r) for r in self.records)


def read_timing_jsonl(path):
    """Timing records from a run log or a timing JSONL file."""
    breakdown = TimingBreakdown()
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            phases = entry.get("phases_ms") or entry.get("timing")
            if isinstance(phases, dict) and phases:
                action = entry.get("action") or entry.get("kind") \
                    or "step"
                if isinstance(action, dict):
                    action = action.get("action", "step")
                breakdown.record(
                    str(action), ts=entry.get("ts"),
                    **{k: v for k, v in phases.items()
                       if k in TIMING_PHASES})
    return breakdown


# ---------------------------------------------------------------------------
# TOML config: keys are environment variable names, never values
# ---------------------------------------------------------------------------

_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
_SECRET_KEY = re.compile(
    r"(api[_-]?key|secret|password|passwd|token|credential)",
    re.IGNORECASE)

# section -> field -> (type name, trusted-only). Trusted-only fields
# may not come from a config file in the current directory: a repo
# you cloned must not be able to point DeskDora at its own provider,
# read a key variable of its choosing, or open a network listener.
CONFIG_SCHEMA = {
    "capture": {
        "fps": ("number", False), "heartbeat_s": ("number", False),
        "ring_size": ("integer", False),
        "change_threshold": ("number", False),
        "long_edge": ("integer", False),
        "jpeg_quality": ("integer", False),
        "backend": ("string", True), "display": ("integer", False),
        "exclude_apps": ("array", False),
    },
    "brain": {
        "provider": ("string", False), "model": ("string", False),
        "decider": ("string", False), "pointer": ("string", False),
        "base_url": ("string", True),
        "max_turns": ("integer", False),
        "max_seconds": ("number", False),
        "max_tokens": ("integer", False),
    },
    "speech": {
        "stt": ("string", False), "language": ("string", False),
        "voice": ("string", False),
    },
    "mcp": {
        "host": ("string", True), "port": ("integer", True),
        "token_env": ("env_name", True),
    },
    "serve": {
        "host": ("string", True), "port": ("integer", True),
    },
    "keys": {},  # vendor -> environment variable name
}

_CONFIG_RANGES = {
    ("capture", "fps"): (0.1, 30), ("capture", "heartbeat_s"): (0.1, 60),
    ("capture", "ring_size"): (1, 256),
    ("capture", "change_threshold"): (0, 1),
    ("capture", "long_edge"): (320, 7680),
    ("capture", "jpeg_quality"): (10, 100),
    ("brain", "max_turns"): (1, 1000),
    ("brain", "max_seconds"): (1, 86400),
    ("brain", "max_tokens"): (1, 1000000),
    ("mcp", "port"): (1, 65535), ("serve", "port"): (1, 65535),
}


class DeskDoraConfig:
    def __init__(self, values=None, source=None, trusted=True):
        self.values = values or {}
        self.source = source
        self.trusted = trusted

    def get(self, section, field, default=None):
        return self.values.get(section, {}).get(field, default)

    def key_env(self, vendor):
        return self.values.get("keys", {}).get(vendor)

    def resolve_key(self, vendor, environ=None):
        """The key value for a vendor, read from the environment at
        call time. The config file only ever names the variable."""
        name = self.key_env(vendor)
        if not name:
            return ""
        return (environ if environ is not None
                else os.environ).get(name, "")

    def to_dict(self):
        return {section: dict(fields)
                for section, fields in self.values.items()}

    def __repr__(self):
        return (f"DeskDoraConfig(source={self.source!r}, "
                f"trusted={self.trusted}, "
                f"sections={sorted(self.values)})")


def _check_no_secret(section, field):
    if _SECRET_KEY.search(field) and not field.endswith("_env"):
        raise ProtocolError(
            f"config [{section}] {field}: keys are never stored in "
            "the config file. Name an environment variable instead, "
            f"for example {field}_env = \"MY_API_KEY\" or a [keys] "
            "entry.")


def validate_config(raw, trusted=True, source="config"):
    if not isinstance(raw, dict):
        raise ProtocolError(f"{source}: top level must be a table")
    values = {}
    for section, fields in raw.items():
        if section not in CONFIG_SCHEMA:
            raise ProtocolError(
                f"{source}: unknown section [{section}]; sections "
                "are " + ", ".join(sorted(CONFIG_SCHEMA)))
        if not isinstance(fields, dict):
            raise ProtocolError(f"{source}: [{section}] must be a table")
        out = {}
        for field, value in fields.items():
            _check_no_secret(section, field)
            if section == "keys":
                if not isinstance(value, str) \
                        or not _ENV_NAME.match(value):
                    raise ProtocolError(
                        f"{source}: [keys] {field} must name an "
                        "environment variable like \"OPENAI_API_KEY\", "
                        "never the key itself")
                if not trusted:
                    raise ProtocolError(
                        f"{source}: a config in the current directory "
                        "may not choose key variables ([keys] "
                        f"{field}). Move it to your config directory.")
                out[field] = value
                continue
            spec = CONFIG_SCHEMA[section].get(field)
            if spec is None:
                raise ProtocolError(
                    f"{source}: unknown field [{section}] {field}")
            ftype, trusted_only = spec
            if trusted_only and not trusted:
                raise ProtocolError(
                    f"{source}: a config in the current directory "
                    f"may not set [{section}] {field}. Move it to "
                    "your config directory if you mean it.")
            if ftype == "env_name":
                if not isinstance(value, str) \
                        or not _ENV_NAME.match(value):
                    raise ProtocolError(
                        f"{source}: [{section}] {field} must name an "
                        "environment variable, never a value")
            elif not _TYPE_CHECKS[ftype](value):
                raise ProtocolError(
                    f"{source}: [{section}] {field} must be {ftype}")
            bounds = _CONFIG_RANGES.get((section, field))
            if bounds and not bounds[0] <= value <= bounds[1]:
                raise ProtocolError(
                    f"{source}: [{section}] {field} must be between "
                    f"{bounds[0]} and {bounds[1]}")
            if section == "brain" and field == "base_url" \
                    and not str(value).startswith(
                        ("https://", "http://127.0.0.1",
                         "http://localhost")):
                raise ProtocolError(
                    f"{source}: [brain] base_url must be https, or "
                    "http on this machine only")
            out[field] = value
        values[section] = out
    return DeskDoraConfig(values, source=source, trusted=trusted)


def _mini_toml(text, source):
    """Small TOML subset for Python 3.10, where tomllib is absent.

    Sections, strings, numbers, booleans and string arrays. Anything
    richer is rejected with a plain message rather than misread.
    """
    raw = {}
    section = None
    for lineno, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            if section in raw:
                raise ProtocolError(
                    f"{source}:{lineno}: duplicate [{section}]")
            raw[section] = {}
            continue
        if "=" not in line or section is None:
            raise ProtocolError(
                f"{source}:{lineno}: expected key = value inside "
                "a [section]")
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key in raw[section]:
            raise ProtocolError(
                f"{source}:{lineno}: duplicate key {key}")
        if value.startswith('"') and value.endswith('"'):
            parsed = json.loads(value)
        elif value in ("true", "false"):
            parsed = value == "true"
        elif value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            parsed = [json.loads(p.strip()) for p in inner.split(",")
                      if p.strip()] if inner else []
        else:
            try:
                parsed = int(value)
            except ValueError:
                try:
                    parsed = float(value)
                except ValueError:
                    raise ProtocolError(
                        f"{source}:{lineno}: cannot read value "
                        f"{value!r}; quote strings")
        raw[section][key] = parsed
    return raw


def parse_toml_config(text, trusted=True, source="config.toml"):
    try:
        import tomllib
    except ImportError:
        raw = _mini_toml(text, source)
    else:
        try:
            raw = tomllib.loads(text)
        except Exception as exc:
            raise ProtocolError(f"{source}: {exc}")
    return validate_config(raw, trusted=trusted, source=source)


def config_lookup_paths(explicit=None, cwd=None, home=None,
                        environ=None):
    """Lookup order: explicit flag, $DESKDORA_CONFIG, the user's
    config directory, then the current directory (untrusted)."""
    environ = environ if environ is not None else os.environ
    cwd = cwd or os.getcwd()
    home = home or os.path.expanduser("~")
    paths = []
    if explicit:
        paths.append((explicit, True))
    if environ.get("DESKDORA_CONFIG"):
        paths.append((environ["DESKDORA_CONFIG"], True))
    xdg = environ.get("XDG_CONFIG_HOME") or os.path.join(
        home, ".config")
    paths.append((os.path.join(xdg, "deskdora", "config.toml"), True))
    paths.append((os.path.join(cwd, "deskdora.toml"), False))
    return paths


def load_toml_config(explicit=None, cwd=None, home=None,
                     environ=None):
    """The first config that exists, validated. An explicit path
    that does not exist is an error, not a silent skip."""
    for path, trusted in config_lookup_paths(
            explicit, cwd=cwd, home=home, environ=environ):
        if os.path.isfile(path):
            with open(path) as fh:
                return parse_toml_config(fh.read(), trusted=trusted,
                                         source=path)
        if explicit and path == explicit:
            raise ProtocolError(f"config file not found: {explicit}")
    return DeskDoraConfig({}, source=None, trusted=True)
