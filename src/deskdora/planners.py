"""Planners: turn a goal + observation into a validated list of steps.

The implementations share one step schema and one validator:

* ``OllamaPlanner`` - a local LLM (via Ollama) writes the plan as JSON.
  Output is never trusted: every plan passes the same allow-list
  validation before a single action runs.
* Cloud planners (v3.1) - ``OpenAICompatiblePlanner`` (OpenAI and
  DeepSeek) and ``GeminiPlanner`` use the user's own API key, only
  when the user opts in and selects one.  Off by default.
  Same prompts, same validator, same badging.
* ``BuiltinPlanner`` - a deterministic, rule-based planner with a small
  documented command grammar plus task skills.  It needs no model at
  all, which keeps DeskDora fully testable offline and on modest
  hardware.  The active planner is recorded in every run log and shown
  in the UI - no silent substitution.

Step schema (all steps are dicts):
  {"action": "launch", "command": "thunar /home/user/Downloads"}
  {"action": "click", "element": 12}
  {"action": "click", "target": {"role": "push button",
                                 "name_contains": "Save", "nth": 0}}
  {"action": "type", "text": "hello", "target": {...optional...}}
  {"action": "key", "key": "ctrl+s", "context": "files"?}
  {"action": "scroll", "direction": "down", "target": {...optional...}}
  {"action": "wait", "seconds": 1.0}
  {"action": "extract", "pattern": "capital is (\\w+)", "name": "capital"}
  {"action": "read_clipboard", "name": "clipboard"}
  {"action": "build_sheet", "source": "clipboard", "save_as": "report"}
  {"action": "done", "answer": "..."} / {"action": "fail", "reason": "..."}

``target`` queries are resolved against a *fresh* observation at execution
time, so plans stay valid while windows move and dialogs appear.
``build_sheet`` is a documented macro: it expands, at execution time,
into primitive click/type/key sub-steps (each one logged) that enter a
clipboard table into a spreadsheet grid - the table contents cannot be
known at plan time, so the expansion has to happen in the executor.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
import urllib.error

ALLOWED_ACTIONS = {
    "launch", "click", "double_click", "click_at", "type", "key", "scroll",
    "wait", "extract", "read_clipboard", "build_sheet", "done", "fail",
    "mcp_tool", "browser_goto",
    # Command-language and mode verbs (guide / drive / background).
    "open", "move", "right_click", "middle_click", "right_click_at",
    "middle_click_at", "multi_click_at", "drag", "hold_key",
    "release_key", "hold_button", "release_button", "release_all",
    "click_element", "press_element", "type_element", "focus_element",
    "scroll_element", "set_value", "toggle", "inspect", "say",
    "point", "draw", "erase", "clear", "answer", "ask", "note",
    "task_add", "task_activate", "task_done", "copy_region",
}
TARGET_KEYS = {"role", "name_contains", "exact_name", "label_contains",
               "app_contains", "nth"}


class PlanError(ValueError):
    pass


TARGET_TEXT_KEYS = ("role", "name_contains", "exact_name",
                    "label_contains", "app_contains")


_BRACE_QUANTIFIER = re.compile(r"\{(\d+)(?:,(\d*))?\}")


def _quantifier_repeat_many(pattern, i):
    """If a quantifier starts at pattern[i], return (end, repeat_many):
    end is the index just past it, repeat_many says whether it can
    repeat its target two or more times.  None if no quantifier
    starts there (a bare { that is not a quantifier is literal)."""
    ch = pattern[i]
    if ch in "*+":
        return i + 1, True
    if ch == "?":
        return i + 1, False
    if ch == "{":
        m = _BRACE_QUANTIFIER.match(pattern, i)
        if not m:
            return None
        first, second = m.group(1), m.group(2)
        if second is None:
            return m.end(), int(first) >= 2
        if second == "":
            return m.end(), True
        return m.end(), int(second) >= 2
    return None


def _has_nested_quantifier(pattern):
    """True for the catastrophic-backtracking shape: a group that
    contains a quantifier is itself repeated two or more times,
    e.g. (a+)+ or (x|y+)*.  A single optional group such as
    (?:\\.[0-9]{2})? is fine - it cannot re-partition its input.
    Escapes and character classes are honoured, so quantifier
    characters used literally never count."""
    # One frame per open group; inner_q records whether a quantifier
    # has appeared directly inside that group.
    frames = [{"inner_q": False}]
    prev_closed_inner = None   # inner_q of the just-closed group
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            prev_closed_inner = None
            continue
        if ch == "[":
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            while i < n and pattern[i] != "]":
                i += 2 if pattern[i] == "\\" else 1
            i += 1
            prev_closed_inner = None
            continue
        if pattern.startswith("(?#", i):
            end = pattern.find(")", i + 3)
            i = n if end == -1 else end + 1
            prev_closed_inner = None
            continue
        if ch == "(":
            frames.append({"inner_q": False})
            prev_closed_inner = None
            i += 1
            # Skip a group prefix ((?:, (?=, (?P<name>, (?flags: ...)
            # so its characters are never mistaken for quantifiers.
            if i < n and pattern[i] == "?":
                j = i + 1
                if j < n and pattern[j] == "P":
                    end = pattern.find(">", j)
                    i = n if end == -1 else end + 1
                elif j < n and pattern[j] in "=!":
                    i = j + 1
                elif j < n and pattern[j] == "<":
                    if j + 1 < n and pattern[j + 1] in "=!":
                        i = j + 2
                    else:
                        end = pattern.find(">", j)
                        i = n if end == -1 else end + 1
                else:
                    end = j
                    while end < n and (pattern[end].isalpha()
                                       or pattern[end] == "-"):
                        end += 1
                    if end < n and pattern[end] == ")":
                        # (?flags) with no body: not a group at all.
                        frames.pop()
                        i = end + 1
                    else:
                        i = end + 1 if end < n else end
            continue
        if ch == ")":
            frame = frames.pop() if len(frames) > 1 \
                else {"inner_q": False}
            # A group contains every quantifier inside it, nested
            # groups included: ((a+))+ is the same shape as (a+)+.
            if frames:
                frames[-1]["inner_q"] = frames[-1]["inner_q"] \
                    or frame["inner_q"]
            prev_closed_inner = frame["inner_q"]
            i += 1
            continue
        quant = _quantifier_repeat_many(pattern, i) \
            if ch in "*+?{" else None
        if quant is not None:
            end, repeat_many = quant
            if repeat_many and prev_closed_inner:
                return True
            frames[-1]["inner_q"] = True
            i = end
            if i < n and pattern[i] in "?+":   # lazy / possessive mark
                i += 1
            prev_closed_inner = None
            continue
        prev_closed_inner = None
        i += 1
    return False


def extract_pattern_problem(pattern):
    """Why an extract pattern is unsafe to run, or None if it is
    fine.  Extract patterns come from the user's chosen planner,
    not from the user directly, so a pathological pattern must not
    be able to hang the agent thread (EXTRACT-REGEX): reject
    patterns that do not compile and nested-quantifier patterns
    outright; the executor additionally runs what passes under a
    wall-clock budget."""
    try:
        re.compile(pattern)
    except re.error as exc:
        return f"bad regex: {exc}"
    if _has_nested_quantifier(pattern):
        return ("extract pattern has nested quantifiers, which can "
                "backtrack catastrophically; rewrite it without a "
                "quantifier inside a repeated group")
    return None


def _check_target(target, where):
    if not isinstance(target, dict):
        raise PlanError(f"{where}: target must be an object")
    unknown = set(target) - TARGET_KEYS
    if unknown:
        raise PlanError(
            f"{where}: unknown target keys "
            f"{sorted(unknown, key=repr)}")
    # The name fields are matched as text downstream (autonomy
    # and the classifier call .lower() on them): a typed value
    # like {"name_contains": 123} must be refused HERE with a
    # PlanError, not crash the run later (DD-A4).
    for key in TARGET_TEXT_KEYS:
        if key in target and not isinstance(target[key], str):
            raise PlanError(f"{where}: target.{key} must be a string")
    if "nth" in target and (not isinstance(target["nth"], int)
                            or isinstance(target["nth"], bool)):
        raise PlanError(f"{where}: target.nth must be an int")


MAX_TYPE_TEXT = 10000


def validate_plan(plan, element_count=None):
    """Raise PlanError unless the plan is a list of well-formed steps
    using only allow-listed actions.  Returns the plan unchanged."""
    if not isinstance(plan, list) or not plan:
        raise PlanError("plan must be a non-empty list of steps")
    if len(plan) > 1000:
        raise PlanError("plan too long (>1000 steps)")
    for i, step in enumerate(plan):
        where = f"step {i}"
        if not isinstance(step, dict):
            raise PlanError(f"{where}: step must be an object")
        action = step.get("action")
        # A non-string action (a list or dict from a planner's
        # JSON) must be refused with PlanError: the bare set
        # membership test raises TypeError on unhashable values
        # instead (DD-A4).
        if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
            raise PlanError(f"{where}: action {action!r} is not allow-listed")
        if action == "launch":
            if not isinstance(step.get("command"), str) or not step["command"].strip():
                raise PlanError(f"{where}: launch needs a non-empty command")
            # Launch runs without a shell (actions.launch uses an
            # argv list), so shell syntax has no legitimate use in a
            # launch command - reject it at validation time instead
            # of letting it through as inert-looking arguments.
            if any(ch in step["command"] for ch in ";&|`$()<>\n\r"):
                raise PlanError(
                    f"{where}: launch command contains shell "
                    "metacharacters, which are not allowed")
        elif action in ("click", "double_click"):
            if "element" in step:
                idx = step["element"]
                if not isinstance(idx, int) or isinstance(idx, bool) \
                        or idx < 0:
                    raise PlanError(f"{where}: element must be a non-negative int")
                if element_count is not None and idx >= element_count:
                    raise PlanError(f"{where}: element {idx} out of range")
            elif "target" in step:
                _check_target(step["target"], where)
            else:
                raise PlanError(f"{where}: click needs element or target")
        elif action == "click_at":
            for axis in ("x", "y"):
                v = step.get(axis)
                if not isinstance(v, int) or isinstance(v, bool) \
                        or not (0 <= v <= 10000):
                    raise PlanError(f"{where}: click_at needs int {axis} in 0..10000")
        elif action == "type":
            if not isinstance(step.get("text"), str):
                raise PlanError(f"{where}: type needs text (string)")
            if len(step["text"]) > MAX_TYPE_TEXT:
                raise PlanError(
                    f"{where}: type text too long (>{MAX_TYPE_TEXT} chars)")
            if "target" in step:
                _check_target(step["target"], where)
        elif action == "key":
            if not isinstance(step.get("key"), str) or not step["key"]:
                raise PlanError(f"{where}: key needs a key combo string")
        elif action == "scroll":
            if step.get("direction", "down") not in (
                    "up", "down", "left", "right"):
                raise PlanError(
                    f"{where}: scroll direction must be "
                    "up|down|left|right")
            if "target" in step:
                _check_target(step["target"], where)
        elif action == "wait":
            secs = step.get("seconds", 1)
            if not isinstance(secs, (int, float)) \
                    or isinstance(secs, bool) or not (0 <= secs <= 30):
                raise PlanError(f"{where}: wait seconds must be 0..30")
        elif action == "extract":
            pattern = step.get("pattern")
            if not isinstance(pattern, str) or not pattern:
                raise PlanError(f"{where}: extract needs a pattern")
            problem = extract_pattern_problem(pattern)
            if problem:
                raise PlanError(f"{where}: {problem}")
        elif action == "build_sheet":
            if step.get("source") != "clipboard":
                raise PlanError(f"{where}: build_sheet source must be 'clipboard'")
            if not isinstance(step.get("save_as"), str) or not step["save_as"]:
                raise PlanError(f"{where}: build_sheet needs save_as")
        elif action == "mcp_tool":
            for field in ("server", "tool"):
                if not isinstance(step.get(field), str) \
                        or not step[field].strip():
                    raise PlanError(
                        f"{where}: mcp_tool needs a {field} name")
            args = step.get("arguments", {})
            if not isinstance(args, dict):
                raise PlanError(
                    f"{where}: mcp_tool arguments must be an object")
            try:
                encoded = json.dumps(args)
            except (TypeError, ValueError):
                raise PlanError(
                    f"{where}: mcp_tool arguments are not JSON values")
            if len(encoded) > 65536:
                raise PlanError(f"{where}: mcp_tool arguments too large")
        elif action == "browser_goto":
            url = step.get("url")
            if not isinstance(url, str) or not url.strip():
                raise PlanError(f"{where}: browser_goto needs a url")
            from urllib.parse import urlparse
            if urlparse(url).scheme.lower() not in (
                    "http", "https", "file", "data", "about"):
                raise PlanError(
                    f"{where}: browser_goto url scheme is not allowed")
        elif action in ("right_click_at", "middle_click_at",
                        "multi_click_at", "move", "point"):
            for axis in ("x", "y"):
                if axis in step:
                    v = step[axis]
                    if not isinstance(v, int) or isinstance(v, bool) \
                            or not (0 <= v <= 10000):
                        raise PlanError(
                            f"{where}: {action} needs int {axis} "
                            "in 0..10000")
            if action != "point" and not step.get("at_pointer") \
                    and ("x" not in step or "y" not in step):
                raise PlanError(f"{where}: {action} needs x and y")
        elif action == "drag":
            for axis in ("x1", "y1", "x2", "y2"):
                v = step.get(axis)
                if not isinstance(v, int) or isinstance(v, bool) \
                        or not (0 <= v <= 10000):
                    raise PlanError(
                        f"{where}: drag needs int {axis} in 0..10000")
        elif action in ("click_element", "press_element",
                        "focus_element", "scroll_element", "toggle"):
            if "element" in step:
                idx = step["element"]
                if not isinstance(idx, int) or isinstance(idx, bool) \
                        or idx < 0:
                    raise PlanError(
                        f"{where}: element must be a non-negative int")
                if element_count is not None and idx >= element_count:
                    raise PlanError(
                        f"{where}: element {idx} out of range")
            elif "target" in step:
                _check_target(step["target"], where)
            else:
                raise PlanError(
                    f"{where}: {action} needs element or target")
        elif action in ("type_element", "set_value"):
            if not isinstance(step.get("text"), str):
                raise PlanError(f"{where}: {action} needs text")
            if len(step["text"]) > MAX_TYPE_TEXT:
                raise PlanError(f"{where}: text too long")
            if "target" in step:
                _check_target(step["target"], where)
        elif action in ("hold_key", "release_key"):
            if not isinstance(step.get("key"), str) or not step["key"]:
                raise PlanError(f"{where}: {action} needs a key")
        elif action in ("open",):
            name = step.get("name") or step.get("command")
            if not isinstance(name, str) or not name.strip():
                raise PlanError(f"{where}: open needs a name")
            if any(ch in name for ch in ";&|`$()<>\n\r"):
                raise PlanError(
                    f"{where}: open name contains shell "
                    "metacharacters, which are not allowed")
        elif action in ("say", "answer", "note", "task_add", "ask"):
            text = step.get("text") or step.get("answer") or ""
            if not isinstance(text, str) or len(text) > 4000:
                raise PlanError(
                    f"{where}: {action} text must be at most "
                    "4000 chars")
        elif action == "draw":
            if not isinstance(step.get("shape"), str) \
                    or not step["shape"]:
                raise PlanError(f"{where}: draw needs a shape")
        elif action == "scroll":
            pass
        elif action == "fail":
            if not isinstance(step.get("reason"), str):
                raise PlanError(f"{where}: fail needs a reason")
    return plan


# --------------------------------------------------------------------------
# Ollama planner
# --------------------------------------------------------------------------

SYSTEM_PROMPT = """You are the planner of DeskDora, a desktop agent.
Given a goal and a numbered list of on-screen elements, reply with ONLY a
JSON array of step objects - no prose, no markdown. Each step is a JSON
object with an "action" field, using exactly these shapes:
{"action": "launch", "command": "xfce4-terminal"}
{"action": "click", "element": 12}            (the element's [number])
{"action": "click_at", "x": 100, "y": 200}    (only when no element fits)
{"action": "type", "text": "hello"}
{"action": "key", "key": "Return"}
{"action": "scroll", "direction": "down"}
{"action": "wait", "seconds": 1}
{"action": "extract", "pattern": "Capital: ([A-Za-z]+)", "name": "capital"}
{"action": "mcp_tool", "server": "name", "tool": "tool_name", "arguments": {}}  (only tools listed below)
{"action": "browser_goto", "url": "https://example.com"}  (opens a page in the controlled browser)
{"action": "done", "answer": "what was accomplished"}
{"action": "fail", "reason": "why the goal cannot be done"}
Keep plans short. Always end with a done or fail step.

Example - goal "Open the terminal":
[{"action": "launch", "command": "xfce4-terminal"}, {"action": "wait", "seconds": 2}, {"action": "done", "answer": "Terminal opened"}]"""


class OllamaPlanner:
    name = "ollama"

    def __init__(self, model="qwen2.5:1.5b", host="http://127.0.0.1:11434",
                 timeout=300, memory=None):
        self.model = model
        self.host = host.rstrip("/")
        self.timeout = timeout
        self.memory = memory
        self.extra_context = ""

    def available(self):
        try:
            req = urllib.request.Request(self.host + "/api/tags")
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.load(resp)
            return any(m.get("name", "").split(":")[0] == self.model.split(":")[0]
                       for m in data.get("models", []))
        except Exception:
            return False

    def complete_text(self, system, user):
        """Free-form completion via the local model (ask/describe
        helpers).  Raises PlanError when Ollama is unreachable."""
        body = {"model": self.model, "stream": False,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}]}
        req = urllib.request.Request(
            self.host + "/api/chat",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.load(resp)
            return data["message"]["content"]
        except Exception as exc:
            raise PlanError(f"Ollama completion failed: {exc}")

    def plan(self, goal, observation, history=None):
        user = _user_prompt(goal, observation, self.memory, history,
                            getattr(self, "extra_context", ""))
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "format": "json",
            # A step plan never needs thousands of tokens; capping
            # generation keeps a small model from rambling past the
            # request timeout instead of finishing its JSON.
            "options": {"temperature": 0.1, "num_predict": 1024},
        }
        req = urllib.request.Request(
            self.host + "/api/chat",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.load(resp)
        except (urllib.error.URLError, TimeoutError) as exc:
            raise PlanError(f"Ollama unreachable or timed out: {exc}")
        content = data.get("message", {}).get("content", "")
        plan = _extract_json_plan(content)
        return validate_plan(plan, element_count=len(observation.elements))

    def plan_stream(self, goal, observation, history=None):
        """Yield validated steps as the model streams them, so the
        first action can run while later steps are still being
        written. Each step passes the same validator before it is
        yielded; nothing unvalidated reaches the executor."""
        from .realtime import IncrementalPlanParser
        user = _user_prompt(goal, observation, self.memory, history,
                            getattr(self, "extra_context", ""))
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ],
            "stream": True,
            "format": "json",
            "options": {"temperature": 0.1, "num_predict": 1024},
        }
        req = urllib.request.Request(
            self.host + "/api/chat",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        parser = IncrementalPlanParser(
            element_count=len(observation.elements))
        emitted = 0
        try:
            resp = urllib.request.urlopen(req, timeout=self.timeout)
        except (urllib.error.URLError, TimeoutError) as exc:
            raise PlanError(f"Ollama unreachable or timed out: {exc}")
        with resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except ValueError:
                    continue
                content = (chunk.get("message") or {}).get(
                    "content", "")
                for step in parser.feed(content):
                    emitted += 1
                    yield step
        if parser.rejected:
            raise PlanError(
                "streamed plan had invalid steps: "
                + "; ".join(r["reason"]
                            for r in parser.rejected[:3]))
        if not emitted:
            raise PlanError("Ollama streamed no plan steps")

    def pull(self, model=None):
        """Stream a model download (Ollama POST /api/pull).

        Yields Ollama's progress events as dicts, in order: status
        lines ("pulling manifest", "downloading", ...), layer
        lines carrying total/completed byte counts, and a final
        {"status": "success"}.  Raises PlanError when Ollama is
        unreachable or answers with an error, so the caller can
        show the failure instead of hanging on a dead stream.
        """
        name = (model or self.model or "").strip()
        if not name:
            raise PlanError("No model named for the download.")
        body = {"model": name, "name": name, "stream": True}
        req = urllib.request.Request(
            self.host + "/api/pull",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        try:
            # The timeout bounds socket inactivity, not the whole
            # download: progress lines keep arriving while bytes
            # flow, and a stalled server gives up within 2 minutes.
            resp = urllib.request.urlopen(req, timeout=120)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(
                    exc.read().decode("utf-8", "replace")).get(
                        "error", "")
            except Exception:
                pass
            raise PlanError(
                f"Ollama refused the download of {name}: "
                f"{detail or exc.reason or exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise PlanError(
                f"Ollama is not reachable at {self.host} - start "
                f"Ollama first, then retry the download. ({exc})"
            ) from exc
        with resp:
            for raw in resp:
                line = raw.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("error"):
                    raise PlanError(
                        f"Ollama download failed: {event['error']}")
                yield event

    def installed_models(self):
        """The models Ollama actually has on this machine, live
        from GET /api/tags: [{"name": ..., "size": bytes|None}].
        Raises PlanError when Ollama doesn't answer - callers
        must be able to tell 'Ollama is off' apart from 'Ollama
        is on and holds nothing'."""
        req = urllib.request.Request(self.host + "/api/tags")
        try:
            with urllib.request.urlopen(req, timeout=4) as resp:
                data = json.load(resp)
        except Exception as exc:
            raise PlanError(
                f"Ollama is not reachable at {self.host}") from exc
        out = []
        for m in data.get("models", []):
            if m.get("name"):
                out.append({"name": m["name"],
                            "size": m.get("size")})
        return out

    def create_from_file(self, name, path):
        """Register a local .gguf file with Ollama (POST
        /api/create with a Modelfile of one line: FROM <path>),
        streaming the same style of progress events pull()
        yields.  Ollama does the importing/loading; this only
        asks and relays.  Raises PlanError on refusal."""
        body = {"name": name, "modelfile": f"FROM {path}",
                "stream": True}
        req = urllib.request.Request(
            self.host + "/api/create",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        try:
            resp = urllib.request.urlopen(req, timeout=120)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(
                    exc.read().decode("utf-8", "replace")).get(
                        "error", "")
            except Exception:
                pass
            raise PlanError(
                f"Ollama refused the import of {name}: "
                f"{detail or exc.reason or exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise PlanError(
                f"Ollama is not reachable at {self.host} - start "
                f"Ollama first, then retry the import. ({exc})"
            ) from exc
        with resp:
            for raw in resp:
                line = raw.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("error"):
                    raise PlanError(
                        f"Ollama import failed: {event['error']}")
                yield event


class PullAggregator:
    """Aggregate Ollama's per-layer pull progress into model
    progress (v3.7.2).

    Ollama reports bytes PER LAYER (digest): each layer restarts
    at 0, so rendering a single event's completed/total - what
    the UI did before - shows one layer's numbers, with the bar
    jumping back at every layer change.  This tracks the latest
    (total, completed) per digest and sums them: ``completed``
    and ``total`` on the enriched event are the whole model's.
    ``percent`` is None whenever no layer total is known yet -
    the UI then shows downloaded size + status and NO invented
    percentage.
    """

    def __init__(self):
        self._layers = {}

    def feed(self, event):
        if not isinstance(event, dict):
            return event
        out = dict(event)
        digest = event.get("digest")
        if digest and event.get("total"):
            self._layers[digest] = (
                int(event["total"]), int(event.get("completed")
                                         or 0))
        elif digest and digest in self._layers and \
                event.get("completed") is not None:
            total, _done = self._layers[digest]
            self._layers[digest] = (total, int(event["completed"]))
        if self._layers:
            total = sum(t for t, _c in self._layers.values())
            completed = sum(c for _t, c in self._layers.values())
            out["completed_all"] = completed
            out["total_all"] = total
            out["percent"] = round(100 * completed / total) \
                if total > 0 else None
        else:
            out["completed_all"] = None
            out["total_all"] = None
            out["percent"] = None
        return out


def _user_prompt(goal, observation, memory=None, history=None,
                 extra_context=""):
    """The user message every LLM planner (local or cloud) sends:
    the goal, the numbered on-screen elements, any taught places,
    and notes from a previous attempt."""
    user = (f"Goal: {goal}\n\nOn-screen elements:\n"
            f"{observation.summary_for_planner()}")
    if memory is not None:
        places = memory.snapshot()["places"]
        if places:
            listing = ", ".join(
                f"{alias}={entry['path']}"
                for alias, entry in places.items())
            user += (f"\n\nPlaces the user has taught DeskDora "
                     f"(name=path): {listing}")
    if extra_context:
        user += f"\n\n{extra_context}"
    if history:
        user += f"\n\nPrevious attempt notes: {history}"
    return user


# --------------------------------------------------------------------------
# Cloud planners (v3.1) - opt-in, the user's own API key
# --------------------------------------------------------------------------

def _preset(label, protocol, base_url, default_model, models,
            key_optional=False, local=False):
    return {"label": label, "protocol": protocol, "base_url": base_url,
            "default_model": default_model, "models": list(models),
            "key_optional": key_optional, "local": local,
            "env_base": None}


# The provider registry (v3.1): named presets over three wire
# protocols - OpenAI-compatible chat completions, Gemini
# generateContent, Anthropic messages - plus the two local servers.
# Model lists are curated starting points only: the user can always
# type any model ID, and providers with a models endpoint can refresh
# the list live.  A preset's base URL can be overridden per user
# (Azure deployments, proxies, self-hosted gateways).
PROVIDER_REGISTRY = {
    "ollama": _preset(
        "Ollama (local)", "ollama", "http://127.0.0.1:11434",
        "qwen2.5:1.5b",
        ["qwen2.5:1.5b", "qwen2.5:7b", "llama3.1:8b", "mistral:7b"],
        key_optional=True, local=True),
    "lmstudio": _preset(
        "LM Studio (local)", "openai", "http://127.0.0.1:1234/v1",
        "qwen2.5-7b-instruct",
        ["qwen2.5-7b-instruct", "llama-3.1-8b-instruct"],
        key_optional=True, local=True),
    "openai": _preset(
        "OpenAI", "openai", "https://api.openai.com/v1",
        "gpt-4o-mini",
        ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1", "o4-mini"]),
    "gemini": _preset(
        "Google Gemini", "gemini",
        "https://generativelanguage.googleapis.com/v1beta",
        "gemini-2.0-flash",
        ["gemini-2.0-flash", "gemini-2.5-flash", "gemini-2.5-pro",
         "gemini-2.0-flash-lite"]),
    "anthropic": _preset(
        "Anthropic Claude", "anthropic", "https://api.anthropic.com/v1",
        "claude-sonnet-4-5",
        ["claude-sonnet-4-5", "claude-haiku-4-5", "claude-opus-4-5"]),
    "deepseek": _preset(
        "DeepSeek", "openai", "https://api.deepseek.com/v1",
        "deepseek-chat", ["deepseek-chat", "deepseek-reasoner"]),
    "qwen": _preset(
        "Qwen (Alibaba)", "openai",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "qwen-plus", ["qwen-plus", "qwen-max", "qwen-turbo"]),
    "moonshot": _preset(
        "Moonshot Kimi", "openai", "https://api.moonshot.ai/v1",
        "moonshot-v1-8k",
        ["moonshot-v1-8k", "moonshot-v1-32k", "moonshot-v1-128k",
         "kimi-k2-0711-preview"]),
    "mistral": _preset(
        "Mistral AI", "openai", "https://api.mistral.ai/v1",
        "mistral-small-latest",
        ["mistral-small-latest", "mistral-medium-latest",
         "mistral-large-latest", "codestral-latest"]),
    "groq": _preset(
        "Groq", "openai", "https://api.groq.com/openai/v1",
        "llama-3.3-70b-versatile",
        ["llama-3.3-70b-versatile", "llama-3.1-8b-instant",
         "openai/gpt-oss-120b"]),
    "together": _preset(
        "Together AI", "openai", "https://api.together.xyz/v1",
        "meta-llama/Llama-3.3-70B-Instruct-Turbo",
        ["meta-llama/Llama-3.3-70B-Instruct-Turbo",
         "Qwen/Qwen2.5-72B-Instruct-Turbo", "deepseek-ai/DeepSeek-V3"]),
    "openrouter": _preset(
        "OpenRouter", "openai", "https://openrouter.ai/api/v1",
        "openai/gpt-4o-mini",
        ["openai/gpt-4o-mini", "anthropic/claude-sonnet-4.5",
         "google/gemini-2.5-flash", "deepseek/deepseek-chat"]),
    "xai": _preset(
        "xAI Grok", "openai", "https://api.x.ai/v1",
        "grok-4", ["grok-4", "grok-3", "grok-3-mini"]),
    "cohere": _preset(
        "Cohere", "openai", "https://api.cohere.ai/compatibility/v1",
        "command-a-03-2025",
        ["command-a-03-2025", "command-r-plus", "command-r"]),
    "perplexity": _preset(
        "Perplexity", "openai", "https://api.perplexity.ai",
        "sonar", ["sonar", "sonar-pro", "sonar-reasoning-pro"]),
    "fireworks": _preset(
        "Fireworks AI", "openai", "https://api.fireworks.ai/inference/v1",
        "accounts/fireworks/models/llama-v3p3-70b-instruct",
        ["accounts/fireworks/models/llama-v3p3-70b-instruct",
         "accounts/fireworks/models/qwen2p5-72b-instruct",
         "accounts/fireworks/models/deepseek-v3"]),
    "cerebras": _preset(
        "Cerebras", "openai", "https://api.cerebras.ai/v1",
        "llama-3.3-70b", ["llama-3.3-70b", "llama3.1-8b", "qwen-3-32b"]),
    "sambanova": _preset(
        "SambaNova", "openai", "https://api.sambanova.ai/v1",
        "Meta-Llama-3.3-70B-Instruct",
        ["Meta-Llama-3.3-70B-Instruct", "DeepSeek-V3.1", "Qwen3-32B"]),
    "nvidia": _preset(
        "NVIDIA NIM", "openai", "https://integrate.api.nvidia.com/v1",
        "meta/llama-3.3-70b-instruct",
        ["meta/llama-3.3-70b-instruct", "deepseek-ai/deepseek-r1",
         "qwen/qwen2.5-72b-instruct"]),
    "github": _preset(
        "GitHub Models", "openai", "https://models.github.ai/inference",
        "openai/gpt-4o-mini",
        ["openai/gpt-4o-mini", "openai/gpt-4o",
         "meta/Llama-3.3-70B-Instruct"]),
    "azure": _preset(
        "Azure OpenAI", "openai",
        "https://YOUR-RESOURCE.openai.azure.com/openai/v1",
        "gpt-4o-mini", ["gpt-4o-mini", "gpt-4o"]),
}

# Base-URL override env vars (used by the test-suite's mock servers,
# and handy for proxies): DESKDORA_<PRESET_ID>_BASE_URL.
for _pid, _spec in PROVIDER_REGISTRY.items():
    _spec["env_base"] = f"DESKDORA_{_pid.upper()}_BASE_URL"


# Subscription plan providers: the user's own signed-in Codex or
# Claude Code CLI plans instead of an API key. DeskDora never reads
# the CLI credential files and never asks for a password; the CLI
# runs with tools disabled and its reply is verified text-only
# (subscription.py). These sit beside PROVIDER_REGISTRY rather than
# inside it because they have no base URL and no API key.
SUBSCRIPTION_REGISTRY = {
    "codex-plan": {
        "label": "ChatGPT plan (Codex CLI)",
        "protocol": "subscription",
        "binary": "codex",
        "default_model": "",
        "models": [],
        "key_optional": True,
        "local": False,
        "subscription": True,
        "sign_in_hint": "run `codex login` in a terminal",
        "recipient": "Sending to OpenAI through your signed-in "
                     "Codex CLI. No API key is used.",
    },
    "claude-plan": {
        "label": "Claude plan (Claude Code CLI)",
        "protocol": "subscription",
        "binary": "claude",
        "default_model": "",
        "models": [],
        "key_optional": True,
        "local": False,
        "subscription": True,
        "sign_in_hint": "run `claude auth login` in a terminal",
        "recipient": "Sending to Anthropic through your signed-in "
                     "Claude Code CLI. No API key is used.",
    },
}


def is_subscription_provider(provider_id):
    return provider_id in SUBSCRIPTION_REGISTRY



def _http_json(url, body, headers, timeout, provider_label):
    """POST JSON and parse the JSON reply, raising PlanError with the
    provider's own error message on failure.  The API key travels in
    a header and is never included in any error text."""
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
            err = payload.get("error") or {}
            detail = err.get("message") or payload.get("message") or ""
        except Exception:
            pass
        raise PlanError(
            f"{provider_label} request failed (HTTP {exc.code})"
            + (f": {detail}" if detail else ""))
    except (urllib.error.URLError, TimeoutError) as exc:
        raise PlanError(f"{provider_label} unreachable or timed out: {exc}")


def _http_get_json(url, headers, timeout, provider_label):
    """GET JSON with the same error semantics as ``_http_json``."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
            err = payload.get("error") or {}
            detail = err.get("message") or payload.get("message") or ""
        except Exception:
            pass
        raise PlanError(
            f"{provider_label} request failed (HTTP {exc.code})"
            + (f": {detail}" if detail else ""))
    except (urllib.error.URLError, TimeoutError) as exc:
        raise PlanError(f"{provider_label} unreachable or timed out: {exc}")


class _CloudPlannerBase:
    """Shared behaviour for the opt-in cloud planners: same system
    prompt, same user prompt, same plan extraction + validation as
    the local Ollama planner.  Subclasses implement ``_complete``
    (and optionally ``fetch_models``) for one wire protocol."""

    cloud = True

    def __init__(self, provider, label, api_key="", model="",
                 base_url="", default_model="", key_optional=False,
                 timeout=120, memory=None):
        self.provider = provider
        self.label = label
        self.name = provider
        self.api_key = api_key or ""
        self.model = model or default_model
        self.base_url = (base_url or "").rstrip("/")
        self.key_optional = key_optional
        self.timeout = timeout
        self.memory = memory
        self.extra_context = ""

    def available(self):
        """A cloud planner is 'available' when a key is configured
        (or none is needed); reachability is what the Test-connection
        button checks."""
        return bool(self.api_key) or self.key_optional

    def _require_key(self):
        if not self.api_key and not self.key_optional:
            raise PlanError(
                f"no API key configured for {self.label} - add one in "
                "Settings → AI Providers, or pick a local planner.")

    def fetch_models(self):
        """Live model list from the provider's models endpoint, or
        None when the protocol has none.  Bonus, never required: the
        curated registry list and free-text model IDs always work."""
        return None

    def plan(self, goal, observation, history=None):
        self._require_key()
        user = _user_prompt(goal, observation, self.memory, history,
                            getattr(self, "extra_context", ""))
        content = self._complete(SYSTEM_PROMPT, user)
        plan = _extract_json_plan(content)
        return validate_plan(plan, element_count=len(observation.elements))

    def plan_stream(self, goal, observation, history=None):
        """Step stream for the executor. Providers without a token
        stream here yield their validated steps one by one after
        planning; OpenAI-compatible providers stream for real."""
        for step in self.plan(goal, observation, history):
            yield step

    def test_connection(self):
        """One minimal completion to prove key + endpoint + model.
        Returns (ok, detail).  Costs a handful of tokens."""
        try:
            self._require_key()
            text = self._complete(
                "You are a connection test. Reply with exactly: OK",
                "ping", max_tokens=16)
        except PlanError as exc:
            return False, str(exc)
        return True, f"{self.label} answered via {self.model}: {text[:60]!r}"

    def _complete(self, system, user, max_tokens=1024):
        raise NotImplementedError

    def complete_text(self, system, user):
        """Free-form completion for read-only helpers (ask about
        screen, plain-words routines).  Not used for planning."""
        return self._complete(system, user)


class OpenAICompatiblePlanner(_CloudPlannerBase):
    """The OpenAI chat-completions protocol.  Most providers speak it
    on their own base URL (DeepSeek, Groq, Mistral, OpenRouter, …),
    and local servers like LM Studio do too - one class serves all."""

    def _auth_headers(self):
        return ({"Authorization": f"Bearer {self.api_key}"}
                if self.api_key else {})

    def _complete(self, system, user, max_tokens=1024):
        data = _http_json(
            self.base_url + "/chat/completions",
            {"model": self.model,
             "messages": [{"role": "system", "content": system},
                          {"role": "user", "content": user}],
             "temperature": 0.1, "max_tokens": max_tokens},
            self._auth_headers(), self.timeout, self.label)
        try:
            return data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise PlanError(
                f"{self.label} returned an unexpected response shape")

    def fetch_models(self):
        data = _http_get_json(self.base_url + "/models",
                              self._auth_headers(), 30, self.label)
        ids = [m.get("id") for m in data.get("data", []) if m.get("id")]
        return sorted(ids) or None

    def plan_stream(self, goal, observation, history=None):
        """True token streaming over the OpenAI SSE wire: validated
        steps are yielded as soon as each step object completes."""
        self._require_key()
        from .realtime import IncrementalPlanParser
        user = _user_prompt(goal, observation, self.memory, history,
                            getattr(self, "extra_context", ""))
        body = {"model": self.model,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user}],
                "temperature": 0.1, "max_tokens": 1024,
                "stream": True}
        headers = {"Content-Type": "application/json",
                   **self._auth_headers()}
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(body).encode(), headers=headers)
        parser = IncrementalPlanParser(
            element_count=len(observation.elements))
        emitted = 0
        try:
            resp = urllib.request.urlopen(req, timeout=self.timeout)
        except (urllib.error.URLError, TimeoutError) as exc:
            raise PlanError(f"{self.label} stream failed: {exc}")
        with resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                choices = chunk.get("choices") or []
                content = ""
                if choices:
                    content = (choices[0].get("delta") or {}).get(
                        "content") or ""
                for step in parser.feed(content):
                    emitted += 1
                    yield step
        if parser.rejected:
            raise PlanError(
                "streamed plan had invalid steps: "
                + "; ".join(r["reason"]
                            for r in parser.rejected[:3]))
        if not emitted:
            raise PlanError(f"{self.label} streamed no plan steps")


class GeminiPlanner(_CloudPlannerBase):
    """Google Gemini generateContent protocol."""

    def _complete(self, system, user, max_tokens=1024):
        data = _http_json(
            f"{self.base_url}/models/{self.model}:generateContent",
            {"system_instruction": {"parts": [{"text": system}]},
             "contents": [{"role": "user", "parts": [{"text": user}]}],
             "generationConfig": {"temperature": 0.1,
                                  "maxOutputTokens": max_tokens,
                                  "responseMimeType": "application/json"}},
            {"x-goog-api-key": self.api_key},
            self.timeout, self.label)
        candidates = data.get("candidates") or []
        if not candidates:
            feedback = data.get("promptFeedback") or {}
            raise PlanError(
                f"{self.label} returned no candidates"
                + (f": {feedback.get('blockReason')}" if feedback else ""))
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts)
        if not text:
            raise PlanError(f"{self.label} returned an empty response")
        return text

    def fetch_models(self):
        data = _http_get_json(
            self.base_url + "/models",
            {"x-goog-api-key": self.api_key}, 30, self.label)
        names = []
        for entry in data.get("models", []):
            name = entry.get("name") or ""
            names.append(name.removeprefix("models/"))
        return sorted(n for n in names if n) or None


class AnthropicPlanner(_CloudPlannerBase):
    """Anthropic's messages protocol."""

    def _headers(self):
        return {"x-api-key": self.api_key,
                "anthropic-version": "2023-06-01"}

    def _complete(self, system, user, max_tokens=1024):
        data = _http_json(
            self.base_url + "/messages",
            {"model": self.model, "max_tokens": max_tokens,
             "system": system, "temperature": 0.1,
             "messages": [{"role": "user", "content": user}]},
            self._headers(), self.timeout, self.label)
        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks
                       if b.get("type") == "text")
        if not text:
            raise PlanError(f"{self.label} returned an empty response")
        return text

    def fetch_models(self):
        data = _http_get_json(self.base_url + "/models",
                              self._headers(), 30, self.label)
        ids = [m.get("id") for m in data.get("data", []) if m.get("id")]
        return sorted(ids) or None


_PROTOCOL_CLASSES = {"openai": OpenAICompatiblePlanner,
                     "gemini": GeminiPlanner,
                     "anthropic": AnthropicPlanner}

CUSTOM_PROTOCOLS = tuple(_PROTOCOL_CLASSES)


def validate_custom_provider(data):
    """Validate a user-defined provider definition (Settings → AI
    Providers → Custom).  This is endpoint *configuration* only -
    a name, a base URL, a protocol, a model, a key.  DeskDora never
    executes user-supplied code to reach a provider."""
    name = str(data.get("name") or "").strip()
    protocol = str(data.get("protocol") or "").strip()
    base_url = str(data.get("base_url") or "").strip().rstrip("/")
    model = str(data.get("model") or "").strip()
    if not name:
        raise ValueError("custom provider needs a name")
    if protocol not in CUSTOM_PROTOCOLS:
        raise ValueError(
            f"protocol must be one of {sorted(CUSTOM_PROTOCOLS)}")
    if not base_url.startswith(("http://", "https://")):
        raise ValueError("base_url must start with http:// or https://")
    if not model:
        raise ValueError("custom provider needs a model ID")
    return {"name": name, "protocol": protocol, "base_url": base_url,
            "model": model, "api_key": str(data.get("api_key") or "")}


def make_provider_planner(provider_id, settings=None, memory=None,
                          customs=None):
    """Build the planner for a registry preset id or a user-defined
    custom provider id, from stored settings.  A preset's base URL
    may be overridden by its stored setting or by the
    DESKDORA_<ID>_BASE_URL env var (used by the test-suite's local
    mock servers)."""
    settings = settings or {}
    if provider_id in SUBSCRIPTION_REGISTRY:
        from .subscription import make_subscription_planner
        return make_subscription_planner(
            provider_id, settings, memory=memory)
    if provider_id in PROVIDER_REGISTRY:
        spec = PROVIDER_REGISTRY[provider_id]
        if spec["protocol"] == "ollama":
            return OllamaPlanner(
                model=settings.get("model") or spec["default_model"],
                memory=memory)
        base_url = (os.environ.get(spec["env_base"])
                    or settings.get("base_url") or spec["base_url"])
        cls = _PROTOCOL_CLASSES[spec["protocol"]]
        return cls(provider_id, spec["label"],
                   api_key=settings.get("api_key", ""),
                   model=settings.get("model", ""),
                   base_url=base_url,
                   default_model=spec["default_model"],
                   key_optional=spec["key_optional"], memory=memory)
    for custom in customs or []:
        if custom.get("id") == provider_id:
            cls = _PROTOCOL_CLASSES[custom["protocol"]]
            return cls(provider_id, custom.get("name") or provider_id,
                       api_key=custom.get("api_key", ""),
                       model=custom.get("model", ""),
                       base_url=custom.get("base_url", ""),
                       default_model="", key_optional=True,
                       memory=memory)
    raise PlanError(f"unknown planner provider: {provider_id!r}")


def _extract_json_plan(content):
    content = content.strip()
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        start, end = content.find("["), content.rfind("]")
        if start < 0 or end <= start:
            raise PlanError("planner did not return a JSON plan")
        try:
            parsed = json.loads(content[start:end + 1])
        except json.JSONDecodeError as exc:
            raise PlanError(f"planner returned invalid JSON: {exc}")
    if isinstance(parsed, dict) and "steps" in parsed:
        parsed = parsed["steps"]
    if isinstance(parsed, dict) and "action" in parsed:
        # Small models often emit a single step object instead of an
        # array (Ollama's JSON mode pushes them toward one object).
        # Wrapping it is a shape normalisation, not an invention.
        parsed = [parsed]
    if not isinstance(parsed, list):
        raise PlanError("planner output is not a step list")
    return parsed


# --------------------------------------------------------------------------
# Built-in deterministic planner
# --------------------------------------------------------------------------

FILE_TYPE_GROUPS = {
    "Images": ["png", "jpg", "jpeg", "gif", "bmp", "svg", "webp"],
    "Documents": ["pdf", "txt", "md", "doc", "docx", "odt", "rtf"],
    "Audio": ["mp3", "wav", "ogg", "flac", "m4a"],
    "Video": ["mp4", "mkv", "webm", "mov", "avi"],
    "Archives": ["zip", "tar", "gz", "bz2", "xz", "7z", "rar"],
}


class BuiltinPlanner:
    """Rule-based planner with a small, documented grammar.

    Supported goal shapes (case-insensitive):
      * "Organise folder <path> by type"
      * "Organise folder my <place> by type" / "Organise my <place>
        folder" - resolved through resident memory (v2.0)
      * "Set the appearance theme to <ThemeName>" / "Change theme to <X>"
      * "Enable/Disable event sounds in Appearance settings"
      * "Fill the form: name=..., email=..., city=... and submit"
      * "Open the article about <topic> and report its <thing>"
      * "Create a spreadsheet from <file.pdf> saved as <name>"
      * "Open <app>" / "Click <name>" / chains joined with " then "

    Parsing is *strict* (v1.1): a rule must consume the entire goal.
    A goal that is only partly understood raises PlanError ("I can't
    parse this goal…") and nothing is executed - the agent never
    partially carries out a goal and then reports success.
    """

    name = "builtin"

    def __init__(self, known_apps=None, memory=None):
        # Resident memory (deskdora.memory.MemoryStore) or None.  When
        # present, a folder token that is not a literal path is
        # resolved through remembered places ("my messy folder").
        self.memory = memory
        self.apps = {
            "files": "thunar",
            "file manager": "thunar",
            "terminal": "xfce4-terminal",
            "editor": "mousepad",
            "text editor": "mousepad",
            "settings": "xfce4-settings-manager",
            "appearance": "xfce4-appearance-settings",
            "browser": "chromium",
            "spreadsheet": "gnumeric",
        }
        if known_apps:
            self.apps.update(known_apps)

    def _resolve_folder(self, token):
        """A folder token from a goal: a literal path if it exists,
        else a remembered place (resident memory).  Unresolvable
        tokens refuse honestly - the run must not organise the wrong
        folder or silently do nothing."""
        import os
        path = os.path.expanduser(token)
        if os.path.isdir(path):
            return path
        if self.memory is not None:
            resolved = self.memory.resolve_place(token)
            if resolved and os.path.isdir(resolved):
                return resolved
            raise PlanError(
                f"folder not found: {token} - and no remembered place "
                "matches that name. Nothing was executed.")
        return path

    # -- skills ---------------------------------------------------------
    def _organise(self, path):
        import os
        if not os.path.isdir(path):
            raise PlanError(f"folder not found: {path}")
        present = {}
        files_for = {}
        for entry in os.listdir(path):
            full = os.path.join(path, entry)
            if os.path.isfile(full) and "." in entry:
                ext = entry.rsplit(".", 1)[1].lower()
                for folder, exts in FILE_TYPE_GROUPS.items():
                    if ext in exts:
                        present.setdefault(folder, set()).add(ext)
                        files_for.setdefault((folder, ext),
                                             []).append(entry)
        if not present:
            raise PlanError(f"no organisable files found in {path}")
        steps = [{"action": "launch", "command": f"thunar {path}"},
                 {"action": "wait", "seconds": 2}]
        for folder in present:
            steps += [
                {"action": "key", "key": "ctrl+shift+n"},
                {"action": "wait", "seconds": 0.7},
                {"action": "type", "text": folder},
                {"action": "key", "key": "Return"},
                {"action": "wait", "seconds": 0.7},
            ]
        for folder, exts in present.items():
            for ext in sorted(exts):
                # The paste step completes a batch of file moves;
                # it carries file_op metadata so the agent can
                # journal exactly which files went where (undo).
                paste = {"action": "key", "key": "ctrl+v",
                         "file_op": {
                             "op": "move",
                             "files": [
                                 {"src": f"{path}/{name}",
                                  "dst": f"{path}/{folder}/{name}"}
                                 for name in
                                 files_for.get((folder, ext), [])]}}
                steps += [
                    {"action": "key", "key": "ctrl+s"},
                    {"action": "wait", "seconds": 0.7},
                    {"action": "type", "text": f"*.{ext}"},
                    {"action": "key", "key": "Return"},
                    {"action": "wait", "seconds": 0.5},
                    {"action": "key", "key": "ctrl+x"},
                    {"action": "key", "key": "ctrl+l"},
                    {"action": "type", "text": f"{path}/{folder}"},
                    {"action": "key", "key": "Return"},
                    {"action": "wait", "seconds": 0.5},
                    paste,
                    {"action": "wait", "seconds": 0.5},
                    {"action": "key", "key": "alt+Up"},
                    {"action": "wait", "seconds": 0.5},
                ]
        steps.append({"action": "done", "answer": f"Folder {path} organised by type"})
        return steps

    def _theme(self, theme):
        return [
            {"action": "launch", "command": self.apps["appearance"]},
            {"action": "wait", "seconds": 2},
            {"action": "click", "target": {"name_contains": theme}},
            {"action": "wait", "seconds": 1},
            {"action": "click", "target": {"role": "push button",
                                           "name_contains": "Close"}},
            {"action": "done", "answer": f"Theme set to {theme}"},
        ]

    def _sounds(self, checkbox="Enable event sounds"):
        return [
            {"action": "launch", "command": self.apps["appearance"]},
            {"action": "wait", "seconds": 2},
            {"action": "click", "target": {"role": "page tab",
                                           "name_contains": "Settings"}},
            {"action": "wait", "seconds": 1},
            {"action": "click", "target": {"role": "check box",
                                           "name_contains": checkbox}},
            {"action": "wait", "seconds": 0.5},
            {"action": "click", "target": {"role": "push button",
                                           "name_contains": "Close"}},
            {"action": "done", "answer": f"{checkbox} toggled"},
        ]

    def _form(self, pairs, submit):
        steps = [{"action": "launch", "command": self.apps["form"]},
                 {"action": "wait", "seconds": 2}]
        for field_name, value in pairs:
            steps.append({"action": "type", "text": value,
                          "target": {"label_contains": field_name}})
            steps.append({"action": "wait", "seconds": 0.3})
        if submit:
            steps.append({"action": "click", "target": {
                "role": "push button", "name_contains": "Submit"}})
            steps.append({"action": "wait", "seconds": 1})
            answer = "Form submitted"
        else:
            # Never claim a submission that was not requested/performed.
            answer = "Form filled (not submitted)"
        steps.append({"action": "done", "answer": answer})
        return steps

    def _parse_form_spec(self, spec):
        """Parse 'name=Ada, city=Pune' into (pairs, submit).

        Strict on purpose (the v1.1 parse fix): every character of the
        spec must be consumed by a field=value pair, a separator, or
        the trailing submit marker.  Anything left over - a second
        instruction glued onto the goal, an 'and'-separated field, a
        truncated value - refuses the whole goal instead of silently
        filling part of the form and reporting success.
        """
        if re.search(r"\s+then\s+", spec, flags=re.I):
            raise PlanError(
                "I can't parse this goal: a form specification cannot "
                "contain a 'then' chain - run the steps as separate "
                "goals. Nothing was executed.")
        submit = False
        m = re.search(r"(?:\s+and)?\s+submit\s*$", spec, flags=re.I)
        if m:
            submit = True
            spec = spec[:m.start()]
        pairs = []
        spans = []
        for match in re.finditer(r"(\w+)\s*=\s*([^,]+)", spec):
            field_name, value = match.group(1), match.group(2).strip()
            if not value:
                raise PlanError(
                    f"I can't parse this goal: field {field_name!r} has "
                    "no value. Nothing was executed.")
            if re.search(r"\w+\s*=", value):
                raise PlanError(
                    f"I can't parse this goal: the value for "
                    f"{field_name!r} contains another 'field=' - fields "
                    "must be separated by commas. Nothing was executed.")
            if re.search(r"(?i)\b(?:and|then)\s+(?:delete|remove|erase|"
                         r"format|send|submit|open|click|press|type|"
                         r"launch|install|uninstall|empty|move|copy|"
                         r"run)\b", value):
                raise PlanError(
                    f"I can't parse this goal: the value for "
                    f"{field_name!r} appears to contain a second "
                    "instruction. Nothing was executed.")
            pairs.append((field_name, value))
            spans.append(match.span())
        if not pairs:
            raise PlanError(
                "I can't parse this goal: a form goal needs "
                "field=value pairs. Nothing was executed.")
        residue = []
        pos = 0
        for start, end in spans:
            residue.append(spec[pos:start])
            pos = end
        residue.append(spec[pos:])
        leftover = "".join(residue).strip(" \t,;")
        if leftover:
            raise PlanError(
                f"I can't parse this goal: {leftover!r} is not a "
                "field=value pair. Nothing was executed.")
        return pairs, submit

    def _article(self, topic, thing):
        patterns = {
            "capital": r"capital of [A-Za-z ]+? is ([A-Za-z ]+?)[,\.\n]",
            "river": r"river is (?:the )?([A-Za-z ]+?)[,\.\n]",
        }
        pattern = patterns.get(thing.lower(),
                               rf"{re.escape(thing)}[:\s]+([A-Za-z0-9 ,\-]+?)[\.\n]")
        return [
            {"action": "launch",
             "command": f"{self.apps['browser']} {self.apps['site_url']}"},
            {"action": "wait", "seconds": 5},
            {"action": "click", "target": {"role": "link",
                                           "name_contains": topic}},
            {"action": "wait", "seconds": 2},
            {"action": "extract", "pattern": pattern, "name": thing},
            {"action": "done"},
        ]

    def _sheet_from_pdf(self, pdf_path, save_as):
        return [
            {"action": "launch",
             "command": f"{self.apps['browser']} file://{pdf_path}"},
            {"action": "wait", "seconds": 9},
            {"action": "click_at", "x": 640, "y": 450},
            {"action": "wait", "seconds": 1},
            {"action": "key", "key": "ctrl+a"},
            {"action": "key", "key": "ctrl+c"},
            {"action": "read_clipboard", "name": "table"},
            {"action": "launch", "command": self.apps["spreadsheet"]},
            {"action": "wait", "seconds": 2},
            {"action": "build_sheet", "source": "clipboard",
             "save_as": save_as},
            {"action": "done", "answer": f"Spreadsheet saved as {save_as}"},
        ]

    # -- dispatch ---------------------------------------------------------
    def plan(self, goal, observation, history=None):
        """Plan a goal, or refuse it.

        v1.1 parse fix: every grammar rule must consume the *entire*
        goal (full-string matches, and a residue check for the form
        grammar).  v1.0 matched prefixes - a truncated or compound
        goal could be partially executed and then reported as success
        (e.g. extra instructions glued after a form spec were silently
        dropped).  A goal that is not fully understood now raises
        PlanError("I can't parse this goal…") and nothing executes.
        """
        g = goal.strip()
        cleaned = _clean_goal(g)
        low = cleaned.lower()
        m = re.fullmatch(r"organi[sz]e (?:the )?folder (?:my )?(\S+)"
                         r"(?: by type)?", cleaned, re.I) or re.fullmatch(
                         r"organi[sz]e my (\S+) folder(?: by type)?",
                         cleaned, re.I)
        if m:
            return validate_plan(self._organise(
                self._resolve_folder(m.group(1))))
        m = re.fullmatch(
            r"(?:enable|disable|turn on|turn off) (?:the )?"
            r"(event sounds|input feedback sounds)"
            r"(?: in (?:the )?appearance(?: settings)?)?", low)
        if m:
            checkbox = ("Enable event sounds" if m.group(1) == "event sounds"
                        else "Enable input feedback sounds")
            return validate_plan(self._sounds(checkbox))
        if " then " not in low:
            m = re.fullmatch(
                r"(?:set|change)(?: the)?(?: appearance)? theme to "
                r"([A-Za-z0-9 _\-]+)", cleaned, re.I)
            if m:
                theme = m.group(1).strip()
                if " and " in theme.lower():
                    raise PlanError(
                        f"I can't parse this goal: the theme name "
                        f"{theme!r} looks like it contains a second "
                        "instruction. Nothing was executed.")
                return validate_plan(self._theme(theme))
        m = re.fullmatch(r"fill (?:out )?(?:the )?form[:\s]+(.+)", cleaned,
                         re.I)
        if m:
            pairs, submit = self._parse_form_spec(m.group(1))
            return validate_plan(self._form(pairs, submit))
        m = re.fullmatch(
            r"open the article about ([\w ]+?) and report (?:its|the) (\w+)",
            cleaned, re.I)
        if m:
            return validate_plan(self._article(m.group(1).strip(),
                                               m.group(2)))
        m = re.fullmatch(
            r"(?:create|build|make) a spreadsheet from (\S+\.pdf)"
            r"(?: saved as (\S+))?", cleaned, re.I)
        if m:
            save_as = m.group(2) or "spreadsheet.gnumeric"
            return validate_plan(self._sheet_from_pdf(m.group(1), save_as))
        if " then " in low:
            steps = []
            for part in re.split(r"\s+then\s+", g, flags=re.I):
                sub = self.plan(part, observation)
                steps.extend(sub[:-1] if sub and sub[-1].get("action") == "done" else sub)
            steps.append({"action": "done"})
            return validate_plan(steps)
        m = re.fullmatch(r"open (?:the )?([a-z0-9 _\-]+)", low)
        if m:
            phrase = m.group(1).strip()
            words = phrase.split()
            # An app name is a noun phrase of at most three words.
            # Anything longer - or containing a conjunction - is a
            # sentence this rule would otherwise swallow whole and
            # "open" as if it were an application (a v1.0 trap: the
            # article grammar's leftovers landed here).
            if len(words) <= 3 and "and" not in words:
                app = self.apps.get(phrase, phrase)
                return validate_plan([
                    {"action": "launch", "command": app},
                    {"action": "wait", "seconds": 2},
                    {"action": "done", "answer": f"Opened {phrase}"}])
        m = re.fullmatch(r"click (?:on )?(.+)", g, re.I)
        if m:
            return validate_plan([
                {"action": "click", "target": {"name_contains": m.group(1).strip()}},
                {"action": "done"}])
        m = re.fullmatch(r"press ([a-z0-9_+\-]+)", g, re.I)
        if m:
            return validate_plan([
                {"action": "key", "key": m.group(1)},
                {"action": "done"}])
        m = re.match(r"type (.+)$", g, re.I)
        if m:
            return validate_plan([
                {"action": "type", "text": m.group(1)},
                {"action": "done"}])
        raise PlanError(
            f"I can't parse this goal with the built-in planner: "
            f"{goal.strip()!r}. Nothing was executed. The built-in "
            "grammar covers organising a folder, appearance settings, "
            "form fills, article facts, PDF-to-spreadsheet, and "
            "open/click/type/press steps joined with 'then'. Try the "
            "Ollama planner for free-form goals.")


def _clean_goal(goal):
    """Strip trailing punctuation and politeness fillers so grammar
    rules can anchor on the full string ('…by type.' or '…please'
    still parse; a second instruction after them does not)."""
    g = goal.strip()
    g = re.sub(r"(?i)[\s.!]+$", "", g)
    g = re.sub(r"(?i)\s+(please|thanks|thank you)$", "", g)
    return g.strip()


def get_planner(mode="auto", model="qwen2.5:1.5b", known_apps=None,
                memory=None, providers=None, customs=None):
    """Resolve a planner by mode.  'auto' prefers Ollama when a server
    with the model is actually reachable, else the built-in planner.
    A registry preset id ('openai', 'gemini', 'groq', …) or a custom
    provider id builds that provider's planner from stored settings.
    Returns (planner, mode_label)."""
    if mode == "builtin":
        return BuiltinPlanner(known_apps, memory=memory), "builtin"
    if mode == "ollama" or (mode in PROVIDER_REGISTRY
                            and PROVIDER_REGISTRY[mode]["protocol"]
                            == "ollama"):
        omodel = (providers or {}).get("ollama", {}).get("model") or model
        return (OllamaPlanner(model=omodel, memory=memory),
                f"ollama:{omodel}")
    if mode in SUBSCRIPTION_REGISTRY:
        planner = make_provider_planner(
            mode, (providers or {}).get(mode, {}), memory=memory)
        label = f"{mode}:{planner.model}" if planner.model else mode
        return planner, label
    if mode in PROVIDER_REGISTRY or any(
            c.get("id") == mode for c in customs or []):
        planner = make_provider_planner(
            mode, (providers or {}).get(mode, {}), memory=memory,
            customs=customs)
        return planner, f"{mode}:{planner.model}"
    ollama = OllamaPlanner(model=model, memory=memory)
    if ollama.available():
        return ollama, f"ollama:{model}"
    return BuiltinPlanner(known_apps, memory=memory), "builtin"


# --------------------------------------------------------------------------
# Planning depth wrappers: budget caps and best-of-N judging.
# These wrap any planner with the same plan() shape.  They never
# approve steps; confirmation stays with the agent and the gate.
# --------------------------------------------------------------------------

class BudgetedPlanner:
    """A planner with a hard token, cost and call budget.

    The projected charge is checked before the model is called,
    so a run stops before the call that would cross its cap
    instead of discovering the overspend afterwards.  A planner
    with no model (the built-in planner) is never charged: it
    makes no model calls and the ledger must say so."""

    def __init__(self, planner, budget, output_reserve_tokens=1024):
        self._planner = planner
        self.budget = budget
        self.output_reserve_tokens = max(0, int(output_reserve_tokens))
        self.name = getattr(planner, "name", "planner")

    def __getattr__(self, item):
        return getattr(self._planner, item)

    @property
    def model(self):
        # Only a planner that really calls a model exposes one;
        # the agent uses this to decide replan behaviour, and a
        # wrapped built-in planner must keep its own behaviour.
        model = getattr(self._planner, "model", None)
        if model is None:
            raise AttributeError("model")
        return model

    def plan(self, goal, observation, history=None):
        if not hasattr(self._planner, "model"):
            return self._planner.plan(goal, observation,
                                      history=history)
        from .planning import BudgetExceeded, estimate_tokens
        summary = ""
        if observation is not None and hasattr(
                observation, "summary_for_planner"):
            summary = observation.summary_for_planner()
        prompt = f"{goal}\n{summary}\n{history or ''}"
        input_tokens = estimate_tokens(prompt)
        try:
            self.budget.check(
                input_tokens=input_tokens,
                output_tokens=self.output_reserve_tokens,
                model=str(getattr(self._planner, "model", "")))
        except BudgetExceeded as exc:
            raise PlanError(str(exc)) from exc
        plan = self._planner.plan(goal, observation, history=history)
        try:
            self.budget.charge(
                label="plan",
                model=str(getattr(self._planner, "model", "")),
                input_tokens=input_tokens,
                completion_text=json.dumps(plan))
        except BudgetExceeded as exc:
            raise PlanError(str(exc)) from exc
        return plan


def best_of_n_plans(planner, goal, observation, n=3, history=None,
                    denied_apps=(), judge=None):
    """Generate up to n candidate plans and return the judged
    best as (plan, ranked_scores).  Generation failures are
    skipped while at least one candidate survives; when every
    candidate fails or is invalid, PlanError says so.  The cap
    on n lives in reflect.best_of_n and cannot be raised here."""
    from .reflect import best_of_n

    errors = []

    def generate(_index):
        try:
            return planner.plan(goal, observation, history=history)
        except Exception as exc:
            errors.append(str(exc))
            raise

    best, ranked = best_of_n(generate, n=n, judge=judge,
                             denied_apps=denied_apps)
    if best is None:
        detail = errors[-1] if errors else "no valid candidate plan"
        raise PlanError(f"best-of-N planning failed: {detail}")
    return best, ranked


class FastPlanner:
    """Direct-action planner: built-in rules first, one model call
    only when the goal needs it. No reflection, no best-of-N, no
    retry sampling. Confirmation stays with the agent gate."""

    def __init__(self, planner, known_apps=None, memory=None):
        self._planner = planner
        self._builtin = BuiltinPlanner(known_apps, memory=memory)
        self.name = "fast"
        self.used_direct = False

    def __getattr__(self, item):
        return getattr(self._planner, item)

    @property
    def model(self):
        model = getattr(self._planner, "model", None)
        if model is None:
            raise AttributeError("model")
        return model

    def plan(self, goal, observation, history=None):
        try:
            plan = self._builtin.plan(goal, observation,
                                      history=history)
            self.used_direct = True
            return plan
        except PlanError:
            self.used_direct = False
            if isinstance(self._planner, BuiltinPlanner):
                raise
            return self._planner.plan(goal, observation,
                                      history=history)


class BestOfNPlanner:
    """Planner wrapper that samples several plans and returns
    the one the deterministic judge scores highest.  The ranking
    of the last call is kept on ``last_ranking`` for the run log.
    Costs n model calls; pair it with BudgetedPlanner or a
    budget-aware planner when caps matter."""

    def __init__(self, planner, n=3, denied_apps=(), judge=None):
        self._planner = planner
        self.n = n
        self.denied_apps = tuple(denied_apps or ())
        self.judge = judge
        self.name = getattr(planner, "name", "planner")
        self.last_ranking = []

    def __getattr__(self, item):
        return getattr(self._planner, item)

    @property
    def model(self):
        model = getattr(self._planner, "model", None)
        if model is None:
            raise AttributeError("model")
        return model

    def plan(self, goal, observation, history=None):
        plan, ranked = best_of_n_plans(
            self._planner, goal, observation, n=self.n,
            history=history, denied_apps=self.denied_apps,
            judge=self.judge)
        self.last_ranking = [score.to_dict() for score in ranked]
        return plan
