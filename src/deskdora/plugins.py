"""Skills, plugins, and hooks from the user's own directory.

Layout: one folder per add-on under the plugins directory, each with
a manifest.json.

    plugins/
      tidy-downloads/
        manifest.json
        instructions.md
      log-runs/
        manifest.json

Three kinds, in rising order of power:

- skill: declarative only. A markdown file of instructions the
  planner may read, plus keywords that suggest it. No code, ever.
- plugin: declarative contributions, currently bundled skills and
  routine templates (a name and a goal in plain words). No code.
- hook: one command, run on one DeskDora event. This is the only
  kind that executes anything, and only when the user has enabled
  that exact hook and granted its declared permissions. The command
  is an argv list, never a shell line, gets a scrubbed environment,
  a JSON payload on stdin, a timeout, and a capped output. A hook
  that fails or hangs never blocks or breaks the run it observed.

Everything is disabled by default. Loading a directory only reads
and validates manifests; nothing runs, and an invalid add-on is
reported with its problem instead of taking the rest down.

Manifest fields: name (slug), version, type, description,
permissions (from the known set below), and per type:
skill needs instructions (a file inside the folder) and may list
keywords; plugin may list skills and routines inline; hook needs
event (from HOOK_EVENTS) and command (argv list).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import hashlib
import signal
import tempfile
import logging

log = logging.getLogger(__name__)

KNOWN_PERMISSIONS = (
    "instructions",
    "routines",
    "hook_command",
    "network",
    "filesystem_read",
    "filesystem_write",
    "mcp_tools",
)
HOOK_EVENTS = ("run_started", "run_finished", "confirmation_needed", "kill_tripped")
TYPES = ("skill", "plugin", "hook")
MAX_MANIFEST_BYTES = 65536
MAX_INSTRUCTIONS_CHARS = 20000
MAX_HOOK_OUTPUT = 8192
DEFAULT_HOOK_TIMEOUT = 10.0
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_BASE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "USER", "TMPDIR")


class PluginError(Exception):
    pass


def default_plugins_dir():
    data_dir = os.environ.get("DESKDORA_DATA_DIR", os.path.expanduser("~/.local/share/deskdora"))
    return os.path.join(data_dir, "plugins")


def _inside(base, name):
    path = os.path.realpath(os.path.join(base, name))
    return path if path.startswith(os.path.realpath(base) + os.sep) else None


def validate_manifest(raw, folder):
    """Return a cleaned manifest dict, or raise PluginError."""
    if not isinstance(raw, dict):
        raise PluginError("manifest must be an object")
    name = str(raw.get("name") or "")
    if not _NAME_RE.match(name):
        raise PluginError(f"bad name {name!r}: lowercase letters, digits, and hyphens")
    version = str(raw.get("version") or "")
    if not _VERSION_RE.match(version):
        raise PluginError("version must look like 1.2.3")
    kind = str(raw.get("type") or "")
    if kind not in TYPES:
        raise PluginError(f"type must be one of {', '.join(TYPES)}")
    permissions = raw.get("permissions") or []
    if not isinstance(permissions, list) or not all(isinstance(p, str) for p in permissions):
        raise PluginError("permissions must be a list of strings")
    unknown = [p for p in permissions if p not in KNOWN_PERMISSIONS]
    if unknown:
        raise PluginError(f"unknown permissions: {', '.join(unknown)}")
    manifest = {
        "name": name,
        "version": version,
        "type": kind,
        "description": str(raw.get("description") or "")[:500],
        "permissions": list(permissions),
        "folder": folder,
    }

    if kind == "skill":
        if "hook_command" in permissions or raw.get("command"):
            raise PluginError("a skill is instructions only; it cannot declare a command")
        instructions = str(raw.get("instructions") or "")
        path = _inside(folder, instructions) if instructions else None
        if not path or not os.path.isfile(path):
            raise PluginError("instructions must name a file inside the skill folder")
        manifest["instructions_path"] = path
        keywords = raw.get("keywords") or []
        if not isinstance(keywords, list):
            raise PluginError("keywords must be a list")
        manifest["keywords"] = [str(k).lower()[:64] for k in keywords if isinstance(k, str)][:32]
    elif kind == "plugin":
        if "hook_command" in permissions or raw.get("command"):
            raise PluginError("a plugin is declarative; use type hook for a command")
        if raw.get("skills") is not None and not isinstance(raw.get("skills"), list):
            raise PluginError("skills must be a list")
        if raw.get("routines") is not None and not isinstance(raw.get("routines"), list):
            raise PluginError("routines must be a list")
        skills = []
        for entry in raw.get("skills") or []:
            if (
                not isinstance(entry, dict)
                or not entry.get("title")
                or not entry.get("instructions")
            ):
                raise PluginError("each plugin skill needs a title and instructions text")
            skills.append(
                {
                    "title": str(entry["title"])[:120],
                    "instructions": str(entry["instructions"])[:MAX_INSTRUCTIONS_CHARS],
                    "keywords": [
                        str(k).lower()[:64]
                        for k in (
                            entry.get("keywords") if isinstance(entry.get("keywords"), list) else []
                        )
                        if isinstance(k, str)
                    ][:32],
                }
            )
        routines = []
        for entry in raw.get("routines") or []:
            if not isinstance(entry, dict) or not entry.get("name") or not entry.get("goal"):
                raise PluginError("each plugin routine needs a name and a goal")
            routines.append({"name": str(entry["name"])[:120], "goal": str(entry["goal"])[:1000]})
        if not skills and not routines:
            raise PluginError("a plugin must contribute at least one skill or routine")
        manifest["skills"] = skills
        manifest["routines"] = routines
    else:  # hook
        if "hook_command" not in permissions:
            raise PluginError(
                "a hook must declare the hook_command "
                "permission so the user sees what they "
                "are granting"
            )
        event = str(raw.get("event") or "")
        if event not in HOOK_EVENTS:
            raise PluginError(f"event must be one of {', '.join(HOOK_EVENTS)}")
        command = raw.get("command")
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(c, str) and c for c in command)
        ):
            raise PluginError("command must be a non-empty list of strings (no shell)")
        try:
            timeout = float(raw.get("timeout") or DEFAULT_HOOK_TIMEOUT)
        except (TypeError, ValueError):
            raise PluginError("hook timeout must be a number")
        if not 1 <= timeout <= 60:
            raise PluginError("hook timeout must be 1 to 60 seconds")
        manifest.update({"event": event, "command": list(command), "timeout": timeout})
    return manifest


class PluginRegistry:
    """Add-ons on disk plus the user's enable/grant decisions.

    State lives in plugins-state.json next to the folders:
    {"name": {"enabled": true, "granted": ["instructions"]}}.
    An add-on counts as active only when enabled and every declared
    permission has been granted. Granting is the user's explicit
    act; there is no grant-all shortcut in this module.
    """

    def __init__(self, plugins_dir=None):
        self.dir = plugins_dir or default_plugins_dir()
        self.state_path = os.path.join(self.dir, "plugins-state.json")
        self._manifests = None

    # -- discovery --------------------------------------------------
    def discover(self):
        """All add-ons found, valid or not. Reads files, runs nothing."""
        found = []
        try:
            entries = sorted(os.listdir(self.dir))
        except OSError:
            return found
        for entry in entries:
            folder = os.path.join(self.dir, entry)
            manifest_path = os.path.join(folder, "manifest.json")
            if not os.path.isdir(folder) or not os.path.isfile(manifest_path):
                continue
            try:
                if os.path.getsize(manifest_path) > MAX_MANIFEST_BYTES:
                    raise PluginError("manifest too large")
                with open(manifest_path, "rb") as fh:
                    blob = fh.read()
                raw = json.loads(blob.decode("utf-8"))
                manifest = validate_manifest(raw, folder)
                digest = hashlib.sha256(blob)
                if manifest.get("instructions_path"):
                    with open(manifest["instructions_path"], "rb") as fh:
                        digest.update(fh.read(MAX_INSTRUCTIONS_CHARS + 1))
                manifest["manifest_sha256"] = digest.hexdigest()
                manifest["permissions_note"] = (
                    "Permissions are declarative. A hook runs as your user; "
                    "DeskDora does not sandbox network or filesystem access for hooks."
                )
                found.append({"manifest": manifest, "error": ""})
            except Exception as exc:
                found.append({"manifest": None, "folder": folder, "error": str(exc)})
        names = [f["manifest"]["name"] for f in found if f["manifest"]]
        for item in found:
            if item["manifest"] and names.count(item["manifest"]["name"]) > 1:
                item["error"] = "duplicate name; neither copy loads"
                item["manifest"] = None
        self._manifests = {f["manifest"]["name"]: f["manifest"] for f in found if f["manifest"]}
        return found

    def _manifest(self, name):
        if self._manifests is None:
            self.discover()
        manifest = self._manifests.get(name)
        if manifest is None:
            raise PluginError(f"no valid add-on named {name!r}")
        return manifest

    # -- state ------------------------------------------------------
    def _load_state(self):
        try:
            with open(self.state_path) as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_state(self, state):
        os.makedirs(self.dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".plugins-state-", suffix=".tmp")
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(state, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.state_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def enable(self, name, granted_permissions):
        manifest = self._manifest(name)
        granted = {str(p) for p in granted_permissions or []}
        missing = [p for p in manifest["permissions"] if p not in granted]
        if missing:
            raise PluginError(
                f"{name} declares {', '.join(missing)}; enabling "
                "needs the user to grant each declared permission"
            )
        state = self._load_state()
        state[name] = {
            "enabled": True,
            "granted": sorted(granted),
            "manifest_sha256": manifest.get("manifest_sha256", ""),
            "version": manifest["version"],
        }
        self._save_state(state)
        return self.status(name)

    def disable(self, name):
        self._manifest(name)
        state = self._load_state()
        entry = state.get(name) or {}
        entry["enabled"] = False
        state[name] = entry
        self._save_state(state)
        return self.status(name)

    def status(self, name):
        manifest = self._manifest(name)
        entry = self._load_state().get(name) or {}
        granted = set(entry.get("granted") or [])
        hash_ok = bool(entry.get("manifest_sha256")) and entry.get(
            "manifest_sha256"
        ) == manifest.get("manifest_sha256")
        active = (
            bool(entry.get("enabled"))
            and hash_ok
            and all(p in granted for p in manifest["permissions"])
        )
        return {
            "name": name,
            "type": manifest["type"],
            "version": manifest["version"],
            "description": manifest["description"],
            "permissions": manifest["permissions"],
            "enabled": bool(entry.get("enabled")),
            "active": active,
            "manifest_changed": bool(entry.get("enabled")) and not hash_ok,
            "permissions_note": manifest.get("permissions_note", ""),
        }

    def list_all(self):
        out = []
        for item in self.discover():
            if item["manifest"]:
                out.append({**self.status(item["manifest"]["name"]), "error": ""})
            else:
                out.append(
                    {
                        "name": os.path.basename(item["folder"]),
                        "type": "",
                        "version": "",
                        "description": "",
                        "permissions": [],
                        "enabled": False,
                        "active": False,
                        "error": item["error"],
                    }
                )
        return out

    def active_manifests(self, kind=None):
        self.discover()
        return [
            m
            for name, m in self._manifests.items()
            if (kind is None or m["type"] == kind) and self.status(name)["active"]
        ]

    # -- skills -----------------------------------------------------
    def skill_instructions(self, goal=""):
        """Active skill texts, keyword matches first. Plain data for
        the planner to read; loading a skill executes nothing."""
        goal_lower = (goal or "").lower()
        skills = []
        for manifest in self.active_manifests("skill"):
            try:
                with open(manifest["instructions_path"]) as fh:
                    text = fh.read(MAX_INSTRUCTIONS_CHARS + 1)
            except OSError:
                continue
            skills.append(
                {
                    "name": manifest["name"],
                    "instructions": text[:MAX_INSTRUCTIONS_CHARS],
                    "matched": any(k in goal_lower for k in manifest["keywords"]),
                }
            )
        for manifest in self.active_manifests("plugin"):
            for skill in manifest["skills"]:
                skills.append(
                    {
                        "name": f"{manifest['name']}: {skill['title']}",
                        "instructions": skill["instructions"],
                        "matched": any(k in goal_lower for k in skill["keywords"]),
                    }
                )
        skills.sort(key=lambda s: not s["matched"])
        return skills

    def routine_templates(self):
        out = []
        for manifest in self.active_manifests("plugin"):
            for routine in manifest["routines"]:
                out.append({**routine, "source": manifest["name"]})
        return out

    # -- hooks ------------------------------------------------------
    def run_hooks(self, event, payload=None):
        """Run active hooks for one event. Returns one result per
        hook; a hook can observe, never veto: its output is reported
        to the caller and nothing here changes DeskDora's course."""
        if event not in HOOK_EVENTS:
            raise PluginError(f"unknown hook event {event!r}")
        results = []
        for manifest in self.active_manifests("hook"):
            if manifest["event"] != event:
                continue
            results.append(self._run_one_hook(manifest, event, payload))
        return results

    def _run_one_hook(self, manifest, event, payload):
        env = {k: os.environ[k] for k in _BASE_ENV if k in os.environ}
        env["DESKDORA_HOOK_EVENT"] = event
        env["DESKDORA_HOOK_NAME"] = manifest["name"]
        body = json.dumps({"event": event, "payload": payload or {}})
        try:
            proc = subprocess.Popen(
                manifest["command"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                cwd=manifest["folder"],
                start_new_session=True,
            )
            try:
                out, err = proc.communicate(input=body, timeout=manifest["timeout"])
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception as exc:
                    log.warning("hook killpg failed: %s", exc)
                out, err = proc.communicate()
                return {
                    "name": manifest["name"],
                    "ok": False,
                    "returncode": None,
                    "output": (out or "")[:MAX_HOOK_OUTPUT],
                    "error": f"timed out after {manifest['timeout']}s",
                }
            # Output is capped in the result; communicate buffers, so
            # also enforce a hard cap by truncating and flagging.
            truncated = len(out or "") > MAX_HOOK_OUTPUT or len(err or "") > MAX_HOOK_OUTPUT
            return {
                "name": manifest["name"],
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "output": (out or "")[:MAX_HOOK_OUTPUT],
                "error": (err or "")[:MAX_HOOK_OUTPUT],
                "output_truncated": truncated,
            }
        except OSError as exc:
            return {
                "name": manifest["name"],
                "ok": False,
                "returncode": None,
                "output": "",
                "error": str(exc),
            }
