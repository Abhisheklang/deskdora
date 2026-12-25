"""Voice: speech out (TTS) and speech in (STT).

Offline engines are the default.  Cloud transcription providers
(OpenAI, Groq and other OpenAI-compatible endpoints, Gemini inline
audio) exist in the registry at the bottom of this module and are
used only when the user picks one and supplies a key; the settings
UI must name the recipient before audio leaves the machine, the
same disclosure rule as the planners.

**Speech out** - engines, in preference order:
  1. ``espeak-ng`` / ``espeak`` (system binary; tiny, robotic, always
     offline).  Speaking renders through the default audio device;
     ``render()`` writes a WAV file instead, which is how the feature
     is verified on a headless machine with no sound card.
  2. ``pyttsx3`` (Python library; itself usually backed by espeak).
  3. ``null`` - no engine; ``speak()`` reports False honestly.

**Speech in** - a pipeline with a pluggable engine:
  ``transcribe(wav_path)`` tries PocketSphinx (fully offline, small,
  weak accuracy) and then Vosk (offline, needs a separately downloaded
  model directory).  If no engine is installed, TranscriptionError
  says exactly that.  The pipeline - WAV in, text out, text handed to
  the planner - is unit-tested with a fake engine; the real engines'
  accuracy is whatever it is, and the module never dresses it up.

Nothing in here raises into the agent loop: a voice failure must
never fail a desktop task.
"""
from __future__ import annotations
import logging

import os
import shutil
import subprocess
import threading

log=logging.getLogger(__name__)


class VoiceError(RuntimeError):
    pass


class TranscriptionError(VoiceError):
    """Speech-in failure.  `reason` is a stable code the UI can
    phrase plainly (missing_key, unauthorized, rate_limited,
    too_long, unsupported_format, unreachable, empty, no_engine,
    unknown).  Provider response text is never copied into the
    message: it can echo request details and it is not written for
    our users anyway."""

    def __init__(self, message, reason="unknown"):
        super().__init__(message)
        self.reason = reason


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------

class EspeakTTS:
    name = "espeak"

    def __init__(self, binary):
        self.binary = binary

    def speak(self, text):
        try:
            subprocess.run([self.binary, text], timeout=60,
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            return True
        except Exception:
            return False

    def render(self, text, wav_path):
        res = subprocess.run([self.binary, "-w", wav_path, text],
                             capture_output=True, text=True, timeout=60)
        if res.returncode != 0 or not os.path.exists(wav_path):
            raise VoiceError(f"espeak render failed: {res.stderr.strip()}")
        return wav_path


class Pyttsx3TTS:
    name = "pyttsx3"

    def speak(self, text):
        try:
            import pyttsx3
            engine = pyttsx3.init()
            engine.say(text)
            engine.runAndWait()
            return True
        except Exception:
            return False

    def render(self, text, wav_path):
        try:
            import pyttsx3
            engine = pyttsx3.init()
            engine.save_to_file(text, wav_path)
            engine.runAndWait()
        except Exception as exc:
            raise VoiceError(f"pyttsx3 render failed: {exc}")
        if not os.path.exists(wav_path):
            raise VoiceError("pyttsx3 render produced no file")
        return wav_path


class NullTTS:
    name = "null"

    def speak(self, text):
        return False

    def render(self, text, wav_path):
        raise VoiceError("no TTS engine available on this machine")


def get_tts():
    """Best available speech-out engine (never raises)."""
    for binary in ("espeak-ng", "espeak"):
        path = shutil.which(binary)
        if path:
            return EspeakTTS(path)
    try:
        import pyttsx3  # noqa: F401
        return Pyttsx3TTS()
    except Exception:
        return NullTTS()


def tts_status():
    engine = get_tts()
    return {"engine": engine.name, "available": engine.name != "null"}


def speak(text, engine=None):
    """Speak asynchronously; returns immediately.  False if no engine
    or the utterance failed to start."""
    engine = engine or get_tts()
    if engine.name == "null" or not text:
        return False
    threading.Thread(target=engine.speak, args=(text,), daemon=True).start()
    return True


def render_speech(text, wav_path, engine=None):
    engine = engine or get_tts()
    return engine.render(text, wav_path)


# ---------------------------------------------------------------------------
# STT
# ---------------------------------------------------------------------------

class PocketSphinxTranscriber:
    name = "pocketsphinx"

    def transcribe(self, wav_path):
        try:
            from pocketsphinx import AudioFile
        except ImportError as exc:
            raise TranscriptionError(
                "pocketsphinx is not installed") from exc
        text = ""
        for phrase in AudioFile(audio_file=wav_path):
            text += str(phrase) + " "
        return text.strip()


class VoskTranscriber:
    name = "vosk"

    def __init__(self, model_path):
        self.model_path = model_path

    def transcribe(self, wav_path):
        try:
            import vosk
        except ImportError as exc:
            raise TranscriptionError("vosk is not installed") from exc
        import json
        import wave
        wf = wave.open(wav_path, "rb")
        model = vosk.Model(self.model_path)
        rec = vosk.KaldiRecognizer(model, wf.getframerate())
        while True:
            data = wf.readframes(4000)
            if not data:
                break
            rec.AcceptWaveform(data)
        return json.loads(rec.FinalResult()).get("text", "").strip()


class FakeTranscriber:
    """Deterministic stand-in used by tests (and only by tests)."""

    name = "fake"

    def __init__(self, text=""):
        self.text = text

    def transcribe(self, wav_path):
        if not os.path.exists(wav_path):
            raise TranscriptionError(f"no such file: {wav_path}")
        return self.text


def get_transcriber(model_path=None):
    """Best available speech-in engine, or None (with the reason
    available via stt_status()).  Vosk with a model is preferred -
    its recognition quality is markedly better than PocketSphinx's
    small built-in model."""
    model_path = model_path or os.environ.get("DESKDORA_VOSK_MODEL", "")
    if model_path and os.path.isdir(model_path):
        try:
            import vosk  # noqa: F401
            return VoskTranscriber(model_path)
        except Exception as _exc:
            log.warning('suppressed error in voice: %s',_exc)
    try:
        import pocketsphinx  # noqa: F401
        return PocketSphinxTranscriber()
    except Exception as _exc:
        log.warning('suppressed error in voice: %s',_exc)
    return None


def stt_status(model_path=None):
    engine = get_transcriber(model_path)
    if engine is None:
        return {"engine": None, "available": False,
                "note": "no offline STT engine installed "
                        "(pocketsphinx or vosk+model)"}
    return {"engine": engine.name, "available": True}


def transcribe(wav_path, engine=None):
    engine = engine or get_transcriber()
    if engine is None:
        raise TranscriptionError(
            "no offline speech-to-text engine is installed on this "
            "machine (looked for pocketsphinx, then vosk with a model "
            "at $DESKDORA_VOSK_MODEL)")
    return engine.transcribe(wav_path)


def voice_status():
    return {"tts": tts_status(), "stt": stt_status()}


def voice_providers_status(settings_by_provider=None):
    """Full voice picture for Settings: engines, the STT registry
    with recipient disclosure lines, microphones and languages."""
    return {"tts": tts_status(), "stt": stt_status(),
            "stt_providers": stt_registry_status(
                settings_by_provider),
            "microphones": list_microphones(),
            "languages": list(SUPPORTED_LANGUAGES)}


# ---------------------------------------------------------------------------
# Speech-in provider registry
# ---------------------------------------------------------------------------
#
# One registry over local engines and opt-in cloud transcription.
# Every transcriber answers transcribe(wav_path, language=None) and
# raises TranscriptionError with a reason code.  HTTP providers take
# an injectable `opener` (urllib-shaped) so tests run against fakes
# and no audio or key leaves the machine in the test suite.

import base64
import json
import math
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave

SUPPORTED_LANGUAGES = (
    "auto", "en", "hi", "es", "fr", "de", "pt", "it", "nl", "ja",
    "ko", "zh", "ar", "ru", "ur", "bn", "ta", "te", "mr", "gu",
)


def validate_language(code):
    """Normalise a speech language setting.  'auto' (or empty) lets
    the provider detect; anything else must be a known code, so a
    typo fails in Settings instead of mid-utterance."""
    code = str(code or "auto").strip().lower()
    if code in ("", "auto"):
        return "auto"
    if code not in SUPPORTED_LANGUAGES:
        raise VoiceError(
            f"unsupported speech language: {code!r} "
            f"(known: {', '.join(SUPPORTED_LANGUAGES)})")
    return code


def _check_speech_url(url, label, loopback_only=False):
    parsed = urllib.parse.urlparse(url or "")
    host = (parsed.hostname or "").lower()
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if loopback_only:
        if parsed.scheme in ("http", "https") and loopback:
            return url.rstrip("/")
        raise TranscriptionError(
            f"{label} must stay on this machine (loopback address); "
            f"refusing {url!r}", reason="unreachable")
    if parsed.scheme == "https" and host:
        return url.rstrip("/")
    if parsed.scheme == "http" and loopback:
        return url.rstrip("/")
    raise TranscriptionError(
        f"{label} endpoint must be https (or http to this machine "
        f"only); refusing to send audio to {url!r}",
        reason="unreachable")


def wav_duration_seconds(wav_path):
    try:
        with wave.open(wav_path, "rb") as wf:
            rate = wf.getframerate()
            return wf.getnframes() / rate if rate else 0.0
    except (wave.Error, EOFError, OSError) as exc:
        raise TranscriptionError(
            "audio is not a readable WAV file",
            reason="unsupported_format") from exc


def wav_rms(wav_path):
    """Root-mean-square level of a 16-bit mono/stereo WAV, 0..1."""
    try:
        with wave.open(wav_path, "rb") as wf:
            frames = wf.readframes(wf.getnframes())
            width = wf.getsampwidth()
    except (wave.Error, EOFError, OSError) as exc:
        raise TranscriptionError(
            "audio is not a readable WAV file",
            reason="unsupported_format") from exc
    if width != 2 or not frames:
        return 0.0
    samples = struct.unpack(f"<{len(frames) // 2}h", frames)
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0


def is_silent_wav(wav_path, threshold=0.004):
    """Silence gate: near-silent audio is never transcribed or sent
    anywhere.  Push-to-talk with nothing said costs no request."""
    return wav_rms(wav_path) < threshold


_NOISE_TAG = re.compile(
    r"[\[(<]\s*(noise|music|inaudible|silence|laughter|applause|"
    r"background[^)\]>]*|blank_audio)\s*[\])>]", re.IGNORECASE)
_SPECIAL_TOKEN = re.compile(r"<\|[^|]*\|>")


def clean_transcript(text):
    """Strip provider noise tags and special tokens, collapse
    whitespace.  Words the user said are never rewritten."""
    text = _SPECIAL_TOKEN.sub(" ", str(text or ""))
    text = _NOISE_TAG.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _http_error_reason(status):
    if status in (401, 403):
        return "unauthorized"
    if status == 429:
        return "rate_limited"
    if status == 413:
        return "too_long"
    if status in (400, 415, 422):
        return "unsupported_format"
    return "unknown"


_REASON_TEXT = {
    "missing_key": "no API key is configured for {label}",
    "unauthorized": "{label} refused the API key",
    "rate_limited": "{label} is rate limiting transcription; "
                    "try again shortly",
    "too_long": "the recording is too long for {label}",
    "unsupported_format": "{label} could not read this audio",
    "unreachable": "{label} could not be reached",
    "empty": "{label} heard no speech in the recording",
    "no_engine": "no speech-to-text engine is available",
    "unknown": "{label} transcription failed",
}


def _speech_error(label, reason):
    return TranscriptionError(
        _REASON_TEXT.get(reason, _REASON_TEXT["unknown"]).format(
            label=label),
        reason=reason)


def _multipart_body(fields, file_field, filename, file_bytes,
                    file_type="audio/wav"):
    boundary = "deskdora-" + uuid.uuid4().hex
    chunks = []
    for name, value in fields.items():
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{name}"\r\n\r\n{value}\r\n'.encode())
    chunks.append(
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {file_type}\r\n\r\n".encode())
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class _HttpTranscriber:
    """Shared HTTP plumbing: key check, silence gate, duration cap,
    error classification, transcript cleaning."""

    name = "http"
    label = "Transcription"
    max_seconds = None
    loopback_only = False

    def __init__(self, api_key="", model="", base_url="", opener=None,
                 timeout=60):
        self.api_key = api_key or ""
        self.model = model
        self.base_url = base_url
        self._opener = opener or urllib.request.urlopen
        self.timeout = timeout

    def _request(self, url, body, headers):
        req = urllib.request.Request(url, data=body, headers=headers)
        try:
            with self._opener(req, timeout=self.timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            raise _speech_error(self.label,
                                _http_error_reason(exc.code))
        except (urllib.error.URLError, TimeoutError, OSError):
            raise _speech_error(self.label, "unreachable")
        except ValueError:
            raise _speech_error(self.label, "unknown")

    def _prepare(self, wav_path):
        if not os.path.exists(wav_path):
            raise TranscriptionError(f"no such file: {wav_path}",
                                     reason="unsupported_format")
        if self.max_seconds is not None:
            if wav_duration_seconds(wav_path) > self.max_seconds:
                raise _speech_error(self.label, "too_long")
        if is_silent_wav(wav_path):
            return None  # silence: nothing to send, empty transcript
        with open(wav_path, "rb") as fh:
            return fh.read()

    def _finish(self, text):
        cleaned = clean_transcript(text)
        if not cleaned:
            raise _speech_error(self.label, "empty")
        return cleaned


class OpenAICompatibleTranscriber(_HttpTranscriber):
    """OpenAI / Groq / any endpoint speaking POST
    /audio/transcriptions with multipart form data."""

    def __init__(self, name, label, base_url, default_model,
                 api_key="", model="", opener=None, timeout=60,
                 max_seconds=None, key_required=True):
        super().__init__(api_key=api_key, model=model or default_model,
                         base_url=base_url, opener=opener,
                         timeout=timeout)
        self.name = name
        self.label = label
        self.max_seconds = max_seconds
        self.key_required = key_required

    def transcribe(self, wav_path, language=None):
        if self.key_required and not self.api_key:
            raise _speech_error(self.label, "missing_key")
        audio = self._prepare(wav_path)
        if audio is None:
            return ""
        base = _check_speech_url(self.base_url, self.label)
        fields = {"model": self.model, "response_format": "json"}
        language = validate_language(language)
        if language != "auto":
            fields["language"] = language
        body, content_type = _multipart_body(
            fields, "file", os.path.basename(wav_path) or "audio.wav",
            audio)
        headers = {"Content-Type": content_type}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        data = self._request(base + "/audio/transcriptions", body,
                             headers)
        return self._finish((data or {}).get("text", ""))


class GeminiTranscriber(_HttpTranscriber):
    """Gemini inline-audio transcription: the WAV rides base64 in a
    generateContent call.  Inline payloads have a size ceiling, so
    long recordings are refused before upload, not after."""

    name = "gemini"
    label = "Google Gemini"
    max_seconds = 300
    max_bytes = 18 * 1024 * 1024

    def __init__(self, api_key="", model="gemini-2.5-flash",
                 base_url="https://generativelanguage.googleapis.com"
                          "/v1beta",
                 opener=None, timeout=60):
        super().__init__(api_key=api_key, model=model,
                         base_url=base_url, opener=opener,
                         timeout=timeout)

    def transcribe(self, wav_path, language=None):
        if not self.api_key:
            raise _speech_error(self.label, "missing_key")
        audio = self._prepare(wav_path)
        if audio is None:
            return ""
        if len(audio) > self.max_bytes:
            raise _speech_error(self.label, "too_long")
        base = _check_speech_url(self.base_url, self.label)
        language = validate_language(language)
        prompt = "Transcribe this audio exactly. Reply with only " \
                 "the transcript."
        if language != "auto":
            prompt += f" The speech is in language code {language}."
        body = json.dumps({
            "contents": [{"role": "user", "parts": [
                {"text": prompt},
                {"inline_data": {
                    "mime_type": "audio/wav",
                    "data": base64.b64encode(audio).decode()}}]}],
        }).encode()
        data = self._request(
            f"{base}/models/{self.model}:generateContent", body,
            {"Content-Type": "application/json",
             "x-goog-api-key": self.api_key})
        candidates = (data or {}).get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts")
                 if candidates else []) or []
        return self._finish("".join(p.get("text", "") for p in parts))


class LocalWhisperTranscriber(_HttpTranscriber):
    """A whisper.cpp-style server on this machine (loopback only,
    enforced).  Audio never leaves the computer."""

    name = "whisper-local"
    label = "Local Whisper"
    loopback_only = True

    def __init__(self, base_url="http://127.0.0.1:8080", model="",
                 opener=None, timeout=120):
        super().__init__(model=model, base_url=base_url,
                         opener=opener, timeout=timeout)

    def transcribe(self, wav_path, language=None):
        audio = self._prepare(wav_path)
        if audio is None:
            return ""
        base = _check_speech_url(self.base_url, self.label,
                                 loopback_only=True)
        fields = {"response_format": "json"}
        language = validate_language(language)
        if language != "auto":
            fields["language"] = language
        body, content_type = _multipart_body(
            fields, "file", os.path.basename(wav_path) or "audio.wav",
            audio)
        data = self._request(base + "/inference", body,
                             {"Content-Type": content_type})
        return self._finish((data or {}).get("text", ""))


# Registry: id -> how to build it and what the settings UI must say.
# `recipient` is the disclosure line: who receives the audio.
STT_PROVIDERS = {
    "pocketsphinx": {"label": "PocketSphinx (offline)",
                     "kind": "local", "needs_key": False,
                     "recipient": "nobody - runs on this machine"},
    "vosk": {"label": "Vosk (offline)", "kind": "local",
             "needs_key": False,
             "recipient": "nobody - runs on this machine"},
    "whisper-local": {"label": "Local Whisper server", "kind": "local",
                      "needs_key": False,
                      "recipient": "nobody - runs on this machine",
                      "default_base_url": "http://127.0.0.1:8080"},
    "openai": {"label": "OpenAI transcription", "kind": "cloud",
               "needs_key": True, "env_key": "OPENAI_API_KEY",
               "recipient": "OpenAI",
               "default_base_url": "https://api.openai.com/v1",
               "default_model": "gpt-4o-mini-transcribe"},
    "groq": {"label": "Groq transcription", "kind": "cloud",
             "needs_key": True, "env_key": "GROQ_API_KEY",
             "recipient": "Groq",
             "default_base_url": "https://api.groq.com/openai/v1",
             "default_model": "whisper-large-v3-turbo"},
    "openai-compatible": {
        "label": "OpenAI-compatible transcription", "kind": "cloud",
        "needs_key": True, "env_key": None,
        "recipient": "the endpoint you configure",
        "default_base_url": "", "default_model": "whisper-1"},
    "gemini": {"label": "Google Gemini transcription", "kind": "cloud",
               "needs_key": True, "env_key": "GEMINI_API_KEY",
               "recipient": "Google Gemini",
               "default_model": "gemini-2.5-flash"},
    # DeepSeek has no widely documented public ASR endpoint, so this
    # entry requires a configured base URL and enforces a short
    # duration cap; it is never a silent default.
    "deepseek-asr": {
        "label": "DeepSeek ASR (configured endpoint)", "kind": "cloud",
        "needs_key": True, "env_key": "DEEPSEEK_API_KEY",
        "recipient": "the DeepSeek endpoint you configure",
        "default_base_url": "", "default_model": "deepseek-asr",
        "max_seconds": 60},
    "fake": {"label": "Fake (tests only)", "kind": "local",
             "needs_key": False, "recipient": "nobody"},
}


def make_transcriber(provider_id, settings=None, opener=None):
    """Build one registry transcriber from settings
    {api_key, model, base_url, model_path, fake_text}.  A key may
    come from the provider's environment variable when settings do
    not carry one; the value is used, never logged or returned."""
    settings = settings or {}
    spec = STT_PROVIDERS.get(provider_id)
    if spec is None:
        raise TranscriptionError(
            f"unknown speech-to-text provider: {provider_id!r}",
            reason="no_engine")
    api_key = str(settings.get("api_key") or "")
    if not api_key and spec.get("env_key"):
        api_key = os.environ.get(spec["env_key"], "")
    model = str(settings.get("model") or spec.get("default_model")
                or "")
    base_url = str(settings.get("base_url")
                   or spec.get("default_base_url") or "")
    if provider_id == "fake":
        return FakeTranscriber(str(settings.get("fake_text") or ""))
    if provider_id == "pocketsphinx":
        return PocketSphinxTranscriber()
    if provider_id == "vosk":
        model_path = str(settings.get("model_path")
                         or os.environ.get("DESKDORA_VOSK_MODEL", ""))
        if not model_path:
            raise TranscriptionError(
                "Vosk needs a model directory (Settings or "
                "$DESKDORA_VOSK_MODEL)", reason="no_engine")
        return VoskTranscriber(model_path)
    if provider_id == "whisper-local":
        return LocalWhisperTranscriber(base_url=base_url, model=model,
                                       opener=opener)
    if provider_id == "gemini":
        return GeminiTranscriber(api_key=api_key, model=model,
                                 opener=opener)
    if provider_id in ("openai-compatible", "deepseek-asr") \
            and not base_url:
        raise TranscriptionError(
            f"{spec['label']} needs a base URL in Settings first",
            reason="unreachable")
    return OpenAICompatibleTranscriber(
        provider_id, spec["label"], base_url, model, api_key=api_key,
        model=model, opener=opener,
        max_seconds=spec.get("max_seconds"))


def stt_registry_status(settings_by_provider=None):
    """Settings-picker rows: label, local/cloud, recipient line, and
    whether a key is present (never the key itself)."""
    settings_by_provider = settings_by_provider or {}
    rows = []
    for provider_id, spec in STT_PROVIDERS.items():
        if provider_id == "fake":
            continue
        settings = settings_by_provider.get(provider_id) or {}
        has_key = bool(settings.get("api_key")) or bool(
            spec.get("env_key") and os.environ.get(spec["env_key"]))
        rows.append({
            "id": provider_id, "label": spec["label"],
            "kind": spec["kind"], "recipient": spec["recipient"],
            "needs_key": spec["needs_key"],
            "key_present": has_key if spec["needs_key"] else None,
            "default_model": spec.get("default_model"),
            "languages": list(SUPPORTED_LANGUAGES),
        })
    return rows


def transcribe_with(provider_id, wav_path, settings=None,
                    language=None, opener=None):
    engine = make_transcriber(provider_id, settings, opener=opener)
    if isinstance(engine, (PocketSphinxTranscriber, VoskTranscriber,
                           FakeTranscriber)):
        return clean_transcript(engine.transcribe(wav_path))
    return engine.transcribe(wav_path, language=language)


def list_microphones():
    """Microphone picker data.  Uses sounddevice or PyAudio when
    installed; otherwise an honest empty list with the reason.
    Never raises, never opens a device."""
    try:
        import sounddevice
        devices = []
        for index, device in enumerate(sounddevice.query_devices()):
            if device.get("max_input_channels", 0) > 0:
                devices.append({"id": index,
                                "name": str(device.get("name") or
                                            f"Microphone {index}")})
        return {"microphones": devices, "available": bool(devices),
                "note": "" if devices else "no input devices found"}
    except Exception as _exc:
        log.warning('suppressed error in voice: %s',_exc)
    try:
        import pyaudio
        audio = pyaudio.PyAudio()
        try:
            devices = []
            for index in range(audio.get_device_count()):
                info = audio.get_device_info_by_index(index)
                if info.get("maxInputChannels", 0) > 0:
                    devices.append({"id": index,
                                    "name": str(info.get("name") or
                                                f"Microphone {index}")})
            return {"microphones": devices,
                    "available": bool(devices),
                    "note": "" if devices else "no input devices found"}
        finally:
            audio.terminate()
    except Exception:
        return {"microphones": [], "available": False,
                "note": "no audio input library installed "
                        "(sounddevice or pyaudio)"}


# ---------------------------------------------------------------------------
# Voice activity, push-to-talk, partials, early intent, stop words
# ---------------------------------------------------------------------------

def _pcm_rms(frame):
    if isinstance(frame, (bytes, bytearray)):
        if len(frame) < 2:
            return 0.0
        samples = struct.unpack(f"<{len(frame) // 2}h",
                                bytes(frame[:len(frame) // 2 * 2]))
    else:
        samples = list(frame)
    if not samples:
        return 0.0
    return math.sqrt(sum(float(s) * float(s) for s in samples)
                     / len(samples)) / 32768.0


class VoiceActivityDetector:
    """Adaptive-noise-floor VAD over 16-bit PCM frames.

    Feed frames (bytes or sample lists); get events back:
    ("speech_start", preroll_bytes), ("speech", frame),
    ("speech_end", utterance_bytes).  The noise floor follows quiet
    frames, so a fan or a quiet room both calibrate themselves.
    Pre-roll keeps the audio just before speech was detected, so
    the first syllable is not clipped.  A hangover of quiet frames
    must pass before speech_end, so pauses between words do not
    chop one command into three.
    """

    def __init__(self, preroll_frames=5, hangover_frames=8,
                 floor_ratio=3.0, min_level=0.01, floor_rate=0.05):
        self.preroll_frames = preroll_frames
        self.hangover_frames = hangover_frames
        self.floor_ratio = floor_ratio
        self.min_level = min_level
        self.floor_rate = floor_rate
        self.noise_floor = 0.001
        self.speaking = False
        self._preroll = []
        self._utterance = []
        self._quiet_run = 0

    def _frame_bytes(self, frame):
        if isinstance(frame, (bytes, bytearray)):
            return bytes(frame)
        return struct.pack(f"<{len(frame)}h",
                           *[max(-32768, min(32767, int(s)))
                             for s in frame])

    def feed(self, frame):
        level = _pcm_rms(frame)
        threshold = max(self.min_level,
                        self.noise_floor * self.floor_ratio)
        is_speech = level > threshold
        events = []
        if not self.speaking:
            if is_speech:
                self.speaking = True
                self._quiet_run = 0
                preroll = b"".join(self._preroll)
                self._utterance = [preroll, self._frame_bytes(frame)]
                self._preroll = []
                events.append(("speech_start", preroll))
                events.append(("speech", self._frame_bytes(frame)))
            else:
                # Learn the room while nobody is talking.
                self.noise_floor = (
                    (1 - self.floor_rate) * self.noise_floor
                    + self.floor_rate * max(level, 1e-6))
                self._preroll.append(self._frame_bytes(frame))
                self._preroll = self._preroll[-self.preroll_frames:]
            return events
        self._utterance.append(self._frame_bytes(frame))
        events.append(("speech", self._frame_bytes(frame)))
        if is_speech:
            self._quiet_run = 0
        else:
            self._quiet_run += 1
            if self._quiet_run >= self.hangover_frames:
                self.speaking = False
                utterance = b"".join(self._utterance)
                self._utterance = []
                self._quiet_run = 0
                events.append(("speech_end", utterance))
        return events

    def flush(self):
        """Force speech_end at push-to-talk release."""
        if not self.speaking:
            return []
        self.speaking = False
        utterance = b"".join(self._utterance)
        self._utterance = []
        return [("speech_end", utterance)]


class PushToTalk:
    """Hold-to-talk state machine.  The microphone counts as open
    only while held; frames arriving while not held are dropped,
    and a maximum hold stops capture even if the key sticks."""

    def __init__(self, max_seconds=60, clock=time.monotonic):
        self.max_seconds = max_seconds
        self._clock = clock
        self.held = False
        self._pressed_at = None
        self.frames = []

    def press(self):
        if self.held:
            return False
        self.held = True
        self._pressed_at = self._clock()
        self.frames = []
        return True

    def release(self):
        if not self.held:
            return None
        self.held = False
        audio = b"".join(self.frames)
        self.frames = []
        return audio

    def feed(self, frame):
        """True when the frame was captured.  Past max_seconds the
        capture stops and further frames are refused."""
        if not self.held:
            return False
        if self._clock() - self._pressed_at > self.max_seconds:
            self.held = False
            return False
        self.frames.append(bytes(frame) if isinstance(
            frame, (bytes, bytearray)) else frame)
        return True

    @property
    def capturing(self):
        return self.held


def write_wav_bytes(pcm_bytes, sample_rate=16000):
    """Wrap raw 16-bit mono PCM as WAV bytes (for partial
    transcription of audio captured so far)."""
    import io
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buffer.getvalue()


class PartialTranscriber:
    """Transcribe the growing utterance about once a second so the
    UI can show words as they land and early intent can fire.

    `transcribe_bytes(wav_bytes) -> text` is injected: a local
    engine wrapper in production, a script in tests.  Partials are
    advisory; the final transcript always replaces them.
    """

    def __init__(self, transcribe_bytes, interval=1.0,
                 sample_rate=16000, clock=time.monotonic):
        self._transcribe = transcribe_bytes
        self.interval = interval
        self.sample_rate = sample_rate
        self._clock = clock
        self._audio = bytearray()
        self._last_at = None
        self.latest = ""

    def feed(self, pcm_frame):
        """Returns a new partial transcript, or None when it is not
        time yet or the engine failed (partials never raise)."""
        self._audio.extend(pcm_frame)
        now = self._clock()
        if self._last_at is not None \
                and now - self._last_at < self.interval:
            return None
        self._last_at = now
        try:
            text = clean_transcript(self._transcribe(
                write_wav_bytes(bytes(self._audio), self.sample_rate)))
        except Exception:
            return None
        if text and text != self.latest:
            self.latest = text
            return text
        return None

    def final(self):
        try:
            text = clean_transcript(self._transcribe(
                write_wav_bytes(bytes(self._audio), self.sample_rate)))
        except Exception:
            text = ""
        self._audio = bytearray()
        self._last_at = None
        final_text = text or self.latest
        self.latest = ""
        return final_text


# Stop phrases across the languages DeskDora users speak.  A phrase
# stops the task only when it is the whole utterance, or the stop
# word plus addressing/politeness - "stop the timer" is a task, not
# a stop, and must never kill the run.
_STOP_PHRASES = {
    "stop", "halt", "cancel", "abort", "enough", "quit",
    "ruk jao", "rukjao", "band karo", "bandh karo", "ruko",
    "alto", "para", "detente", "cancela",
    "arrête", "arrete", "annule",
    "stopp", "abbrechen", "halt an",
    "para aí", "pare", "cancela isso",
    "fermati", "annulla",
    "stop ermee", "annuleer",
    "yamete", "tomete",
}
_STOP_WORDS = {"stop", "halt", "cancel", "abort", "stopp", "para",
               "pare", "ruko"}
_STOP_COMPANIONS = {"please", "now", "deskdora", "computer", "it",
                    "that", "this", "there", "right"}


def _normalise_speech(text):
    text = clean_transcript(text).lower()
    text = re.sub(r"[^\w\sÀ-ÿ]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def is_stop_command(text):
    """True when the utterance means stop the current task."""
    normalised = _normalise_speech(text)
    if not normalised:
        return False
    if normalised in _STOP_PHRASES:
        return True
    tokens = normalised.split()
    if tokens[0] in ("please",) and len(tokens) > 1:
        tokens = tokens[1:]
        if " ".join(tokens) in _STOP_PHRASES:
            return True
    if tokens[0] in _STOP_WORDS:
        rest = tokens[1:]
        # "stop", "stop now", "stop please deskdora" stop the task.
        # "stop the timer" names an object: it is a task.
        return all(token in _STOP_COMPANIONS for token in rest)
    if tokens[-1] in _STOP_WORDS and len(tokens) <= 3:
        return all(token in _STOP_COMPANIONS for token in tokens[:-1])
    return False


_WAKE_WORDS = ("deskdora", "hey deskdora", "computer", "hey computer")
_COMMAND_VERBS = {
    "open", "close", "click", "type", "scroll", "search", "find",
    "show", "play", "pause", "send", "save", "delete", "move",
    "copy", "paste", "write", "read", "tell", "set", "turn",
    "launch", "start", "stop", "go", "take", "make", "create",
    "organise", "organize", "rename", "download", "upload", "print",
    "remind", "check", "summarise", "summarize", "translate",
}


class EarlyIntentDetector:
    """Fire once when a partial transcript already contains a
    complete command addressed to the agent, instead of waiting
    for silence.  Conservative on purpose: a wake word or a clear
    command verb, enough words to be a command, and the same text
    seen twice (the partial stopped growing) or ending punctuation.
    A `decider` callable (text -> bool) can replace the addressed
    check with the realtime Decider; its errors mean not addressed.
    """

    def __init__(self, decider=None, min_words=3):
        self._decider = decider
        self.min_words = min_words
        self._last = ""
        self._fired = False

    def reset(self):
        self._last = ""
        self._fired = False

    def _addressed(self, normalised):
        if self._decider is not None:
            try:
                return bool(self._decider(normalised))
            except Exception:
                return False
        if any(normalised.startswith(wake) for wake in _WAKE_WORDS):
            return True
        tokens = normalised.split()
        return bool(tokens) and tokens[0] in _COMMAND_VERBS

    def feed_partial(self, text):
        """Returns the command text when early intent fires, else
        None.  Fires at most once per utterance; call reset() when
        the utterance ends.  The final transcript still corrects
        the task if it differs."""
        if self._fired:
            return None
        raw = clean_transcript(text)
        normalised = _normalise_speech(raw)
        stable = normalised == self._last and bool(normalised)
        self._last = normalised
        if is_stop_command(raw):
            self._fired = True
            return raw
        tokens = normalised.split()
        if len(tokens) < self.min_words:
            return None
        if not (stable or raw.endswith((".", "?", "!"))):
            return None
        if not self._addressed(normalised):
            return None
        self._fired = True
        return raw


def spoken_reply_settings(voices=None, voice="", rate=1.0):
    """Validate spoken-reply picker values (voice name from the
    engine's list when known, rate clamped to a sane band)."""
    try:
        rate = float(rate)
    except (TypeError, ValueError):
        raise VoiceError("speech rate must be a number")
    rate = max(0.5, min(2.0, rate))
    voice = str(voice or "")
    if voices is not None and voice and voice not in voices:
        raise VoiceError(f"unknown spoken-reply voice: {voice!r}")
    return {"voice": voice, "rate": rate}
