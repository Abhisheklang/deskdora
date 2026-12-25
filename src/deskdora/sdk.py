"""Python SDK for a running DeskDora service.

    from deskdora.sdk import DeskDora

    dd = DeskDora()                      # http://127.0.0.1:8765
    dd.run("open the downloads folder and sort it by size")
    for event in dd.stream_events():
        print(event)

The SDK is a client of the same HTTP API the UI uses, so every
safety rule still applies: a run started here blocks on the same
mandatory confirmations, the money floor, the per-app deny list,
and the kill switch. The SDK cannot approve confirmations at all: approval is a
human-surface action (desktop or paired companion). The SDK can
deny, and stream_events reports that a confirmation is waiting.

Standard library only, like the rest of DeskDora's client code.
"""

from __future__ import annotations
import logging


import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

log = logging.getLogger(__name__)


MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class DeskDoraError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class DeskDora:
    def __init__(self, base_url=None, api_key=None, timeout=30.0, opener=None):
        self.base = (base_url or os.environ.get("DESKDORA_URL", "http://127.0.0.1:8765")).rstrip(
            "/"
        )
        _p = urllib.parse.urlparse(self.base)
        if (
            not (
                (_p.scheme == "https" and _p.hostname)
                or (_p.scheme == "http" and (_p.hostname or "").lower() in _LOOPBACK)
            )
            or _p.username
            or _p.password
        ):
            raise DeskDoraError(
                "DeskDora URL must be https, or http to this machine only, without credentials"
            )
        self.api_key = api_key or os.environ.get("DESKDORA_API_KEY", "")
        self.timeout = timeout
        if opener is not None:
            self._opener = opener
        else:

            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):
                    raise DeskDoraError(
                        "DeskDora service redirected; refusing to follow with credentials"
                    )

            self._opener = urllib.request.build_opener(_NoRedirect()).open

    # -- transport --------------------------------------------------
    def _call(self, method, path, body=None):
        headers = {"Content-Type": "application/json", "X-DeskDora-Client": "api"}
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self._opener(req, timeout=self.timeout) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise DeskDoraError("DeskDora service reply too large")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                _d = json.loads(exc.read(65536).decode("utf-8", "replace"))
                detail = _d.get("detail", "") if isinstance(_d, dict) else ""
            except Exception as _exc:
                log.warning("suppressed error in sdk: %s", _exc)
            raise DeskDoraError(
                f"DeskDora service: HTTP {exc.code}" + (f": {detail}" if detail else ""),
                status=exc.code,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise DeskDoraError(
                f"cannot reach the DeskDora service at {self.base}: {exc}. Is DeskDora running?"
            )
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
            if not isinstance(data, (dict, list)):
                raise DeskDoraError("DeskDora service sent an unexpected reply shape")
            return data
        except json.JSONDecodeError:
            raise DeskDoraError("DeskDora service sent a non-JSON reply")

    # -- runs -------------------------------------------------------
    def status(self):
        return self._call("GET", "/api/status")

    def run(self, goal, planner=None, dry_run=False):
        goal = (goal or "").strip()
        if not goal:
            raise DeskDoraError("goal is required")
        body = {"goal": goal}
        if planner:
            body["planner"] = planner
        if dry_run:
            body["dry_run"] = True
        return self._call("POST", "/api/run", body)

    def kill(self):
        return self._call("POST", "/api/kill")

    def pause(self):
        return self._call("POST", "/api/pause")

    def resume(self):
        return self._call("POST", "/api/resume")

    def runs(self, limit=50):
        return self._call("GET", f"/api/runs?limit={int(limit)}")

    def run_detail(self, run_id):
        quoted = urllib.parse.quote(str(run_id), safe="")
        return self._call("GET", f"/api/runs/{quoted}")

    def diagnostics(self):
        return self._call("GET", "/api/diagnostics")

    def ask(self, question):
        question = (question or "").strip()
        if not question:
            raise DeskDoraError("question is required")
        return self._call("POST", "/api/ask", {"question": question})

    def routines(self):
        return self._call("GET", "/api/routines")

    def run_routine(self, name, params=None):
        quoted = urllib.parse.quote(str(name), safe="")
        body = {"params": params} if params else None
        return self._call("POST", f"/api/routines/{quoted}/run", body)

    # -- confirmations ----------------------------------------------
    def pending_confirmation(self):
        return self.status().get("pending_confirmation")

    def answer_confirmation(self, confirmation_id, approved):
        if approved:
            raise DeskDoraError(
                "the SDK cannot approve a confirmation; approval "
                "happens on the desktop or paired companion")
        quoted = urllib.parse.quote(str(confirmation_id), safe="")
        return self._call("POST", f"/api/confirmations/{quoted}",
                          {"approved": False})

    def approve(self, confirmation_id):
        return self.answer_confirmation(confirmation_id, True)

    def deny(self, confirmation_id):
        return self.answer_confirmation(confirmation_id, False)

    # -- streaming --------------------------------------------------
    def stream_events(
        self,
        run_id=None,
        poll_interval=0.5,
        timeout=None,
        on_confirmation=None,
        sleep=time.sleep,
        clock=time.monotonic,
    ):
        """Yield task events as they happen.

        The service has no push channel for API clients yet, so this
        polls status (and the run log, when run_id is given) and
        yields each new thing once:

          {"kind": "status", "running": ..., "goal": ...}
          {"kind": "confirmation_needed", "confirmation": {...}}
          {"kind": "run_event", "event": {...}}     (run_id only)
          {"kind": "finished", "result": ..., "status": ...}

        on_confirmation, when given, may return False to deny, or
        None/True to leave it for a human. A program cannot
        approve through the SDK.
        """
        if poll_interval is None or poll_interval < 0:
            raise DeskDoraError("poll_interval must be zero or more")
        if timeout is not None and timeout < 0:
            raise DeskDoraError("timeout must be zero or more")
        deadline = None if timeout is None else clock() + timeout
        idle_deadline = clock() + 300 if timeout is None and not run_id else None
        seen_confirmation = None
        seen_events = 0
        last_running = None
        while True:
            if deadline is not None and clock() > deadline:
                yield {"kind": "timeout"}
                return
            status = self.status()
            if not isinstance(status, dict):
                raise DeskDoraError("DeskDora status has an unexpected shape")
            state = status.get("state") if isinstance(status.get("state"), dict) else {}
            running = bool(state.get("running"))
            if running != last_running:
                yield {
                    "kind": "status",
                    "running": running,
                    "goal": state.get("goal", ""),
                    "planner_mode": state.get("planner_mode", ""),
                }
                last_running = running
            pending = (
                status.get("pending_confirmation")
                if isinstance(status.get("pending_confirmation"), dict)
                else None
            )
            if pending and pending.get("id") and pending.get("id") != seen_confirmation:
                seen_confirmation = pending.get("id")
                yield {"kind": "confirmation_needed", "confirmation": pending}
                if on_confirmation is not None:
                    answer = on_confirmation(pending)
                    if answer is False:
                        self.answer_confirmation(pending["id"],
                                                 False)
            if run_id:
                try:
                    detail = self.run_detail(run_id)
                except DeskDoraError:
                    detail = {}
                events = detail.get("events") or []
                for event in events[seen_events:]:
                    yield {"kind": "run_event", "event": event}
                seen_events = max(seen_events, len(events))
            if not running and last_running is False:
                result = state.get("result")
                if (
                    result is not None
                    or run_id
                    or (idle_deadline is not None and clock() > idle_deadline)
                ):
                    yield {
                        "kind": "finished",
                        "result": result,
                        "kill_tripped": bool(status.get("kill_tripped")),
                    }
                    return
            sleep(poll_interval)

    def wait(self, timeout=3600, on_confirmation=None, poll_interval=0.5):
        """Block until the current run finishes; return its result."""
        for event in self.stream_events(
            timeout=timeout, on_confirmation=on_confirmation, poll_interval=poll_interval
        ):
            if event["kind"] == "finished":
                return event["result"]
            if event["kind"] == "timeout":
                raise DeskDoraError("timed out waiting for the run")
        return None
