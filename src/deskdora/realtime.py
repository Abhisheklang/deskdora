"""Realtime providers, native computer-use mapping, decider, and
streaming plan parsing.

Three live backends - Gemini Live, OpenAI Realtime and Qwen
(DashScope) realtime - speak three dialects of roughly the same
session: send audio and screen frames, receive transcripts, spoken
replies and tool calls.  This module is the translation layer, not
a socket client:

* ``session_config`` builds the endpoint, headers and setup message
  for one backend.  The caller owns the WebSocket; DeskDora ships
  no extra dependency for this and tests drive everything with
  recorded event shapes.
* ``parse_event`` normalises one provider event into one DeskDora
  event (text, audio, transcript, tool call, usage, error, turn
  complete, interrupted).  Unknown events normalise to kind
  "ignored" with the provider type kept, never to a guess.
* Tool calls from a live model are mapped to DeskDora steps and
  pass the same validate_plan allow-list and confirmation gate as
  planner output.  A live model gets no extra powers: actions
  DeskDora cannot express yet (drag, hover) come back as blocked
  with a reason instead of being approximated into a click.
* Gemini's native computer-use tool and OpenAI's computer tool get
  the same treatment through ``map_native_action``.  A provider
  safety decision asking for confirmation is preserved on the
  result; DeskDora's own confirmation is mandatory either way.
* ``Decider`` answers small structured questions (is this addressed
  to the agent, which target, is the step done, how risky, does the
  plan need a replan) through any text completion callable.  Bad
  or missing answers fail closed: not addressed, no target, not
  done, maximum risk, replan.
* ``IncrementalPlanParser`` turns a streaming model reply into
  complete steps as they arrive, so safe steps can start while the
  model is still writing.  Rejected fragments keep their reason.

Prices in USAGE_PRICING are estimates for a running-cost readout,
labelled with the date they were noted.  They are not billing
truth; the provider's invoice is.
"""
from __future__ import annotations

import json
import urllib.parse

from .catalog import CatalogError
from .planners import PlanError, validate_plan


class RealtimeError(ValueError):
    pass


BACKENDS = ("gemini-live", "openai-realtime", "qwen-realtime")

_DEFAULT_MODELS = {
    "gemini-live": "gemini-2.5-flash-native-audio-preview",
    "openai-realtime": "gpt-realtime",
    "qwen-realtime": "qwen3-omni-flash-realtime",
}

# The tools a live model may call.  One definition, three wire
# shapes.  "act" carries DeskDora steps, validated before anything
# runs; the rest are questions and speech, which cannot move the
# pointer by themselves.
LIVE_TOOLS = [
    {"name": "act",
     "description": "Run DeskDora steps on the desktop. Each step is "
                    "an object with an action field, same shapes as "
                    "the planner. Steps are validated and risky ones "
                    "ask the user first.",
     "parameters": {"type": "object", "properties": {
         "steps": {"type": "array", "items": {"type": "object"}}},
         "required": ["steps"]}},
    {"name": "find",
     "description": "Find an on-screen element by description. "
                    "Returns its element number and label.",
     "parameters": {"type": "object", "properties": {
         "description": {"type": "string"}},
         "required": ["description"]}},
    {"name": "check",
     "description": "Ask whether something is true of the current "
                    "screen. Returns yes or no with a short reason.",
     "parameters": {"type": "object", "properties": {
         "question": {"type": "string"}}, "required": ["question"]}},
    {"name": "say",
     "description": "Speak a short reply to the user.",
     "parameters": {"type": "object", "properties": {
         "text": {"type": "string"}}, "required": ["text"]}},
    {"name": "task",
     "description": "Update the visible task list: add, activate or "
                    "complete an item.",
     "parameters": {"type": "object", "properties": {
         "op": {"type": "string", "enum": ["add", "activate", "done"]},
         "text": {"type": "string"}}, "required": ["op", "text"]}},
    {"name": "delegate",
     "description": "Hand a longer goal to the planner instead of "
                    "acting step by step live.",
     "parameters": {"type": "object", "properties": {
         "goal": {"type": "string"}}, "required": ["goal"]}},
]

_TOOL_NAMES = {t["name"] for t in LIVE_TOOLS}


def _check_ws_url(url, label):
    parsed = urllib.parse.urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "wss" and host:
        return url
    if parsed.scheme == "ws" and host in ("127.0.0.1", "localhost", "::1"):
        return url
    raise RealtimeError(
        f"{label} endpoint must be wss (or ws to this machine only); "
        f"refusing {url!r}")


def tools_for_backend(backend):
    if backend == "gemini-live":
        return [{"functionDeclarations": [
            {"name": t["name"], "description": t["description"],
             "parameters": t["parameters"]} for t in LIVE_TOOLS]}]
    # OpenAI Realtime and Qwen realtime share the function-tool shape.
    return [{"type": "function", "name": t["name"],
             "description": t["description"],
             "parameters": t["parameters"]} for t in LIVE_TOOLS]


def session_config(backend, api_key="", model="", endpoint="",
                   instructions="", voice=""):
    """Endpoint, headers and setup message for one live session.

    The Gemini key travels in the URL query because that is the
    only way that API accepts it; callers must not log the URL.
    Everywhere else the key is a header.  A missing key is an error
    here, not a surprise mid-session, except for loopback endpoints
    (a local test server needs no key).
    """
    if backend not in BACKENDS:
        raise RealtimeError(f"unknown realtime backend: {backend!r} "
                            f"(known: {', '.join(BACKENDS)})")
    model = model or _DEFAULT_MODELS[backend]
    instructions = instructions or (
        "You are DeskDora's live voice. Keep replies short. Use the "
        "act tool for desktop steps, find before clicking when you "
        "are unsure, and say what you are about to do.")
    if backend == "gemini-live":
        base = endpoint or (
            "wss://generativelanguage.googleapis.com/ws/"
            "google.ai.generativelanguage.v1beta."
            "GenerativeService.BidiGenerateContent")
        _check_ws_url(base, "Gemini Live")
        if not api_key and "127.0.0.1" not in base \
                and "localhost" not in base:
            raise RealtimeError("Gemini Live needs an API key")
        url = base + ("?key=" + urllib.parse.quote(api_key)
                      if api_key else "")
        setup = {"setup": {
            "model": f"models/{model}",
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig":
                                                 {"voiceName": voice or "Kore"}}}},
            "systemInstruction": {"parts": [{"text": instructions}]},
            "tools": tools_for_backend(backend),
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
        }}
        return {"backend": backend, "model": model, "url": url,
                "headers": {}, "setup": setup,
                "recipient": "Google Gemini Live"}
    if backend == "openai-realtime":
        base = endpoint or "wss://api.openai.com/v1/realtime"
        _check_ws_url(base, "OpenAI Realtime")
        if not api_key and "127.0.0.1" not in base \
                and "localhost" not in base:
            raise RealtimeError("OpenAI Realtime needs an API key")
        url = base + "?model=" + urllib.parse.quote(model)
        setup = {"type": "session.update", "session": {
            "type": "realtime", "model": model,
            "instructions": instructions,
            "output_modalities": ["audio"],
            "audio": {"input": {"transcription":
                                {"model": "gpt-4o-mini-transcribe"},
                                "turn_detection": {"type": "server_vad"}},
                      "output": {"voice": voice or "marin"}},
            "tools": tools_for_backend(backend),
            "tool_choice": "auto",
        }}
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        return {"backend": backend, "model": model, "url": url,
                "headers": headers, "setup": setup,
                "recipient": "OpenAI Realtime"}
    # qwen-realtime: DashScope speaks the OpenAI realtime dialect.
    base = endpoint or "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
    _check_ws_url(base, "Qwen realtime")
    if not api_key and "127.0.0.1" not in base and "localhost" not in base:
        raise RealtimeError("Qwen realtime needs an API key")
    url = base + "?model=" + urllib.parse.quote(model)
    setup = {"type": "session.update", "session": {
        "modalities": ["text", "audio"],
        "voice": voice or "Cherry",
        "instructions": instructions,
        "input_audio_format": "pcm16",
        "output_audio_format": "pcm16",
        "input_audio_transcription": {"model": "gummy-realtime-v1"},
        "turn_detection": {"type": "server_vad"},
        "tools": tools_for_backend(backend),
    }}
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    return {"backend": backend, "model": model, "url": url,
            "headers": headers, "setup": setup,
            "recipient": "Qwen realtime (Alibaba DashScope)"}


# ---------------------------------------------------------------------------
# Event normalisation
# ---------------------------------------------------------------------------

def _event(kind, backend, **fields):
    out = {"kind": kind, "backend": backend}
    out.update(fields)
    return out


def parse_event(backend, raw):
    """One provider event (dict or JSON text) -> one DeskDora event.

    Kinds: session_ready, text, audio (base64 pcm), transcript
    (who: user|agent, final: bool), tool_call (name, arguments,
    call_id), usage, interrupted, turn_complete, error, ignored.
    """
    if backend not in BACKENDS:
        raise RealtimeError(f"unknown realtime backend: {backend!r}")
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except ValueError:
            return _event("error", backend,
                          message="unparseable event from provider")
    if not isinstance(raw, dict):
        return _event("error", backend, message="event is not an object")
    if backend == "gemini-live":
        return _parse_gemini_event(raw)
    return _parse_openai_style_event(backend, raw)


def _parse_gemini_event(raw):
    backend = "gemini-live"
    if "setupComplete" in raw:
        return _event("session_ready", backend)
    if "toolCall" in raw:
        calls = (raw.get("toolCall") or {}).get("functionCalls") or []
        if calls:
            call = calls[0]
            return _event("tool_call", backend,
                          name=str(call.get("name") or ""),
                          arguments=call.get("args") or {},
                          call_id=str(call.get("id") or ""),
                          extra_calls=len(calls) - 1)
        return _event("ignored", backend, provider_type="toolCall")
    if "toolCallCancellation" in raw:
        return _event("interrupted", backend)
    if "error" in raw:
        err = raw.get("error") or {}
        return _event("error", backend,
                      message=str(err.get("message") or err)[:300])
    content = raw.get("serverContent") or {}
    if content.get("interrupted"):
        return _event("interrupted", backend)
    usage = raw.get("usageMetadata")
    if usage and not content:
        return _event("usage", backend, usage=_gemini_usage(usage))
    transcript = content.get("inputTranscription") or {}
    if transcript.get("text"):
        return _event("transcript", backend, who="user",
                      text=str(transcript["text"]), final=False)
    transcript = content.get("outputTranscription") or {}
    if transcript.get("text"):
        return _event("transcript", backend, who="agent",
                      text=str(transcript["text"]), final=False)
    parts = ((content.get("modelTurn") or {}).get("parts")) or []
    for part in parts:
        if not isinstance(part, dict):
            continue
        inline = part.get("inlineData") or {}
        if inline.get("data"):
            return _event("audio", backend, data=inline["data"],
                          mime=str(inline.get("mimeType") or
                                   "audio/pcm;rate=24000"))
        if part.get("text"):
            return _event("text", backend, text=str(part["text"]))
        call = part.get("functionCall")
        if isinstance(call, dict):
            return _event("tool_call", backend,
                          name=str(call.get("name") or ""),
                          arguments=call.get("args") or {},
                          call_id=str(call.get("id") or ""),
                          extra_calls=0)
    if content.get("turnComplete"):
        return _event("turn_complete", backend,
                      usage=_gemini_usage(usage) if usage else None)
    return _event("ignored", backend,
                  provider_type=str(next(iter(raw), "")))


def _gemini_usage(usage):
    return {"input_tokens": usage.get("promptTokenCount") or 0,
            "output_tokens": usage.get("responseTokenCount") or 0,
            "total_tokens": usage.get("totalTokenCount") or 0}


def _parse_openai_style_event(backend, raw):
    etype = str(raw.get("type") or "")
    if etype in ("session.created", "session.updated"):
        return _event("session_ready", backend)
    if etype == "error":
        err = raw.get("error") or {}
        return _event("error", backend,
                      message=str(err.get("message") or err)[:300],
                      code=str(err.get("code") or ""))
    if etype in ("response.output_audio.delta", "response.audio.delta"):
        return _event("audio", backend, data=raw.get("delta") or "",
                      mime="audio/pcm;rate=24000")
    if etype in ("response.output_text.delta", "response.text.delta"):
        return _event("text", backend, text=str(raw.get("delta") or ""))
    if etype in ("response.output_audio_transcript.delta",
                 "response.audio_transcript.delta"):
        return _event("transcript", backend, who="agent",
                      text=str(raw.get("delta") or ""), final=False)
    if etype in ("response.output_audio_transcript.done",
                 "response.audio_transcript.done"):
        return _event("transcript", backend, who="agent",
                      text=str(raw.get("transcript") or ""), final=True)
    if etype == "conversation.item.input_audio_transcription.delta":
        return _event("transcript", backend, who="user",
                      text=str(raw.get("delta") or ""), final=False)
    if etype == "conversation.item.input_audio_transcription.completed":
        return _event("transcript", backend, who="user",
                      text=str(raw.get("transcript") or ""), final=True)
    if etype == "input_audio_buffer.speech_started":
        return _event("interrupted", backend)
    if etype == "response.function_call_arguments.done":
        try:
            arguments = json.loads(raw.get("arguments") or "{}")
        except ValueError:
            arguments = {"_unparseable": str(raw.get("arguments"))[:200]}
        return _event("tool_call", backend,
                      name=str(raw.get("name") or ""),
                      arguments=arguments,
                      call_id=str(raw.get("call_id") or ""),
                      extra_calls=0)
    if etype == "response.done":
        response = raw.get("response") or {}
        usage = response.get("usage") or {}
        return _event("turn_complete", backend, usage={
            "input_tokens": usage.get("input_tokens") or 0,
            "output_tokens": usage.get("output_tokens") or 0,
            "total_tokens": usage.get("total_tokens") or 0} if usage
            else None,
            status=str(response.get("status") or ""))
    return _event("ignored", backend, provider_type=etype)


def tool_result_message(backend, call_id, name, result):
    """The message that answers one tool call, per backend."""
    text = result if isinstance(result, str) else json.dumps(result)
    if backend == "gemini-live":
        return {"toolResponse": {"functionResponses": [
            {"id": call_id, "name": name,
             "response": {"result": text}}]}}
    return {"type": "conversation.item.create",
            "item": {"type": "function_call_output",
                     "call_id": call_id, "output": text}}


# ---------------------------------------------------------------------------
# Tool calls and native computer-use actions -> DeskDora steps
# ---------------------------------------------------------------------------

def map_tool_call(name, arguments, element_count=None):
    """Validate one live tool call.  Returns a dict the agent loop
    can act on; raises RealtimeError for anything malformed.  An
    "act" result carries validated steps, still subject to the
    normal confirmation gate before they run."""
    if name not in _TOOL_NAMES:
        raise RealtimeError(f"live model called an unknown tool: {name!r}")
    if not isinstance(arguments, dict) or "_unparseable" in arguments:
        raise RealtimeError(f"tool {name} arguments are not an object")
    if name == "act":
        steps = arguments.get("steps")
        try:
            steps = validate_plan(steps, element_count=element_count)
        except PlanError as exc:
            raise RealtimeError(f"act steps refused: {exc}")
        return {"tool": "act", "steps": steps}
    if name == "find":
        description = str(arguments.get("description") or "").strip()
        if not description:
            raise RealtimeError("find needs a description")
        return {"tool": "find", "description": description[:300]}
    if name == "check":
        question = str(arguments.get("question") or "").strip()
        if not question:
            raise RealtimeError("check needs a question")
        return {"tool": "check", "question": question[:500]}
    if name == "say":
        text = str(arguments.get("text") or "").strip()
        if not text:
            raise RealtimeError("say needs text")
        return {"tool": "say", "text": text[:1000]}
    if name == "task":
        op = str(arguments.get("op") or "")
        text = str(arguments.get("text") or "").strip()
        if op not in ("add", "activate", "done") or not text:
            raise RealtimeError("task needs op add|activate|done and text")
        return {"tool": "task", "op": op, "text": text[:200]}
    goal = str(arguments.get("goal") or "").strip()
    if not goal:
        raise RealtimeError("delegate needs a goal")
    return {"tool": "delegate", "goal": goal[:2000]}


def _scale_1000(value):
    """Gemini computer-use coordinates are 0..1000; DeskDora
    click_at is 0..10000.  Out-of-range input is refused, not
    clamped into a click somewhere else."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise RealtimeError(f"coordinate is not a number: {value!r}")
    if not 0 <= value <= 1000:
        raise RealtimeError(f"coordinate out of range 0..1000: {value}")
    return int(round(value * 10))


def map_native_action(provider, action):
    """Map one native computer-use action to DeskDora steps.

    provider: "gemini" (function call dict with name/args, optional
    safety_decision) or "openai" (computer tool action dict).
    Returns {"steps": [...], "blocked": reason|None,
    "requires_confirmation": bool, "observation_request": bool}.
    Blocked actions produce no steps; the caller tells the model
    why instead of improvising.
    """
    if not isinstance(action, dict):
        raise RealtimeError("native action is not an object")
    result = {"steps": [], "blocked": None,
              "requires_confirmation": False,
              "observation_request": False}
    if provider == "gemini":
        _map_gemini_action(action, result)
    elif provider == "openai":
        _map_openai_action(action, result)
    else:
        raise RealtimeError(f"unknown native provider: {provider!r}")
    if result["steps"]:
        validate_plan(result["steps"])
    return result


def _blocked(result, reason):
    result["blocked"] = reason
    result["steps"] = []
    return result


def _map_gemini_action(action, result):
    name = str(action.get("name") or "")
    args = action.get("args") or {}
    if not isinstance(args, dict):
        raise RealtimeError("gemini computer-use args are not an object")
    safety = args.get("safety_decision") or action.get("safety_decision")
    if isinstance(safety, dict) and \
            safety.get("decision") == "require_confirmation":
        result["requires_confirmation"] = True
        result["safety_explanation"] = str(
            safety.get("explanation") or "")[:300]
    if name in ("click_at", "hover_at"):
        x, y = _scale_1000(args.get("x")), _scale_1000(args.get("y"))
        if name == "hover_at":
            return _blocked(result, "hover is not a DeskDora step yet")
        result["steps"] = [{"action": "click_at", "x": x, "y": y}]
    elif name == "type_text_at":
        x, y = _scale_1000(args.get("x")), _scale_1000(args.get("y"))
        text = args.get("text")
        if not isinstance(text, str):
            raise RealtimeError("type_text_at needs text")
        steps = [{"action": "click_at", "x": x, "y": y}]
        if args.get("clear_before_typing"):
            steps.append({"action": "key", "key": "ctrl+a"})
        steps.append({"action": "type", "text": text})
        if args.get("press_enter"):
            steps.append({"action": "key", "key": "Return"})
        result["steps"] = steps
    elif name == "key_combination":
        keys = args.get("keys")
        if isinstance(keys, list) and keys:
            combo = "+".join(str(k).strip().lower() for k in keys
                             if str(k).strip())
        else:
            combo = str(args.get("keys") or "").strip().lower()
        if not combo:
            raise RealtimeError("key_combination needs keys")
        result["steps"] = [{"action": "key", "key": combo}]
    elif name in ("scroll_document", "scroll_at"):
        direction = str(args.get("direction") or "down").lower()
        if direction not in ("up", "down"):
            return _blocked(result,
                            f"horizontal scroll ({direction}) is not "
                            "a DeskDora step yet")
        result["steps"] = [{"action": "scroll", "direction": direction}]
    elif name == "drag_and_drop":
        return _blocked(result, "drag is not a DeskDora step yet")
    elif name == "wait_5_seconds":
        result["steps"] = [{"action": "wait", "seconds": 5}]
    elif name == "go_back":
        result["steps"] = [{"action": "key", "key": "alt+Left"}]
    elif name == "go_forward":
        result["steps"] = [{"action": "key", "key": "alt+Right"}]
    elif name == "navigate":
        url = str(args.get("url") or "").strip()
        if not url:
            raise RealtimeError("navigate needs a url")
        result["steps"] = [{"action": "browser_goto", "url": url}]
    elif name == "open_web_browser":
        result["steps"] = [{"action": "browser_goto", "url": "about:blank"}]
    elif name == "search":
        return _blocked(result, "search needs a query the model did "
                                "not supply; use navigate instead")
    else:
        return _blocked(result, f"unknown gemini computer-use "
                                f"action: {name!r}")
    return result


def _map_openai_action(action, result):
    atype = str(action.get("type") or "")
    if atype == "screenshot":
        result["observation_request"] = True
        return result
    if atype in ("click", "double_click", "move"):
        x, y = action.get("x"), action.get("y")
        for value in (x, y):
            if not isinstance(value, int) or isinstance(value, bool) \
                    or not 0 <= value <= 10000:
                raise RealtimeError(
                    f"openai computer coordinate out of range: {value!r}")
        if atype == "move":
            return _blocked(result, "pointer move alone is not a "
                                    "DeskDora step")
        button = str(action.get("button") or "left").lower()
        if button != "left":
            return _blocked(result, f"{button} click is not a "
                                    "DeskDora step yet")
        result["steps"] = [{"action": "click_at", "x": x, "y": y}]
        if atype == "double_click":
            result["steps"].append({"action": "click_at", "x": x, "y": y})
    elif atype == "type":
        text = action.get("text")
        if not isinstance(text, str):
            raise RealtimeError("type action needs text")
        result["steps"] = [{"action": "type", "text": text}]
    elif atype == "keypress":
        keys = action.get("keys")
        if not isinstance(keys, list) or not keys:
            raise RealtimeError("keypress needs a keys list")
        combo = "+".join(str(k).strip().lower() for k in keys
                         if str(k).strip())
        result["steps"] = [{"action": "key", "key": combo}]
    elif atype == "scroll":
        scroll_y = action.get("scroll_y") or 0
        if not isinstance(scroll_y, (int, float)):
            raise RealtimeError("scroll_y is not a number")
        if scroll_y == 0:
            return _blocked(result, "horizontal scroll is not a "
                                    "DeskDora step yet")
        result["steps"] = [{"action": "scroll",
                            "direction": "down" if scroll_y > 0 else "up"}]
    elif atype == "wait":
        result["steps"] = [{"action": "wait", "seconds": 1}]
    elif atype == "drag":
        return _blocked(result, "drag is not a DeskDora step yet")
    else:
        return _blocked(result, f"unknown openai computer action: "
                                f"{atype!r}")
    return result


# ---------------------------------------------------------------------------
# Usage pricing (estimates)
# ---------------------------------------------------------------------------

# USD per million tokens, noted 2026-12-16 from provider pricing
# pages.  Estimates for a cost readout only.
USAGE_PRICING = {
    "openai-realtime": {"input": 4.0, "output": 16.0,
                        "audio_input": 32.0, "audio_output": 64.0},
    "gemini-live": {"input": 0.50, "output": 2.0,
                    "audio_input": 3.0, "audio_output": 12.0},
    "qwen-realtime": {"input": 0.50, "output": 2.0,
                      "audio_input": 4.0, "audio_output": 16.0},
}


class UsageMeter:
    """Accumulate usage events and estimate the running cost."""

    def __init__(self, backend, pricing=None):
        if backend not in BACKENDS:
            raise RealtimeError(f"unknown realtime backend: {backend!r}")
        self.backend = backend
        self.pricing = pricing or USAGE_PRICING[backend]
        self.input_tokens = 0
        self.output_tokens = 0
        self.audio_input_tokens = 0
        self.audio_output_tokens = 0

    def add(self, usage):
        if not isinstance(usage, dict):
            return self.snapshot()
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.output_tokens += int(usage.get("output_tokens") or 0)
        self.audio_input_tokens += int(
            usage.get("audio_input_tokens") or 0)
        self.audio_output_tokens += int(
            usage.get("audio_output_tokens") or 0)
        return self.snapshot()

    def estimated_cost_usd(self):
        p = self.pricing
        return (self.input_tokens * p["input"]
                + self.output_tokens * p["output"]
                + self.audio_input_tokens * p["audio_input"]
                + self.audio_output_tokens * p["audio_output"]) / 1_000_000

    def snapshot(self):
        return {"backend": self.backend,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "audio_input_tokens": self.audio_input_tokens,
                "audio_output_tokens": self.audio_output_tokens,
                "estimated_cost_usd": round(self.estimated_cost_usd(), 6),
                "estimate": True}


# ---------------------------------------------------------------------------
# Decider
# ---------------------------------------------------------------------------

class Decider:
    """Small structured questions answered by any text model.

    `complete(system, user) -> str` is the same shape as a planner's
    complete_text, so a subscription planner, a cloud planner or a
    local model can all sit behind it.  Every answer is parsed
    strictly and every failure fails closed, because these answers
    gate acting: a decider that cannot answer must not wave a step
    through.
    """

    def __init__(self, complete):
        self._complete = complete

    def _ask(self, instruction, context):
        system = ("You answer one small question about a desktop "
                  "task. Reply with ONLY a JSON object, no prose. "
                  + instruction)
        try:
            raw = self._complete(system, context)
        except Exception:
            return None
        if not isinstance(raw, str):
            return None
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(raw[start:end + 1])
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def predicate(self, question, context):
        """True only on a clear yes."""
        data = self._ask('Shape: {"answer": true|false}.', 
                         f"Question: {question}\n\n{context}")
        return bool(data and data.get("answer") is True)

    def choice(self, question, options, context):
        """One of `options`, or None when the answer is anything
        else.  None means do not act on a guess."""
        options = list(options)
        data = self._ask(
            'Shape: {"choice": "<one of the options>"}. Options: '
            + json.dumps(options),
            f"Question: {question}\n\n{context}")
        if data and data.get("choice") in options:
            return data["choice"]
        return None

    def score(self, question, context):
        """0..1, or 1.0 (worst case) when unanswerable.  Used for
        risk, where unknown must read as risky."""
        data = self._ask('Shape: {"score": 0.0 to 1.0}.',
                         f"Question: {question}\n\n{context}")
        value = (data or {}).get("score")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 1.0
        return max(0.0, min(1.0, float(value)))

    # Named uses, so call sites read plainly and the fail-closed
    # direction is fixed in one place.
    def is_addressed_to_agent(self, transcript, context=""):
        return self.predicate(
            "Is this speech addressed to the desktop agent as a "
            "command or question, rather than to another person or "
            "nobody?", f"Speech: {transcript}\n{context}")

    def pick_target(self, description, candidates, context=""):
        return self.choice(
            f"Which candidate is the element described as "
            f"{description!r}?", candidates, context)

    def step_done(self, step, observation_summary):
        return self.predicate(
            "Has this step clearly already taken effect on screen?",
            f"Step: {json.dumps(step)}\nScreen:\n{observation_summary}")

    def risk_score(self, step, context=""):
        return self.score(
            "How risky is running this step without asking the user "
            "first? 0 is harmless navigation, 1 is destructive, "
            "sending, paying or irreversible.",
            f"Step: {json.dumps(step)}\n{context}")

    def needs_replan(self, goal, observation_summary, history=""):
        data = self._ask(
            'Shape: {"answer": true|false}. Answer true unless the '
            "current plan plainly still fits the screen.",
            f"Goal: {goal}\nHistory: {history}\nScreen:\n"
            f"{observation_summary}")
        # Fail closed the other way here: unanswerable means replan.
        return not (data and data.get("answer") is False)


# ---------------------------------------------------------------------------
# Streaming plan parser
# ---------------------------------------------------------------------------

class IncrementalPlanParser:
    """Feed model output chunks, get complete validated steps out.

    Accepts both shapes models actually stream: a JSON array of step
    objects, and one JSON object per line.  A step is emitted only
    when its closing brace has arrived and it passes validate_plan
    on its own.  Fragments that complete but do not validate land
    in `rejected` with the reason; text that never completes stays
    buffered and `finish()` reports it instead of guessing.
    """

    def __init__(self, element_count=None):
        self.element_count = element_count
        self._buffer = ""
        self.rejected = []
        self.emitted = 0

    def feed(self, chunk):
        if not isinstance(chunk, str):
            raise RealtimeError("stream chunk must be text")
        self._buffer += chunk
        steps = []
        while True:
            fragment, rest = self._next_object(self._buffer)
            if fragment is None:
                break
            self._buffer = rest
            try:
                step = json.loads(fragment)
            except ValueError as exc:
                self.rejected.append({"fragment": fragment[:200],
                                      "reason": f"invalid JSON: {exc}"})
                continue
            if isinstance(step, dict) and "steps" in step:
                candidates = step["steps"]
            else:
                candidates = [step]
            for candidate in candidates:
                try:
                    validate_plan([candidate],
                                  element_count=self.element_count)
                except PlanError as exc:
                    self.rejected.append(
                        {"fragment": json.dumps(candidate)[:200],
                         "reason": str(exc)})
                    continue
                steps.append(candidate)
                self.emitted += 1
        return steps

    def finish(self):
        """End of stream.  Returns leftover unparsed text (empty
        when the stream ended cleanly)."""
        leftover = self._buffer.strip().strip("[],").strip()
        self._buffer = ""
        return leftover

    @staticmethod
    def _next_object(text):
        """First complete {...} object in text, honouring strings
        and escapes, plus the unconsumed rest.  Leading array
        punctuation, bullets, numbering and code fences are skipped
        because models emit them even when told not to."""
        i = 0
        while i < len(text) and text[i] not in "{":
            i += 1
        if i >= len(text):
            # Keep a possible partial fence/bullet tail?  Nothing
            # before the first brace can become a step, but a chunk
            # boundary could split "```json" - harmless either way.
            return None, text[-8:] if len(text) > 8 else text
        depth = 0
        in_string = False
        escaped = False
        for j in range(i, len(text)):
            ch = text[j]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[i:j + 1], text[j + 1:]
        return None, text[i:]


# Re-exported so callers catching catalog errors around endpoint
# checks have one import site.
__all__ = ["BACKENDS", "LIVE_TOOLS", "CatalogError", "Decider",
           "IncrementalPlanParser", "RealtimeError", "UsageMeter",
           "map_native_action", "map_tool_call", "parse_event",
           "session_config", "tool_result_message", "tools_for_backend"]
