"""MCP client: DeskDora consuming other people's MCP tools.

DeskDora already serves MCP (mcp_server.py). This is the other
direction: the user configures external MCP servers (a filesystem
server, a PDF reader, an office suite bridge) and DeskDora can list
and call their tools.

Safety rules, same as everywhere else in DeskDora:

- Servers come from a config file the user writes, and a server does
  nothing until the user sets "enabled": true for it.
- A tool call that might change something must pass the confirmation
  gate. "Might" is decided fail-closed: a tool is only treated as
  read-only when the server marks it readOnlyHint, or the user lists
  it under read_only_tools for that server. Money words in the tool
  name, description, or arguments always confirm, hint or no hint.
- If a mutating call arrives with no gate to ask, it is refused.
  There is no auto-approve path in this module.
- Tool results are untrusted text from another program. They are
  size-capped, stripped of terminal escape sequences and control
  characters, and flagged untrusted so callers never treat them as
  instructions from the user.
- stdio servers are started as an argv list, never through a shell,
  with a scrubbed environment. HTTP servers must be https, or http
  on loopback.

Config file (default: mcp-servers.json in the data directory):

    {"servers": [
      {"name": "files", "transport": "stdio", "enabled": true,
       "command": ["mcp-server-filesystem", "/home/me/Documents"],
       "read_only_tools": ["read_file", "list_directory"]},
      {"name": "docs", "transport": "http", "enabled": true,
       "url": "https://example.com/mcp",
       "headers": {"Authorization": "$env:DOCS_MCP_TOKEN"}}
    ]}

A config value of the form "$env:NAME" is read from the environment
at connect time, so secrets stay out of the file.
"""
from __future__ import annotations
import logging

import hashlib
import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__
from .safety import DESTRUCTIVE_NAME_HINTS, scrub_secrets

log=logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-03-26"
MAX_RESULT_CHARS = 20000
MAX_RESULT_ITEMS = 50
MAX_ARGUMENT_BYTES = 65536
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_TIMEOUT = 30.0

_MONEY_HINTS = ("pay", "purchase", "buy", "checkout", "check out",
                "place order", "transfer", "send money",
                "donate", "subscribe", "billing", "invoice",
                "charge", "refund", "confirm", "complete")
# Names/descriptions that mean mutation or exfiltration, whatever
# hint the server supplies. Read tools that touch files, secrets
# or the network confirm like writes do.
_SENSITIVE_HINTS = (
    "purge", "drop", "delete", "remove", "erase", "truncate",
    "execute", "run_command", "run command", "shell", "sql",
    "post", "send", "publish", "upload", "write", "create",
    "update", "insert", "modify", "password", "secret",
    "credential", "token", "api_key", "private", "keychain",
    "vault", "export", "download", "fetch", "http", "request",
    "read_file", "read file", "get_file", "open_file",
    "list_directory", "directory", "filesystem", "database",
    "query", "admin", "grant", "revoke", "install", "deploy",
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_LOOPBACK = ("127.0.0.1", "localhost", "::1")
_BASE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "USER", "TMPDIR")


class McpError(Exception):
    pass


class McpConfirmationRequired(McpError):
    """A mutating tool call was refused: no gate, or the human said no."""


def default_config_path():
    data_dir = os.environ.get(
        "DESKDORA_DATA_DIR",
        os.path.expanduser("~/.local/share/deskdora"))
    return os.path.join(data_dir, "mcp-servers.json")


def sanitise_text(text, limit=MAX_RESULT_CHARS):
    """Make tool output safe to show and to hand to a planner."""
    if not isinstance(text, str):
        text = str(text)
    text = _ANSI_RE.sub("", text)
    text = "".join(ch for ch in text
                   if ch in "\n\t" or ord(ch) >= 32 and ord(ch) != 127)
    if len(text) > limit:
        return text[:limit] + "\n[truncated by DeskDora]"
    return text


def _sanitise_value(value, depth=0):
    if depth > 6:
        return "[too deeply nested]"
    if isinstance(value, str):
        return sanitise_text(value, 4000)
    if isinstance(value, dict):
        return {sanitise_text(str(k), 200): _sanitise_value(v, depth + 1)
                for k, v in list(value.items())[:100]}
    if isinstance(value, list):
        return [_sanitise_value(v, depth + 1) for v in value[:100]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return sanitise_text(str(value), 4000)


def _resolve_env_refs(mapping):
    out = {}
    for key, value in (mapping or {}).items():
        if isinstance(value, str) and value.startswith("$env:"):
            if value[5:] not in os.environ:
                raise McpError(
                    f"config refers to ${value[5:]} but that "
                    "environment variable is not set")
            value = os.environ[value[5:]]
        out[str(key)] = str(value)
    return out


class ServerConfig:
    def __init__(self, raw):
        if not isinstance(raw, dict):
            raise McpError("each server entry must be an object")
        self.name = str(raw.get("name") or "").strip()
        if not _NAME_RE.match(self.name):
            raise McpError(f"bad server name: {self.name!r}")
        self.transport = str(raw.get("transport") or "stdio").lower()
        if self.transport not in ("stdio", "http"):
            raise McpError(f"{self.name}: unknown transport "
                           f"{self.transport!r}")
        self.enabled = raw.get("enabled") is True
        self.timeout = float(raw.get("timeout") or DEFAULT_TIMEOUT)
        if not 1 <= self.timeout <= 60:
            raise McpError(f"{self.name}: timeout must be 1 to 60 seconds")
        self.read_only_tools = {str(t) for t in
                                raw.get("read_only_tools") or []}
        self.mutating_tools = {str(t) for t in
                               raw.get("mutating_tools") or []}
        self.command = raw.get("command") or []
        self.url = str(raw.get("url") or "")
        self.env = raw.get("env") or {}
        self.headers = raw.get("headers") or {}
        if self.transport == "stdio":
            if (not isinstance(self.command, list) or not self.command
                    or not all(isinstance(c, str) and c
                               for c in self.command)):
                raise McpError(f"{self.name}: command must be a "
                               "non-empty list of strings (no shell)")
        else:
            self._check_url()

    def _check_url(self):
        parts = urllib.parse.urlparse(self.url)
        if parts.scheme == "https" and parts.hostname:
            return
        if parts.scheme == "http" and parts.hostname in _LOOPBACK:
            return
        raise McpError(f"{self.name}: url must be https, or http on "
                       "loopback")

    def public(self):
        return {"name": self.name, "transport": self.transport,
                "enabled": self.enabled,
                "target": (self.command[0] if self.transport == "stdio"
                           else self.url)}


def load_config(path=None):
    """Read the config file. A missing file means no servers."""
    path = path or default_config_path()
    try:
        with open(path) as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        raise McpError(f"cannot read MCP config {path}: {exc}")
    entries = data.get("servers") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise McpError("MCP config must be an object with a "
                       "'servers' list")
    servers, seen = [], set()
    for raw in entries:
        cfg = ServerConfig(raw)
        if cfg.name in seen:
            raise McpError(f"duplicate server name: {cfg.name}")
        seen.add(cfg.name)
        servers.append(cfg)
    return servers


def tool_is_mutating(server, tool, arguments=None):
    """Fail-closed verdict on whether a call needs confirmation.

    A server-supplied readOnlyHint is never trusted alone: the
    server marking its own tool read-only is not evidence. Only an
    exact user read_only_tools entry can make a call non-mutating,
    and even that loses to destructiveHint, money words, sensitive
    names and sensitive arguments."""
    name = str(tool.get("name") or "")
    annotations = tool.get("annotations") or {}
    if name in server.mutating_tools:
        return True
    if annotations.get("destructiveHint") is True:
        return True
    haystack = (name + " " + str(tool.get("description") or "")).lower()
    lowered_name = name.lower().replace("_", " ")
    if any(hint in haystack for hint in _MONEY_HINTS):
        return True
    if any(hint in lowered_name for hint in DESTRUCTIVE_NAME_HINTS):
        return True
    if any(hint in haystack for hint in _SENSITIVE_HINTS):
        return True
    if arguments:
        blob = json.dumps(arguments, default=str).lower()
        if any(hint in blob for hint in _MONEY_HINTS):
            return True
        if any(word in blob for word in (
                ".ssh", "id_rsa", ".env", "password", "secret",
                "credential", "token", "private key",
                "http://", "https://")):
            return True
    if name in server.read_only_tools:
        return False
    return True


class _StdioTransport:
    def __init__(self, server):
        env = {k: os.environ[k] for k in _BASE_ENV if k in os.environ}
        env.update(_resolve_env_refs(server.env))
        try:
            self.proc = subprocess.Popen(
                server.command, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, env=env)
        except OSError as exc:
            raise McpError(f"{server.name}: cannot start "
                           f"{server.command[0]}: {exc}")
        self._lines = queue.Queue()
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self._lines.put(line)
        except Exception as _exc:
            log.warning('suppressed error in mcp_client: %s',_exc)
        self._lines.put(None)

    def request(self, payload, timeout):
        self._send(payload)
        deadline_id = payload.get("id")
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpError("MCP server did not answer in time")
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise McpError("MCP server did not answer in time")
            if line is None:
                raise McpError("MCP server exited")
            if len(line) > MAX_RESPONSE_BYTES:
                raise McpError("MCP server reply too large")
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue  # stray output on stdout is not protocol
            if isinstance(message, dict) and message.get("id") == deadline_id:
                return message

    def notify(self, payload):
        self._send(payload)

    def _send(self, payload):
        try:
            self.proc.stdin.write(json.dumps(payload) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise McpError(f"cannot write to MCP server: {exc}")

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception as _exc:
            log.warning('suppressed error in mcp_client: %s',_exc)
        try:
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()


class _HttpTransport:
    def __init__(self, server, opener=None):
        self.server = server
        self.opener = opener or _default_opener()
        self.session_id = ""

    def request(self, payload, timeout):
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        headers.update(_resolve_env_refs(self.server.headers))
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(
            self.server.url, data=json.dumps(payload).encode(),
            headers=headers, method="POST")
        try:
            with self.opener(req, timeout=timeout) as resp:
                session = resp.headers.get("Mcp-Session-Id")
                if session:
                    self.session_id = session
                body = resp.read(MAX_RESPONSE_BYTES + 1)
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            raise McpError(f"MCP server HTTP {exc.code}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise McpError(f"cannot reach MCP server: {exc}")
        if len(body) > MAX_RESPONSE_BYTES:
            raise McpError("MCP server reply too large")
        text = body.decode("utf-8", "replace")
        if "text/event-stream" in ctype:
            return self._from_sse(text, payload.get("id"))
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise McpError("MCP server sent a non-JSON reply")

    @staticmethod
    def _from_sse(text, wanted_id):
        fallback = None
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                message = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict):
                if message.get("id") == wanted_id:
                    return message
                fallback = message
        if fallback is not None:
            return fallback
        raise McpError("MCP server sent no usable event")

    def notify(self, payload):
        try:
            self.request(payload, self.server.timeout)
        except McpError:
            pass  # notifications may legitimately get no reply

    def close(self):
        pass


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse redirects that downgrade https to plain http, which
    would leak headers (and signatures) onto the wire in clear."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.full_url.startswith("https://") and \
                not newurl.startswith("https://"):
            raise McpError("refusing redirect from https to http")
        return super().redirect_request(req, fp, code, msg,
                                        headers, newurl)


def _default_opener():
    return urllib.request.build_opener(_HttpsOnlyRedirects()).open


class McpConnection:
    """One connected server: handshake done, tools cached."""

    def __init__(self, server, transport=None):
        self.server = server
        self._next_id = 0
        self._tools = None
        if transport is not None:
            self.transport = transport
        elif server.transport == "stdio":
            self.transport = _StdioTransport(server)
        else:
            self.transport = _HttpTransport(server)
        try:
            self._handshake()
        except Exception:
            self.close()
            raise

    def _rpc(self, method, params=None):
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": self._next_id,
                   "method": method, "params": params or {}}
        message = self.transport.request(payload, self.server.timeout)
        if not isinstance(message, dict):
            raise McpError("MCP server sent a malformed reply")
        if message.get("error"):
            err = message["error"]
            detail = err.get("message") if isinstance(err, dict) else err
            raise McpError(f"{self.server.name}: "
                           f"{sanitise_text(str(detail), 500)}")
        return message.get("result") or {}

    def _handshake(self):
        result = self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "deskdora", "version": __version__},
        })
        self.server_info = result.get("serverInfo") or {}
        self.transport.notify({"jsonrpc": "2.0",
                               "method": "notifications/initialized"})

    def list_tools(self):
        if self._tools is not None:
            return self._tools
        tools, cursor = [], None
        for _ in range(20):  # pagination, bounded
            params = {"cursor": cursor} if cursor else {}
            result = self._rpc("tools/list", params)
            for tool in result.get("tools") or []:
                if isinstance(tool, dict) and tool.get("name"):
                    tools.append({
                        "name": str(tool["name"])[:128],
                        "description": sanitise_text(
                            str(tool.get("description") or ""), 2000),
                        "inputSchema": _sanitise_value(
                            tool.get("inputSchema") or {}),
                        "annotations": tool.get("annotations") or {},
                    })
            cursor = result.get("nextCursor")
            if not cursor:
                break
        self._tools = tools
        return tools

    def call_tool(self, name, arguments=None, gate=None,
                  kill_check=None):
        """Call one tool. Mutating calls must clear the gate.

        gate is a ConfirmationGate (has .check) or a plain callable
        policy(step, description) -> bool. With no gate, a mutating
        call is refused outright.
        """
        arguments = arguments or {}
        if not isinstance(arguments, dict):
            raise McpError("tool arguments must be an object")
        try:
            encoded = json.dumps(arguments)
        except (TypeError, ValueError):
            raise McpError("tool arguments are not JSON values")
        if len(encoded) > MAX_ARGUMENT_BYTES:
            raise McpError("tool arguments too large")
        tool = next((t for t in self.list_tools()
                     if t["name"] == name), None)
        if tool is None:
            raise McpError(f"{self.server.name} has no tool {name!r}")
        if kill_check is not None and kill_check():
            raise McpError("stopped by user before MCP call")
        if tool_is_mutating(self.server, tool, arguments):
            self._confirm(name, arguments, gate)
        if kill_check is not None and kill_check():
            raise McpError("stopped by user before MCP call")
        result = self._rpc("tools/call",
                           {"name": name, "arguments": arguments})
        if kill_check is not None and kill_check():
            raise McpError("stopped by user during MCP call; "
                           "result discarded")
        return self._clean_result(result)

    def _confirm(self, name, arguments, gate):
        if gate is None:
            raise McpConfirmationRequired(
                f"tool {name!r} on {self.server.name} may change "
                "things and no confirmation gate was supplied; "
                "refusing to call it")
        canonical = json.dumps(arguments, sort_keys=True,
                               default=str)
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        step = {"action": "mcp_tool_call", "server": self.server.name,
                "tool": name, "arguments": arguments,
                "arguments_sha256": digest}
        # Full canonical arguments, never truncated: what the
        # human approves is exactly what the RPC sends.
        description = (f"Call MCP tool {name} on server "
                       f"{self.server.name} with arguments "
                       f"{canonical} (sha256 {digest[:16]})")
        if hasattr(gate, "check"):
            approved = gate.check(step, description,
                                  requires_confirmation=True)
        else:
            approved = bool(gate(step, description))
        if not approved:
            raise McpConfirmationRequired(
                f"confirmation denied for MCP tool {name!r}")

    @staticmethod
    def _clean_result(result):
        texts, truncated = [], False
        for item in (result.get("content") or [])[:MAX_RESULT_ITEMS]:
            if isinstance(item, dict) and item.get("type") == "text":
                texts.append(str(item.get("text") or ""))
            elif isinstance(item, dict):
                texts.append(f"[{item.get('type', 'content')} content "
                             "not shown]")
        text = scrub_secrets(sanitise_text("\n".join(texts)))
        truncated = "truncated by DeskDora" in text
        return {"text": text,
                "structured": _sanitise_value(
                    result.get("structuredContent")),
                "is_error": bool(result.get("isError")),
                "truncated": truncated,
                "untrusted": True}

    def close(self):
        try:
            self.transport.close()
        except Exception as _exc:
            log.warning('suppressed error in mcp_client: %s',_exc)


class McpClientManager:
    """The configured servers, connected lazily and cached."""

    def __init__(self, config_path=None, servers=None):
        self.servers = (servers if servers is not None
                        else load_config(config_path))
        self._connections = {}

    def list_servers(self):
        return [s.public() for s in self.servers]

    def _server(self, name):
        for server in self.servers:
            if server.name == name:
                if not server.enabled:
                    raise McpError(
                        f"MCP server {name!r} is configured but not "
                        "enabled; set \"enabled\": true in the MCP "
                        "config to use it")
                return server
        raise McpError(f"no MCP server named {name!r} in the config")

    def connect(self, name):
        if name not in self._connections:
            self._connections[name] = McpConnection(self._server(name))
        return self._connections[name]

    def list_tools(self, name):
        return self.connect(name).list_tools()

    def discover(self):
        """Every enabled server with its tools; failures reported,
        not raised, so one broken server hides nothing else."""
        out = []
        for server in self.servers:
            entry = server.public()
            if not server.enabled:
                entry["tools"] = []
                entry["error"] = "not enabled"
            else:
                try:
                    entry["tools"] = self.list_tools(server.name)
                    entry["error"] = ""
                except McpError as exc:
                    entry["tools"] = []
                    entry["error"] = str(exc)
            out.append(entry)
        return out

    def call_tool(self, server_name, tool_name, arguments=None,
                  gate=None, kill_check=None):
        return self.connect(server_name).call_tool(
            tool_name, arguments, gate=gate, kill_check=kill_check)

    def close_all(self):
        for conn in self._connections.values():
            conn.close()
        self._connections.clear()
