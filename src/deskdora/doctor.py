"""Doctor: one command that says what is wrong and what to do.

Each check is measured at call time and reports ok, warn, or fail
with a plain detail and, where there is one, the fix. The doctor
changes nothing permanent and touches the network only when asked
(service and Ollama probes are loopback; the update check is off
unless requested).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import urllib.error
import urllib.request

from . import __version__, credentials, diagnostics
from .mcp_client import load_config as load_mcp_config, McpError
from .plugins import PluginRegistry


def _check(name, status, detail, fix=""):
    return {"name": name, "status": status, "detail": detail,
            "fix": fix}


def _data_dir():
    return os.environ.get(
        "DESKDORA_DATA_DIR",
        os.path.expanduser("~/.local/share/deskdora"))


def _probe(url, timeout=2.0, opener=None):
    opener = opener or urllib.request.urlopen
    try:
        with opener(url, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return None


def run_doctor(service_url="http://127.0.0.1:8765",
               ollama_url="http://127.0.0.1:11434",
               check_updates=False, opener=None, env=None):
    env = env if env is not None else os.environ
    checks = []

    version = sys.version_info
    checks.append(_check(
        "Python", "ok" if version >= (3, 10) else "fail",
        f"{version.major}.{version.minor}.{version.micro}",
        "" if version >= (3, 10) else "DeskDora needs Python 3.10+"))
    checks.append(_check("DeskDora version", "ok", __version__))

    sess = diagnostics.session_info(env)
    if sess["type"] == "unknown":
        checks.append(_check(
            "Desktop session", "warn",
            "no DISPLAY or WAYLAND_DISPLAY in this environment",
            "run the doctor from a terminal inside your desktop "
            "session to check the real one"))
    else:
        checks.append(_check(
            "Desktop session", "ok",
            f"{sess['type']}, desktop {sess['desktop'] or 'unknown'}"))

    try:
        import pyatspi  # noqa: F401
        checks.append(_check("Accessibility (pyatspi)", "ok",
                             "importable"))
    except Exception:
        checks.append(_check(
            "Accessibility (pyatspi)", "fail",
            "pyatspi is not importable, so DeskDora cannot read "
            "the screen",
            "install the system package: sudo apt install "
            "python3-pyatspi"))

    data_dir = _data_dir()
    try:
        if not os.path.isdir(data_dir):
            raise OSError("directory does not exist yet")
        probe = os.path.join(data_dir, ".doctor-probe")
        with open(probe, "w") as fh:
            fh.write("ok")
        os.unlink(probe)
        free_gb = shutil.disk_usage(data_dir).free / 1e9
        checks.append(_check(
            "Data directory", "ok" if free_gb > 0.1 else "warn",
            f"{data_dir} writable, {free_gb:.1f} GB free",
            "" if free_gb > 0.1 else "free up disk space"))
    except OSError as exc:
        checks.append(_check("Data directory", "fail",
                             f"{data_dir}: {exc}",
                             "check the directory exists and is "
                             "writable by your user"))

    config_path = os.path.join(data_dir, "config.json")
    if not os.path.exists(config_path):
        checks.append(_check("Config", "warn",
                             "no config yet; first-run setup has "
                             "not been done",
                             "start DeskDora and finish setup"))
    else:
        try:
            with open(config_path) as fh:
                json.load(fh)
            checks.append(_check("Config", "ok",
                                 f"{config_path} parses"))
        except (OSError, json.JSONDecodeError) as exc:
            checks.append(_check("Config", "fail",
                                 f"{config_path}: {exc}",
                                 "fix the JSON or move the file "
                                 "aside and redo setup"))

    status = _probe(service_url.rstrip("/") + "/api/status",
                    opener=opener)
    checks.append(_check(
        "DeskDora service", "ok" if status == 200 else "warn",
        f"{service_url} answered" if status == 200
        else f"nothing answered at {service_url}",
        "" if status == 200 else "start it with: deskdora serve"))

    status = _probe(ollama_url.rstrip("/") + "/api/tags",
                    opener=opener)
    checks.append(_check(
        "Ollama (local planner)", "ok" if status == 200 else "warn",
        f"{ollama_url} answered" if status == 200
        else f"nothing answered at {ollama_url}; the built-in "
             "planner still works",
        "" if status == 200 else "install Ollama or ignore this "
                                 "if you use another planner"))

    try:
        servers = load_mcp_config()
        enabled = [s.name for s in servers if s.enabled]
        checks.append(_check(
            "MCP client config", "ok",
            f"{len(servers)} server(s) configured, "
            f"{len(enabled)} enabled"
            + (f": {', '.join(enabled)}" if enabled else "")))
    except McpError as exc:
        checks.append(_check("MCP client config", "fail", str(exc),
                             "fix mcp-servers.json in the data "
                             "directory"))

    registry = PluginRegistry()
    addons = registry.list_all()
    broken = [a for a in addons if a["error"]]
    active = [a["name"] for a in addons if a["active"]]
    checks.append(_check(
        "Skills, plugins, hooks",
        "warn" if broken else "ok",
        f"{len(addons)} found, {len(active)} active"
        + (f"; broken: {', '.join(a['name'] for a in broken)}"
           if broken else ""),
        "check the broken manifests" if broken else ""))

    report = credentials.backend_report()
    checks.append(_check(
        "Credential storage", "ok" if report["ok"] else "warn",
        f"{report['backend']}: {report['detail']}",
        "" if report["ok"] else "install python3-keyring for the "
                                "system keyring"))

    if check_updates:
        from .updater import check_for_update, UpdateError
        try:
            info = check_for_update(opener=opener)
            checks.append(_check(
                "Update", "warn" if info["update_available"] else "ok",
                f"latest release {info['latest']}, running "
                f"{info['current']}",
                "run: deskdora update-check" if
                info["update_available"] else ""))
        except UpdateError as exc:
            checks.append(_check("Update", "warn", str(exc)))

    worst = "ok"
    for check in checks:
        if check["status"] == "fail":
            worst = "fail"
        elif check["status"] == "warn" and worst == "ok":
            worst = "warn"
    return {"status": worst, "checks": checks}


def format_text(report):
    marks = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
    lines = ["DeskDora doctor"]
    for check in report["checks"]:
        lines.append(f"[{marks[check['status']]}] {check['name']}: "
                     f"{check['detail']}")
        if check["fix"]:
            lines.append(f"       fix: {check['fix']}")
    return "\n".join(lines)
