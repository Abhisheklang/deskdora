"""DeskDora MCP server (v3.1): exposes DeskDora to MCP clients
(Claude Desktop, IDEs, other agents) over stdio.

The server is a thin client of DeskDora's own HTTP API - every tool
call goes through the running DeskDora service, so the mandatory
confirmations, the per-category autonomy policy and the stop control
apply to MCP clients exactly as they do to the UI.  There is no
bypass: a step that deletes or sends still waits until
a human approves it on a human surface (the UI or the companion).
An MCP client is not a human surface: approve_confirmation refuses,
always. A client that could approve its own confirmations would
make the mandatory confirmation meaningless, so headless approval
is denied here and only denial is offered.

Protocol: MCP over stdio (newline-delimited JSON-RPC 2.0),
implemented on the standard library only - DeskDora's install stays
dependency-light.

Configuration (environment):
  DESKDORA_URL        service base URL (default http://127.0.0.1:8765)
  DESKDORA_API_KEY    API key to present (needed only when the service
                      is reached over a non-loopback address)
  DESKDORA_MCP_TOKEN  bearer token for the HTTP transport
                      (--http). Environment only, never a flag, so
                      it stays out of shell history and process lists.
"""
from __future__ import annotations
import logging

import argparse
import base64
import hmac
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request

from . import __version__
from .protocol import (ElementTable, ProtocolError,

                       parse_command_lines)
from .safety import is_denied_app, scrub_for_log, scrub_secrets

log=logging.getLogger(__name__)

PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
DEFAULT_PROTOCOL = "2025-03-26"


class ServiceError(Exception):
    pass


class DeskDoraClient:
    def __init__(self, base_url=None, api_key=None):
        self.base = (base_url or os.environ.get(
            "DESKDORA_URL", "http://127.0.0.1:8765")).rstrip("/")
        self.api_key = api_key or os.environ.get("DESKDORA_API_KEY", "")

    def call(self, method, path, body=None, timeout=30):
        headers = {"Content-Type": "application/json",
                   "X-DeskDora-Client": "mcp"}
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(
                    exc.read().decode("utf-8", "replace")).get(
                        "detail", "")
            except Exception as _exc:
                log.warning('suppressed error in mcp_server: %s',_exc)
            raise ServiceError(
                f"DeskDora service: HTTP {exc.code}"
                + (f" - {detail}" if detail else ""))
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ServiceError(
                f"cannot reach the DeskDora service at {self.base}: "
                f"{exc}. Is DeskDora running?")


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def _text(payload):
    return {"content": [{"type": "text", "text": payload}]}


def _json_text(obj):
    return _text(json.dumps(obj, indent=2))


def tool_run_task(client, args):
    goal = (args.get("goal") or "").strip()
    if not goal:
        raise ServiceError("goal is required")
    body = {"goal": goal}
    if args.get("planner"):
        body["planner"] = args["planner"]
    client.call("POST", "/api/run", body)
    return _text("Run started.\n"
                 "Poll get_status for progress; if the run needs a "
                 "confirmation it will block until one is given.")


def tool_get_status(client, args):
    st = client.call("GET", "/api/status")
    pending = st.get("pending_confirmation") or {}
    out = {
        "running": st["state"]["running"],
        "planner_mode": st["state"]["planner_mode"],
        "result": scrub_for_log(st["state"]["result"]),
        "kill_tripped": st["kill_tripped"],
        # No raw step, summary or typed text to MCP clients.
        "pending_confirmation": (
            {"id": pending.get("id"),
             "action": pending.get("action", ""),
             "risk": pending.get("risk")} if pending else None),
    }
    return _json_text(out)


def tool_list_runs(client, args):
    limit = int(args.get("limit") or 10)
    runs = client.call("GET", "/api/runs")
    trimmed = [{"id": r["id"], "status": r["status"],
                "planner_mode": r["planner_mode"]}
               for r in runs[:limit]]
    return _json_text(trimmed)


def tool_get_run_log(client, args):
    run_id = (args.get("run_id") or "").strip()
    if not run_id:
        raise ServiceError("run_id is required")
    detail = client.call("GET", f"/api/runs/{run_id}")
    events = detail["events"]
    return _json_text({"id": detail["id"], "events_total": len(events),
                       "events": scrub_for_log(events[-50:])})


def _answer_confirmation(client, args, approved):
    cid = (args.get("confirmation_id") or "").strip()
    if not cid:
        st = client.call("GET", "/api/status")
        pending = st.get("pending_confirmation")
        if not pending:
            raise ServiceError("no confirmation is pending")
        cid = pending["id"]
    client.call("POST", f"/api/confirmations/{cid}",
                {"approved": approved})
    return _text(f"Confirmation {cid} "
                 f"{'approved' if approved else 'denied'}.")


def tool_approve_confirmation(client, args):
    # Mandatory confirmation has no off switch and no headless
    # approver. An MCP client asking to approve its own pending
    # step is the agent marking its own homework, so this refuses
    # and points at the human surfaces. Denial stays available:
    # stopping is always safe.
    raise ServiceError(
        "MCP clients cannot approve confirmations. A person must "
        "approve on the DeskDora window or the phone companion. "
        "deny_confirmation and stop remain available here.")


def tool_deny_confirmation(client, args):
    return _answer_confirmation(client, args, False)


def tool_stop(client, args):
    client.call("POST", "/api/kill")
    return _text("Stopped: the agent stops before its "
                 "next step.")


# ---------------------------------------------------------------------------
# Observe / act / point / decide / set-mode
#
# These run against a backend object when one is wired in (the app
# itself, in-process). Without one, observe falls back to a local
# capture, point and decide work from the last observed element
# table, and mutating act commands are submitted to the service as
# a task so the full safety layer still applies. Nothing here posts
# raw input around the confirmation gate.
# ---------------------------------------------------------------------------

MODES = ("guide", "drive", "background")


def _local_observe(server, args):
    """Screenshot plus numbered element table from this machine."""
    from .drivers import get_driver
    driver = get_driver()
    try:
        title = driver.active_window_title() or ""
    except Exception:
        title = ""
    if title and is_denied_app(title):
        raise ServiceError(
            "observe is refused while a password manager or "
            "secure prompt is in front")
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        driver.screenshot(path)
        with open(path, "rb") as fh:
            data = fh.read()
        from .actions import strip_image_bytes
        data = strip_image_bytes(data)
    except Exception as exc:
        raise ServiceError(f"cannot capture the screen here: {exc}")
    finally:
        try:
            os.unlink(path)
        except OSError as _exc:
            log.warning('suppressed error in mcp_server: %s',_exc)
    elements = []
    try:
        from .perception import observe as _observe
        elements = [el.to_dict() for el in _observe().elements]
    except Exception:
        elements = []
    return {"image": data, "mime": "image/png",
            "elements": elements, "frame_seq": None,
            "width": None, "height": None}


def tool_observe(server, args):
    if not server.allow_observe:
        raise ServiceError(
            "observe needs human authorization: the person who "
            "starts the MCP server enables it with "
            "DESKDORA_MCP_ALLOW_OBSERVE=1. An MCP client cannot "
            "enable it.")
    backend = server.backend
    if backend is not None and hasattr(backend, "observe"):
        shot = backend.observe(args)
    else:
        shot = _local_observe(server, args)
    table = ElementTable(shot.get("elements") or [],
                         frame_seq=shot.get("frame_seq"))
    server.last_table = table
    server.last_frame_seq = shot.get("frame_seq")
    meta = {"frame_seq": shot.get("frame_seq"),
            "table_version": table.version,
            "elements": table.elements,
            "truncated": table.truncated,
            "redacted_secure": table.redacted,
            "mode": server.mode}
    content = []
    if shot.get("image"):
        content.append({
            "type": "image",
            "data": base64.b64encode(shot["image"]).decode(),
            "mimeType": shot.get("mime", "image/png")})
    content.append({"type": "text", "text": json.dumps(meta)})
    return {"content": content}


def _check_element_refs(server, commands, args):
    for command in commands:
        if "element" not in command:
            continue
        if server.last_table is None:
            raise ServiceError(
                "no element table yet: call observe first, then "
                "use its numbers")
        try:
            command["target"] = server.last_table.resolve(
                command["element"],
                table_version=args.get("table_version"),
                frame_seq=args.get("frame_seq"))
        except ProtocolError as exc:
            raise ServiceError(str(exc))


def tool_act(server, args):
    raw = args.get("commands")
    if raw is None:
        raise ServiceError("commands is required (a list of command "
                           "lines, or one line per row of text)")
    screen = None
    if args.get("screen_width") and args.get("screen_height"):
        screen = (int(args["screen_width"]),
                  int(args["screen_height"]))
    try:
        commands = parse_command_lines(raw, screen=screen)
    except ProtocolError as exc:
        raise ServiceError(str(exc))
    mutating = [c for c in commands if c["kind"] == "mutating"]
    if mutating and server.mode == "guide":
        raise ServiceError(
            "guide mode never acts: "
            + ", ".join(c["verb"] for c in mutating)
            + " refused. Switch mode with set_mode, or use point.")
    _check_element_refs(server, commands, args)
    backend = server.backend
    if backend is not None and hasattr(backend, "act"):
        results = backend.act(commands, mode=server.mode)
        return _json_text({"results": results, "mode": server.mode})
    if not mutating:
        return _json_text({
            "results": [{"verb": c["verb"], "ok": True,
                         "posted_input": False} for c in commands],
            "note": "show commands validated; no input posted"})
    lines = []
    for c in commands:
        line = c["raw"]
        target = c.get("target") or {}
        if target:
            # Resolved identity travels with the command so the
            # planner cannot silently land on a different element.
            line += (f"  [element: {target.get('role', '')} "
                     f"{target.get('name', '')!r} in app "
                     f"{target.get('app', '')!r}]")
        lines.append(line)
    body = {"goal": "Carry out these validated commands exactly:\n"
            + "\n".join(lines),
            "mode": server.mode}
    if server.mode == "background" and server.private_target:
        body["bound_app"] = server.private_target["app_id"]
    server.client.call("POST", "/api/run", body)
    return _text(
        "Submitted to DeskDora as a task. The mandatory "
        "confirmation gate still applies to anything destructive; "
        "poll get_status. MCP cannot approve it for you.")


def tool_point(server, args):
    label = str(args.get("label") or "")
    if args.get("element") is not None:
        if server.last_table is None:
            raise ServiceError(
                "no element table yet: call observe first")
        try:
            row = server.last_table.resolve(
                int(args["element"]),
                table_version=args.get("table_version"),
                frame_seq=args.get("frame_seq"), mutating=False)
        except ProtocolError as exc:
            raise ServiceError(str(exc))
        x, y = row["x"] + row["w"] // 2, row["y"] + row["h"] // 2
        label = label or row["name"] or row["role"]
    elif args.get("x") is not None and args.get("y") is not None:
        x, y = int(args["x"]), int(args["y"])
        if x < 0 or y < 0:
            raise ServiceError("point coordinates cannot be negative")
        if args.get("screen_width") and args.get("screen_height") \
                and not (x < int(args["screen_width"])
                         and y < int(args["screen_height"])):
            raise ServiceError("point is outside the screen")
    else:
        raise ServiceError("point needs x and y, or an element number")
    backend = server.backend
    if backend is not None and hasattr(backend, "point"):
        backend.point(x, y, label)
    return _json_text({"x": x, "y": y, "label": label,
                       "posted_input": False})


def _decide_locally(question, kind, options, elements):
    words = {w for w in
             "".join(c if c.isalnum() else " "
                     for c in question.lower()).split()
             if len(w) > 2}
    scored = []
    for el in elements:
        text = " ".join(str(el.get(k, "")) for k in
                        ("role", "name", "label", "text")).lower()
        hits = sum(1 for w in words if w in text)
        if hits:
            scored.append((hits, el))
    scored.sort(key=lambda pair: -pair[0])
    evidence = [el.get("name") or el.get("label") or el.get("role")
                for _, el in scored[:3]]
    if kind == "choice":
        if not options:
            raise ServiceError("choice needs options")
        best, best_hits = None, -1
        for option in options:
            text = str(option).lower()
            hits = sum(1 for _, el in scored
                       if text in " ".join(
                           str(el.get(k, "")) for k in
                           ("name", "label", "text")).lower())
            if hits > best_hits:
                best, best_hits = option, hits
        return {"answer": best, "evidence": evidence}
    if kind == "score":
        score = min(1.0, (scored[0][0] / len(words))
                    if scored and words else 0.0)
        return {"answer": round(score, 3), "evidence": evidence}
    return {"answer": bool(scored), "evidence": evidence}


def tool_decide(server, args):
    question = (args.get("question") or "").strip()
    if not question:
        raise ServiceError("question is required")
    kind = args.get("kind") or "predicate"
    if kind not in ("predicate", "choice", "score"):
        raise ServiceError(
            "kind must be predicate, choice or score")
    backend = server.backend
    if backend is not None and hasattr(backend, "decide"):
        return _json_text(backend.decide(question, kind,
                                         args.get("options")))
    elements = args.get("elements")
    if elements is None and server.last_table is not None:
        elements = server.last_table.elements
    if elements is None:
        raise ServiceError(
            "no screen to decide from: call observe first, or pass "
            "elements")
    result = _decide_locally(question, kind,
                             args.get("options") or [], elements)
    result.update({"kind": kind, "method": "element-table",
                   "note": "answered from the observed element "
                           "table, no model call"})
    return _json_text(result)


def tool_set_mode(server, args):
    mode = (args.get("mode") or "").strip().lower()
    if mode not in MODES:
        raise ServiceError(
            "mode must be guide, drive or background")
    if mode in ("drive", "background") and \
            mode not in server.human_authorized_modes:
        raise ServiceError(
            f"{mode} mode needs human authorization: the person "
            "who starts the MCP server enables it with "
            "DESKDORA_MCP_HUMAN_MODES. An MCP client cannot "
            "switch itself out of guide mode.")
    if mode == "background":
        missing = [k for k in ("app_id", "pid", "process_start")
                   if args.get(k) is None]
        if missing:
            raise ServiceError(
                "background mode binds to one app instance and "
                "fails closed without it; missing: "
                + ", ".join(missing))
        server.private_target = {
            "app_id": str(args["app_id"]), "pid": int(args["pid"]),
            "process_start": float(args["process_start"])}
    else:
        server.private_target = None
    server.mode = mode
    backend = server.backend
    if backend is not None and hasattr(backend, "set_mode"):
        backend.set_mode(mode, server.private_target)
    return _json_text({
        "mode": mode,
        "note": "confirmation stays mandatory in every mode; "
                "guide never acts, background is bound to one app"})


def _server_tool(fn):
    """Adapt a server-aware tool to the (client, args) handler
    shape; the server injects itself through a thread-local-free
    attribute set at call time."""
    def handler(client, args, _fn=fn):
        return _fn(client._mcp_server, args)
    return handler


TOOLS = [
    {"name": "run_task",
     "description": "Give DeskDora a desktop task described in your own words. "
                    "The run goes through DeskDora's full safety "
                    "layer: confirmations, autonomy policy and the stop "
                    "control. Returns immediately; poll get_status.",
     "inputSchema": {"type": "object",
                     "properties": {
                         "goal": {"type": "string",
                                  "description": "The task, in your own words"},
                         "planner": {"type": "string",
                                     "description": "Optional planner "
                                     "override (auto, builtin, ollama, "
                                     "or a provider id)"}},
                     "required": ["goal"]},
     "handler": tool_run_task},
    {"name": "get_status",
     "description": "Current agent state: running or not, the goal, "
                    "the active planner, the last result, and any "
                    "pending confirmation.",
     "inputSchema": {"type": "object", "properties": {}},
     "handler": tool_get_status},
    {"name": "list_runs",
     "description": "Recent runs (newest first) with their goals "
                    "and outcomes.",
     "inputSchema": {"type": "object",
                     "properties": {"limit": {"type": "integer",
                                              "default": 10}}},
     "handler": tool_list_runs},
    {"name": "get_run_log",
     "description": "The audit log events of one run (last 50).",
     "inputSchema": {"type": "object",
                     "properties": {"run_id": {"type": "string"}},
                     "required": ["run_id"]},
     "handler": tool_get_run_log},
    {"name": "approve_confirmation",
     "description": "Refuses, always. MCP clients cannot approve "
                    "confirmations; a person approves on the "
                    "DeskDora window or the phone companion. Kept "
                    "so clients get that answer instead of a "
                    "missing-tool error.",
     "inputSchema": {"type": "object",
                     "properties": {"confirmation_id":
                                    {"type": "string"}}},
     "handler": tool_approve_confirmation},
    {"name": "deny_confirmation",
     "description": "Deny the pending confirmation; the run stops.",
     "inputSchema": {"type": "object",
                     "properties": {"confirmation_id":
                                    {"type": "string"}}},
     "handler": tool_deny_confirmation},
    {"name": "stop",
     "description": "Stop DeskDora: the agent stops "
                    "before its next step.",
     "inputSchema": {"type": "object", "properties": {}},
     "handler": tool_stop},
    {"name": "observe",
     "description": "Screenshot of the screen plus the numbered "
                    "element table for that frame. Password fields "
                    "are never listed. Use the table_version and "
                    "frame_seq with act and point; stale numbers "
                    "are refused.",
     "inputSchema": {"type": "object", "properties": {}},
     "handler": _server_tool(tool_observe)},
    {"name": "act",
     "description": "Validated raw command lines, one per row: "
                    "click, type, press, scroll, drag, "
                    "click_element, type_element, point, wait, "
                    "done and friends. Guide mode refuses anything "
                    "that changes the desktop. Destructive steps "
                    "still need a person to confirm.",
     "inputSchema": {"type": "object",
                     "properties": {
                         "commands": {"type": ["array", "string"]},
                         "table_version": {"type": "integer"},
                         "frame_seq": {"type": "integer"},
                         "screen_width": {"type": "integer"},
                         "screen_height": {"type": "integer"}},
                     "required": ["commands"]},
     "handler": _server_tool(tool_act)},
    {"name": "point",
     "description": "Point at coordinates or at an observed "
                    "element number, with an optional label. "
                    "Posts no input.",
     "inputSchema": {"type": "object",
                     "properties": {
                         "x": {"type": "integer"},
                         "y": {"type": "integer"},
                         "element": {"type": "integer"},
                         "label": {"type": "string"},
                         "table_version": {"type": "integer"},
                         "frame_seq": {"type": "integer"},
                         "screen_width": {"type": "integer"},
                         "screen_height": {"type": "integer"}}},
     "handler": _server_tool(tool_point)},
    {"name": "decide",
     "description": "Answer a question about the observed "
                    "screen: predicate (yes or no), choice (pick "
                    "an option) or score (0 to 1), with the "
                    "elements that support the answer.",
     "inputSchema": {"type": "object",
                     "properties": {
                         "question": {"type": "string"},
                         "kind": {"type": "string",
                                  "enum": ["predicate", "choice",
                                           "score"]},
                         "options": {"type": "array"},
                         "elements": {"type": "array"}},
                     "required": ["question"]},
     "handler": _server_tool(tool_decide)},
    {"name": "set_mode",
     "description": "Set the interaction mode: guide (never "
                    "acts), drive (acts, confirmation mandatory) "
                    "or background (acts in one bound app only; "
                    "needs app_id, pid and process_start, fails "
                    "closed without them).",
     "inputSchema": {"type": "object",
                     "properties": {
                         "mode": {"type": "string",
                                  "enum": ["guide", "drive",
                                           "background"]},
                         "app_id": {"type": "string"},
                         "pid": {"type": "integer"},
                         "process_start": {"type": "number"}},
                     "required": ["mode"]},
     "handler": _server_tool(tool_set_mode)},
]

_TOOL_MAP = {t["name"]: t for t in TOOLS}


# ---------------------------------------------------------------------------
# JSON-RPC over stdio
# ---------------------------------------------------------------------------

class McpServer:
    def __init__(self, client=None, backend=None, mode="guide",
                 human_authorized_modes=None, allow_observe=None):
        self.client = client or DeskDoraClient()
        self.backend = backend
        self.mode = mode if mode in MODES else "guide"
        if human_authorized_modes is None:
            human_authorized_modes = {
                m.strip() for m in os.environ.get(
                    "DESKDORA_MCP_HUMAN_MODES", "").split(",")
                if m.strip()}
        self.human_authorized_modes = set(human_authorized_modes)
        if self.mode in ("drive", "background"):
            # Constructing the server in drive/background is the
            # human-side choice; clients still cannot switch.
            self.human_authorized_modes.add(self.mode)
        self.allow_observe = bool(allow_observe) if \
            allow_observe is not None else os.environ.get(
                "DESKDORA_MCP_ALLOW_OBSERVE") == "1"
        self._lock = threading.Lock()
        self.private_target = None
        self.last_table = None
        self.last_frame_seq = None
        # Server-aware tools reach their server through the client
        # they are handed, keeping one handler signature.
        try:
            self.client._mcp_server = self
        except Exception as _exc:
            log.warning('suppressed error in mcp_server: %s',_exc)

    def _feature_enabled(self):
        try:
            info = self.client.call("GET", "/api/mcp", timeout=5)
        except Exception:
            return True
        return not (isinstance(info, dict)
                    and info.get("enabled") is False)

    def handle(self, message):
        """One parsed JSON-RPC message -> response dict or None.
        Serialised: concurrent HTTP calls share mode and the
        element table, so they never interleave."""
        with self._lock:
            return self._handle_locked(message)

    def _handle_locked(self, message):
        if not isinstance(message, dict):
            return self._error(None, -32600, "invalid request")
        method = message.get("method")
        mid = message.get("id")
        if method == "initialize":
            requested = (message.get("params") or {}).get(
                "protocolVersion")
            version = (requested if requested in PROTOCOL_VERSIONS
                       else DEFAULT_PROTOCOL)
            return self._result(mid, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "deskdora",
                               "version": __version__},
            })
        if method is None:
            return self._error(mid, -32600, "missing method")
        if mid is None:
            return None  # notification: nothing to answer
        if method == "ping":
            return self._result(mid, {})
        if method == "tools/list":
            tools = [{k: t[k] for k in ("name", "description",
                                        "inputSchema")}
                     for t in TOOLS]
            return self._result(mid, {"tools": tools})
        if method == "tools/call":
            params = message.get("params") or {}
            tool = _TOOL_MAP.get(params.get("name") or "")
            if tool is None:
                return self._error(
                    mid, -32602,
                    f"unknown tool: {params.get('name')!r}")
            if params.get("name") not in (
                    "deny_confirmation", "stop",
                    "approve_confirmation") and \
                    not self._feature_enabled():
                return self._result(mid, {
                    "content": [{"type": "text", "text":
                                 "MCP access is switched off in "
                                 "DeskDora Settings > Features."}],
                    "isError": True})
            try:
                result = tool["handler"](
                    self.client, params.get("arguments") or {})
            except ServiceError as exc:
                result = {"content": [{"type": "text",
                                       "text": str(exc)}],
                          "isError": True}
            except Exception as exc:  # a tool bug must not kill the server
                result = {"content": [{"type": "text",
                                       "text": f"tool error: {exc}"}],
                          "isError": True}
            return self._result(mid, result)
        return self._error(mid, -32601, f"method not found: {method}")

    @staticmethod
    def _result(mid, result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    @staticmethod
    def _error(mid, code, message):
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": code, "message": message}}



# ---------------------------------------------------------------------------
# HTTP transport with bearer token
# ---------------------------------------------------------------------------

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def make_http_server(server, host="127.0.0.1", port=8766, token=None):
    """An HTTP MCP endpoint: POST /mcp with a bearer token.

    The token is required on every bind, loopback included: any
    local process can reach a loopback port, and these tools can
    drive the desktop. Comparison is constant-time and the token
    itself is never logged or echoed.
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    token = token if token is not None else os.environ.get(
        "DESKDORA_MCP_TOKEN", "")
    if not token:
        raise ServiceError(
            "HTTP MCP needs a bearer token: set DESKDORA_MCP_TOKEN "
            "in the environment (never a command-line flag)")
    if len(token) < 16:
        raise ServiceError(
            "DESKDORA_MCP_TOKEN is too short; use at least 16 "
            "characters")
    if host not in _LOOPBACK:
        raise ServiceError(
            "HTTP MCP is loopback only: a bearer token over "
            "plain HTTP on a LAN is not safe. Bind 127.0.0.1.")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send(self, code, payload):
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorised(self):
            header = self.headers.get("Authorization", "")
            scheme, _, presented = header.partition(" ")
            return scheme.lower() == "bearer" and hmac.compare_digest(
                presented.strip(), token)

        def do_GET(self):
            if self.path != "/healthz":
                return self._send(404, {"error": "not found"})
            if not self._authorised():
                return self._send(401, {"error": "bearer token "
                                                 "required"})
            return self._send(200, {"ok": True, "mode": server.mode})

        def do_POST(self):
            if self.path != "/mcp":
                return self._send(404, {"error": "not found"})
            if not self._authorised():
                return self._send(401, {"error": "bearer token "
                                                 "required"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > 1_000_000:
                return self._send(413, {"error": "body must be "
                                                 "1 byte to 1 MB"})
            try:
                message = json.loads(
                    self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return self._send(400, {"error": "body is not JSON"})
            response = server.handle(message)
            if response is None:
                return self._send(202, {"ok": True})
            return self._send(200, response)

    httpd = ThreadingHTTPServer((host, int(port)), Handler)
    httpd.daemon_threads = True
    return httpd


def main(argv=None):
    parser = argparse.ArgumentParser(prog="deskdora-mcp")
    parser.add_argument("--http", action="store_true",
                        help="serve MCP over HTTP with a bearer "
                             "token from DESKDORA_MCP_TOKEN")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args(argv)
    # Features panel: if the user switched the MCP server off, do
    # not serve.  Only an explicit "disabled" answer refuses - if
    # the service is unreachable we still start (its tools will
    # surface their own connection errors).  The service ALSO
    # refuses MCP-tagged runs while disabled, so this check is a
    # courtesy, not the enforcement.
    try:
        info = DeskDoraClient().call("GET", "/api/mcp", timeout=5)
        if info.get("enabled") is False:
            print("deskdora-mcp: MCP access is switched off in "
                  "DeskDora Settings > Features; not serving.",
                  file=sys.stderr)
            return 2
    except Exception as _exc:
        log.warning('suppressed error in mcp_server: %s',_exc)
    server = McpServer()
    if args.http:
        try:
            httpd = make_http_server(server, host=args.host,
                                     port=args.port)
        except ServiceError as exc:
            print(f"deskdora-mcp: {exc}", file=sys.stderr)
            return 2
        print(f"deskdora-mcp: HTTP on {args.host}:{args.port}/mcp "
              "(bearer token required)", file=sys.stderr)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt as _exc:
            log.warning('suppressed error in mcp_server: %s',_exc)
        return 0
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue  # a malformed line has no id to answer to
        response = server.handle(message)
        if response is not None:
            out.write(json.dumps(response) + "\n")
            out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
