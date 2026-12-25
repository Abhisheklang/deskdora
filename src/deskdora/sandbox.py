"""Sandboxed virtual desktop: a nested X session with its own home.

Where the tools exist, DeskDora can start a separate desktop
inside the real one: Xephyr (a window on the current display)
when a display is present, otherwise Xvfb (headless).  The
sandbox gets its own home folder under the data directory,
checkpoints snapshot that folder, and a takeover flag tells the
agent to pause while a person drives.  x11vnc, when installed
and enabled, serves the sandbox display on localhost only.

Honesty rules: status never claims running unless the process is
alive, unavailable names the missing tools, and no code path
pretends a desktop exists when it does not.  Starting, stopping,
restoring and takeover are explicit user actions gated by the
server; nothing here starts on its own.
"""
from __future__ import annotations
import logging

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time

log=logging.getLogger(__name__)

TOOL_PACKAGES = {
    "Xephyr": "xserver-xephyr",
    "Xvfb": "xvfb",
    "x11vnc": "x11vnc",
    "openbox": "openbox",
    "fluxbox": "fluxbox",
    "xfce4-session": "xfce4-session",
}
WINDOW_MANAGERS = ("openbox", "fluxbox", "xfce4-session")


class SandboxError(RuntimeError):
    pass


def detect_tools(which=shutil.which):
    return {name: which(name) for name in TOOL_PACKAGES}


def _pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return False
    # A zombie still answers kill(pid, 0); check its state so a
    # dead child is never reported as a running desktop.
    try:
        with open(f"/proc/{int(pid)}/stat") as fh:
            state = fh.read().rsplit(") ", 1)[-1].split()[0]
        return state != "Z"
    except (OSError, IndexError):
        return True


class SandboxDesktop:
    def __init__(self, state_dir, config=None, which=shutil.which,
                 popen=subprocess.Popen, environ=None):
        self.state_dir = state_dir
        self.home = os.path.join(state_dir, "home")
        self.checkpoints_dir = os.path.join(state_dir, "checkpoints")
        self.session_path = os.path.join(state_dir, "session.json")
        cfg = config or {}
        self.screen = cfg.get("screen") or "1280x800"
        self.vnc_enabled = bool(cfg.get("vnc", True))
        self.vnc_port = int(cfg.get("vnc_port") or 5999)
        self._which = which
        self._popen = popen
        self._environ = environ if environ is not None else os.environ
        self._procs = {}

    # -- state ---------------------------------------------------------
    def _session(self):
        try:
            with open(self.session_path) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _save_session(self, session):
        os.makedirs(self.state_dir, exist_ok=True)
        tmp = self.session_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(session, fh, indent=1)
        os.replace(tmp, self.session_path)

    def _backend(self, tools):
        if tools.get("Xephyr") and self._environ.get("DISPLAY"):
            return "xephyr"
        if tools.get("Xvfb"):
            return "xvfb"
        if tools.get("Xephyr"):
            return "xephyr-no-display"
        return ""

    def status(self):
        tools = detect_tools(self._which)
        backend = self._backend(tools)
        session = self._session()
        pid = session.get("pid")
        running = bool(pid and _pid_alive(pid))
        if pid and not running:
            session = {k: v for k, v in session.items()
                       if k not in ("pid", "display", "vnc_pid",
                                    "wm_pid")}
            session["last_exit"] = "sandbox process is not running"
        missing = []
        if not backend or backend == "xephyr-no-display":
            if not tools.get("Xvfb"):
                missing.append("the sandbox display tool (package xvfb)")
            if not tools.get("Xephyr"):
                missing.append("the nested desktop tool (package xserver-xephyr)")
            if backend == "xephyr-no-display":
                missing.append("a desktop session for the nested desktop")
        wm = next((w for w in WINDOW_MANAGERS if tools.get(w)), "")
        return {
            "available": bool(backend) and
            backend != "xephyr-no-display",
            "backend": backend if backend != "xephyr-no-display"
            else "",
            "running": running,
            "display": session.get("display") if running else "",
            "pid": pid if running else None,
            "started_at": session.get("started_at") if running
            else None,
            "takeover": bool(session.get("takeover")),
            "home": self.home,
            "screen": self.screen,
            "tools": {k: bool(v) for k, v in tools.items()},
            "window_manager": wm,
            "missing": missing,
            "vnc": {
                "installed": bool(tools.get("x11vnc")),
                "enabled": self.vnc_enabled,
                "running": bool(running and session.get("vnc_pid")
                                and _pid_alive(session["vnc_pid"])),
                "port": self.vnc_port,
                "url": (f"vnc://127.0.0.1:{self.vnc_port}"
                        if running and session.get("vnc_pid")
                        and _pid_alive(session["vnc_pid"]) else ""),
                "note": "localhost only" if tools.get("x11vnc")
                else "sandbox screen sharing is not installed (package x11vnc)",
            },
            "checkpoints": self.checkpoints(),
            "note": ("" if backend and
                     backend != "xephyr-no-display" else
                     "The sandbox desktop needs one more tool on this "
                     "machine: " + "; ".join(missing) + "."),
        }

    def agent_should_pause(self):
        st = self.status()
        return bool(st["running"] and st["takeover"])

    def env_for_agent(self):
        st = self.status()
        if not st["running"]:
            return None
        return {"DISPLAY": st["display"], "HOME": self.home}

    # -- lifecycle -------------------------------------------------------
    def _free_display(self):
        for n in range(90, 130):
            if not os.path.exists(f"/tmp/.X{n}-lock") and \
                    not os.path.exists(f"/tmp/.X11-unix/X{n}"):
                return n
        raise SandboxError("no free sandbox display is available right now")

    def start(self):
        st = self.status()
        if st["running"]:
            return st
        if not st["available"]:
            raise SandboxError(st["note"] or
                               "sandbox desktop is unavailable")
        tools = detect_tools(self._which)
        os.makedirs(self.home, exist_ok=True)
        os.makedirs(self.checkpoints_dir, exist_ok=True)
        number = self._free_display()
        display = f":{number}"
        width, _, height = self.screen.partition("x")
        if st["backend"] == "xephyr":
            cmd = [tools["Xephyr"], display, "-screen",
                   f"{width}x{height or '800'}x24", "-ac",
                   "-nolisten", "tcp", "-title",
                   "DeskDora sandbox"]
            env = dict(self._environ)
        else:
            cmd = [tools["Xvfb"], display, "-screen", "0",
                   f"{width}x{height or '800'}x24", "-ac",
                   "-nolisten", "tcp"]
            env = dict(self._environ)
            env.pop("DISPLAY", None)
        env["HOME"] = self.home
        log_path = os.path.join(self.state_dir, "sandbox.log")
        log = open(log_path, "ab")
        try:
            proc = self._popen(cmd, env=env, stdout=log,
                               stderr=log, start_new_session=True)
        except OSError as exc:
            log.close()
            raise SandboxError(f"could not start {cmd[0]}: {exc}")
        self._procs["server"] = proc
        # Give the server a moment, then verify it is truly alive.
        # A process that died on startup is an error with its log
        # tail, never a running desktop.
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            if os.path.exists(f"/tmp/.X11-unix/X{number}"):
                break
            time.sleep(0.1)
        if proc.poll() is not None or not _pid_alive(proc.pid):
            tail = ""
            try:
                with open(log_path, "rb") as fh:
                    tail = fh.read()[-400:].decode("utf-8", "replace")
            except OSError as _exc:
                log.warning('suppressed error in sandbox: %s',_exc)
            raise SandboxError(
                f"sandbox server exited during startup. {tail}"
                .strip())
        session = {"pid": proc.pid, "display": display,
                   "backend": st["backend"],
                   "started_at": time.time(), "takeover": False}
        wm = st["window_manager"]
        if wm:
            wm_env = dict(env)
            wm_env["DISPLAY"] = display
            try:
                wm_proc = self._popen(
                    [tools[wm]], env=wm_env, stdout=log,
                    stderr=log, start_new_session=True)
                self._procs["wm"] = wm_proc
                session["wm_pid"] = wm_proc.pid
                session["window_manager"] = wm
            except OSError:
                session["window_manager"] = ""
        if self.vnc_enabled and tools.get("x11vnc"):
            try:
                vnc = self._popen(
                    [tools["x11vnc"], "-display", display,
                     "-localhost", "-rfbport", str(self.vnc_port),
                     "-nopw", "-forever", "-shared", "-quiet"],
                    env=env, stdout=log, stderr=log,
                    start_new_session=True)
                time.sleep(0.3)
                if vnc.poll() is None:
                    self._procs["vnc"] = vnc
                    session["vnc_pid"] = vnc.pid
            except OSError as _exc:
                log.warning('suppressed error in sandbox: %s',_exc)
        log.close()
        self._save_session(session)
        return self.status()

    def stop(self):
        session = self._session()
        stopped = []
        for key in ("vnc_pid", "wm_pid", "pid"):
            pid = session.get(key)
            if pid and _pid_alive(pid):
                try:
                    os.killpg(os.getpgid(int(pid)), signal.SIGTERM)
                except (OSError, ValueError):
                    try:
                        os.kill(int(pid), signal.SIGTERM)
                    except OSError as _exc:
                        log.warning('suppressed error in sandbox: %s',_exc)
                stopped.append(pid)
        deadline = time.time() + 3.0
        while time.time() < deadline and any(
                _pid_alive(p) for p in stopped):
            time.sleep(0.1)
        for pid in stopped:
            if _pid_alive(pid):
                try:
                    os.killpg(os.getpgid(int(pid)), signal.SIGKILL)
                except OSError as _exc:
                    log.warning('suppressed error in sandbox: %s',_exc)
        self._procs.clear()
        self._save_session({"takeover": False,
                            "last_exit": "stopped by user"})
        return self.status()

    def set_takeover(self, on):
        session = self._session()
        session["takeover"] = bool(on)
        self._save_session(session)
        return self.status()

    # -- checkpoints ------------------------------------------------------
    def _checkpoint_path(self, name):
        clean = re.sub(r"[^A-Za-z0-9_.\-]", "-", (name or "").strip())
        clean = clean.strip(".")
        if not clean or clean in (".", ".."):
            raise SandboxError("checkpoint name is required")
        path = os.path.join(self.checkpoints_dir, clean)
        if os.path.dirname(os.path.realpath(path)) != \
                os.path.realpath(self.checkpoints_dir):
            raise SandboxError("checkpoint name escapes its folder")
        return clean, path

    def checkpoints(self):
        out = []
        if os.path.isdir(self.checkpoints_dir):
            for name in sorted(os.listdir(self.checkpoints_dir)):
                manifest = os.path.join(self.checkpoints_dir, name,
                                        "manifest.json")
                entry = {"name": name}
                try:
                    with open(manifest) as fh:
                        entry.update(json.load(fh))
                except (OSError, ValueError):
                    entry["manifest"] = "missing"
                out.append(entry)
        return out

    def checkpoint(self, name):
        clean, path = self._checkpoint_path(name)
        if os.path.exists(path):
            raise SandboxError(f"checkpoint {clean} already exists")
        os.makedirs(self.home, exist_ok=True)
        files, total = [], 0
        dest_home = os.path.join(path, "home")
        shutil.copytree(self.home, dest_home)
        for root, _dirs, names in os.walk(dest_home):
            for fname in sorted(names):
                fpath = os.path.join(root, fname)
                rel = os.path.relpath(fpath, dest_home)
                size = os.path.getsize(fpath)
                digest = hashlib.sha256()
                with open(fpath, "rb") as fh:
                    for block in iter(lambda: fh.read(65536), b""):
                        digest.update(block)
                files.append({"path": rel, "bytes": size,
                              "sha256": digest.hexdigest()})
                total += size
        manifest = {"name": clean, "created_at": time.time(),
                    "file_count": len(files), "bytes": total,
                    "files": files}
        with open(os.path.join(path, "manifest.json"), "w") as fh:
            json.dump(manifest, fh, indent=1)
        return {k: manifest[k] for k in
                ("name", "created_at", "file_count", "bytes")}

    def restore(self, name):
        clean, path = self._checkpoint_path(name)
        src_home = os.path.join(path, "home")
        if not os.path.isdir(src_home):
            raise SandboxError(f"no checkpoint named {clean}")
        if self.status()["running"]:
            raise SandboxError(
                "stop the sandbox desktop before restoring a "
                "checkpoint")
        # Verify the snapshot before touching the live home.
        try:
            with open(os.path.join(path, "manifest.json")) as fh:
                manifest = json.load(fh)
        except (OSError, ValueError):
            manifest = {"files": []}
        for entry in manifest.get("files") or []:
            fpath = os.path.join(src_home, entry["path"])
            if not os.path.isfile(fpath):
                raise SandboxError(
                    f"checkpoint file missing: {entry['path']}")
            digest = hashlib.sha256()
            with open(fpath, "rb") as fh:
                for block in iter(lambda: fh.read(65536), b""):
                    digest.update(block)
            if digest.hexdigest() != entry.get("sha256"):
                raise SandboxError(
                    f"checkpoint file changed since snapshot: "
                    f"{entry['path']}")
        aside = ""
        if os.path.isdir(self.home) and os.listdir(self.home):
            aside = os.path.join(
                self.state_dir,
                f"pre-restore-{time.strftime('%Y%m%d-%H%M%S')}")
            shutil.move(self.home, aside)
        elif os.path.isdir(self.home):
            shutil.rmtree(self.home)
        shutil.copytree(src_home, self.home)
        return {"restored": clean, "previous_home_kept_at": aside,
                "status": self.status()}

    def delete_checkpoint(self, name):
        clean, path = self._checkpoint_path(name)
        if not os.path.isdir(path):
            raise SandboxError(f"no checkpoint named {clean}")
        shutil.rmtree(path)
        return {"deleted": clean}


def takeover_active(state_dir):
    """Cheap check for the agent loop: is a person driving the
    sandbox right now?"""
    try:
        with open(os.path.join(state_dir, "session.json")) as fh:
            session = json.load(fh)
    except (OSError, ValueError):
        return False
    return bool(session.get("takeover")
                and session.get("pid")
                and _pid_alive(session["pid"]))
