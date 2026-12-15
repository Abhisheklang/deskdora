"""Python SDK for a running DeskDora service.

    from deskdora.sdk import DeskDora

    dd = DeskDora()                      # http://127.0.0.1:8765
    dd.run("open the downloads folder and sort it by size")
    for event in dd.stream_events():
        print(event)

The SDK is a client of the same HTTP API the UI uses, so every
safety rule still applies: a run started here blocks on the same
mandatory confirmations, the money floor, the per-app deny list,
and the kill switch. The SDK cannot approve its own confirmations
unless the calling program passes an explicit confirmation handler,
and that handler is the program author's decision, shown to them
in their own code. With no handler, stream_events just reports
that a confirmation is waiting.

Standard library only, like the rest of DeskDora's client code.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request


class DeskDoraError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class DeskDora:
    def __init__(self, base_url=None, api_key=None, timeout=30.0,
                 opener=None):
        self.base = (base_url or os.environ.get(
            "DESKDORA_URL", "http://127.0.0.1:8765")).rstrip("/")
        self.api_key = api_key or os.environ.get("DESKDORA_API_KEY", "")
        self.timeout = timeout
        self._opener = opener or urllib.request.urlopen

    # -- transport --------------------------------------------------
    def _call(self, method, path, body=None):
        headers = {"Content-Type": "application/json",
                   "X-DeskDora-Client": "api"}
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with self._opener(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(
                    exc.read().decode("utf-8", "replace")).get(
                        "detail", "")
            except Exception:
                pass
            raise DeskDoraError(
                f"DeskDora service: HTTP {exc.code}"
                + (f": {detail}" if detail else ""), status=exc.code)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise DeskDoraError(
                f"cannot reach the DeskDora service at {self.base}: "
                f"{exc}. Is DeskDora running?")
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8", "replace"))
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
        quoted = urllib.parse.quote(str(confirmation_id), safe="")
        return self._call("POST", f"/api/confirmations/{quoted}",
                          {"approved": bool(approved)})

    def approve(self, confirmation_id):
        return self.answer_confirmation(confirmation_id, True)

    def deny(self, confirmation_id):
        return self.answer_confirmation(confirmation_id, False)

    # -- streaming --------------------------------------------------
    def stream_events(self, run_id=None, poll_interval=0.5,
                      timeout=None, on_confirmation=None,
                      sleep=time.sleep, clock=time.monotonic):
        """Yield task events as they happen.

        The service has no push channel for API clients yet, so this
        polls status (and the run log, when run_id is given) and
        yields each new thing once:

          {"kind": "status", "running": ..., "goal": ...}
          {"kind": "confirmation_needed", "confirmation": {...}}
          {"kind": "run_event", "event": {...}}     (run_id only)
          {"kind": "finished", "result": ..., "status": ...}

        on_confirmation, when given, is called with the pending
        confirmation and may return True or False to answer it, or
        None to leave it for a human. Returning an answer is the
        calling program taking responsibility for that decision;
        the default leaves every confirmation to a human.
        """
        deadline = None if timeout is None else clock() + timeout
        seen_confirmation = None
        seen_events = 0
        last_running = None
        while True:
            if deadline is not None and clock() > deadline:
                yield {"kind": "timeout"}
                return
            status = self.status()
            state = status.get("state") or {}
            running = bool(state.get("running"))
            if running != last_running:
                yield {"kind": "status", "running": running,
                       "goal": state.get("goal", ""),
                       "planner_mode": state.get("planner_mode", "")}
                last_running = running
            pending = status.get("pending_confirmation")
            if pending and pending.get("id") != seen_confirmation:
                seen_confirmation = pending.get("id")
                yield {"kind": "confirmation_needed",
                       "confirmation": pending}
                if on_confirmation is not None:
                    answer = on_confirmation(pending)
                    if answer is not None:
                        self.answer_confirmation(pending["id"],
                                                 bool(answer))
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
                if result is not None or run_id:
                    yield {"kind": "finished", "result": result,
                           "kill_tripped": bool(
                               status.get("kill_tripped"))}
                    return
            sleep(poll_interval)

    def wait(self, timeout=None, on_confirmation=None,
             poll_interval=0.5):
        """Block until the current run finishes; return its result."""
        for event in self.stream_events(
                timeout=timeout, on_confirmation=on_confirmation,
                poll_interval=poll_interval):
            if event["kind"] == "finished":
                return event["result"]
            if event["kind"] == "timeout":
                raise DeskDoraError("timed out waiting for the run")
        return None
