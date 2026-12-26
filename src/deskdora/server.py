"""DeskDora web service: a local FastAPI app (127.0.0.1 only) that
drives the agent and serves the web UI.

One run at a time.  When a run reaches a destructive step, the agent
thread blocks inside the confirmation policy until the user approves or
denies in the UI (or a timeout denies it) - the mandatory-confirmation
safety layer, wired end to end.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import tempfile
import threading
import time
import uuid

log = logging.getLogger(__name__)

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import (connfail, diagnostics, estimates, filejournal, notify,
               permissions, sounds, validation, voice)
from .templates import TemplateStore, builtin_templates
from .agent import Agent, confirmation_summary, describe_step
from .apikey import ApiKeyStore, presented_key
from .ask import answer_question
from .audit import RunLog, list_runs, read_log
from .autonomy import (DEFAULT_POLICY, AutonomyPolicy, PolicyError,
                      validate_policy)
from .knowledge import KnowledgeStore, WebSearchTool
from .memory import MemoryStore, learn_from_log
from .sandbox import SandboxDesktop, SandboxError
from .backup import (BackupError, build_backup, parse_backup,
                     preview_backup)
from .gguf import (GgufError, check_model_file,
                   model_name_from_filename, validate_model_name)
from .hotkey import parse_combo
from .planners import (FastPlanner, BestOfNPlanner, validate_base_url, PROVIDER_REGISTRY,
                       SUBSCRIPTION_REGISTRY,
                       OllamaPlanner, PlanError,
                       PullAggregator, get_planner,
                       make_provider_planner,
                       validate_custom_provider)
from . import disclosure as disclosure_mod
from .guide import GuideBoard, GuideError
from .overlay import ConfirmationPill, compact_surface
from .risk import score_step
from .proactive import ProposalStore, ProactiveWatcher
from .queue import BusyError, TaskQueue
from .report import render_report
from .routines import (RoutineStore, describe_routine,
                       record_parameterized, render_goal)
from .safety import (AllowList, ConfirmationGate, KillSwitch,
                     PauseGate, is_denied_app, scrub_for_log,
                     scrub_secrets)
from .scheduler import Scheduler
from .tasks import base_known_apps

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
DATA_DIR = os.environ.get(
    "DESKDORA_DATA_DIR", os.path.expanduser("~/.local/share/deskdora"))
RUNS_DIR = os.path.join(DATA_DIR, "runs")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

DEFAULT_CONFIG = {
    "planner": "auto",          # auto | builtin | ollama
    "model": "qwen2.5:1.5b",
    "allow_apps": [],           # empty = allow all
    "sandbox_mode": True,       # informational flag shown in the UI
    "driver": "auto",           # auto | linux-x11 | linux-wayland | ...
    "voice_updates": False,     # spoken progress updates (offline TTS)
    # Per-category autonomy: files/apps/web/messages/money ->
    # confirm | never. There is no free-run level; confirmation
    # is mandatory (enforced by autonomy.validate_policy).
    "autonomy": dict(DEFAULT_POLICY),
    "watch_folders": [],        # folders the proactive watcher scans
    # Companion PIN: only a salted PBKDF2 hash is stored
    # (companion_pin_hash).  companion_pin stays as the legacy
    # plaintext key so old config files migrate on load; it is
    # never written back with a value (save_config hashes it).
    "companion_pin": "",
    "companion_pin_hash": "",
    # Phone companion on the local network (opt-in): when enabled,
    # serve() binds this LAN address instead of loopback only.
    # Empty host means the first private LAN address found.
    "companion_lan_enabled": False,
    "companion_lan_host": "",
    # Companion screen share (v3.2): view-only live screen for
    # paired companions.  OFF by default; the app shows an indicator
    # while anyone is watching.  Never shown inside the app itself.
    "screen_share": False,
    # Edge light (v3.2): click-through neon border while the agent
    # works.  off | single | double | flow.
    "edge_light": "single",
    # Features panel (v3.2): master switches.  Off stops the
    # machinery, not just the UI; each switch's enforcement point
    # is named in REPORT-V3.2.
    "feature_overlay": True,     # floating control window (window.py)
    "feature_companion": True,   # companion page + companion endpoints
    "feature_mcp": True,         # MCP-started runs refused when off
    "feature_api": True,         # API-key authentication refused when off
    "feature_animations": True,  # UI motion (complements reduced-motion)
    "proposals_enabled": True,   # proactive watcher scanning
    # v3.3 features
    "sounds": json.loads(json.dumps(sounds.DEFAULT_SOUNDS)),
    # Global hotkey (v3.7.3): bound by the window process on X11
    # while the app runs; see hotkey.py for the platform truth.
    "hotkey": {"enabled": True, "combo": "Ctrl+Alt+D"},
    "fast_mode": False,        # direct action, one planning pass
    "dry_run_default": False,    # plan approval before runs, by default
    "app_deny_list": [],         # per-app permissions: denied app names
    "feature_app_permissions": True,  # master switch for the deny list
    "self_recovery": True,       # one alternative attempt per failed step
    "feature_ask_screen": True,  # ask-about-my-screen Q&A
    "feature_undo": True,        # undo for file actions
    # v3.4 features
    "feature_notifications": True,  # desktop notifications master
    "notifications": json.loads(json.dumps(
        notify.DEFAULT_NOTIFICATIONS)),  # per-event toggles
    "feature_estimates": True,   # time-estimate display
    # Appearance (v3.5): "light" | "dark".  Default LIGHT (user
    # order, 2026-11-19: light reads better in screen recordings).
    # Existing installs have no theme key, so they pick up this
    # default until the user switches in Settings.
    "theme": "light",
    # First-run setup (v3.6): the setup wizard is required until
    # the user finishes or skips it once; setup_complete is that
    # marker.  user_name is the optional name from wizard step 1 -
    # used for the wizard's finish greeting and editable later in
    # Settings.  Nothing else reads it.
    "setup_complete": False,
    "user_name": "",
    # Knowledge and search: local document index, episodic memory
    # and help retrieval.  Web search stays unconfigured until the
    # user picks a provider; the key is masked like provider keys.
    "feature_knowledge": True,
    "knowledge": {
        "embedding_model_dir": "",
        "web_search": {"provider": "", "endpoint": "",
                       "api_key": ""},
    },
    # Sandbox desktop: nested Xephyr/Xvfb session with its own
    # home folder.  Off means the endpoints refuse; the desktop
    # itself only ever starts from its Settings panel button.
    "feature_sandbox": True,
    "sandbox": {"screen": "1280x800", "vnc": True,
                "vnc_port": 5999},
    # Cost caps for paid planners.  Zero means no cap.  These are
    # the values the planning budget enforces per run and the
    # caps the companion reports.
    "cost_caps": {"per_run_usd": 0, "per_day_usd": 0,
                  "per_run_tokens": 0, "per_run_calls": 0},
    # Gap build: webhooks, skills/plugins/hooks and the OCR
    # vision fallback. Webhook targets and the inbound secret
    # live in webhooks.json in the data directory; with no file
    # (or no secret) both directions stay off. Skills and hooks
    # only act when the user enabled them in the plugins folder.
    "feature_webhooks": True,
    "feature_plugins": True,
    "feature_vision": True,
    # Modes: guide draws and explains, drive acts with pointer
    # and keyboard, background acts in one bound app through its
    # accessibility actions. Confirmation stays mandatory in
    # every mode that acts; there is no off switch here.
    "mode": "drive",
    "bound_app": "",
    # Disclosure consent record (disclosure.py). Only the
    # disclosure endpoints write this; config saves cannot.
    "disclosure_consent": None,
    # Confirmation pill countdown in seconds. Hovering the pill
    # pauses it; running out means no.
    "confirmation_countdown": 60,
    # Pointer movement in pixels before a run pauses as a
    # takeover by the user.
    "takeover_tolerance": 8,
    "streaming": True,       # execute steps as the planner streams
    "instant_commands": True,  # short commands without a model call
    # Voice: transcription provider, language, microphone and
    # spoken-reply voice/rate. Provider keys mask like planner keys.
    "voice": {
        "stt_provider": "local",
        "language": "en",
        "microphone": "",
        "tts_voice": "",
        "tts_rate": 1.0,
        "push_to_talk": "Ctrl+Alt+Space",
        "providers": {},
    },
    # Model catalog filters for the provider model picker.
    "catalog": {"vision": None, "tools": None,
                "tested_only": False, "query": ""},
    # Compact surface: tray or menu bar where the desktop has
    # one, a compact window where it does not.
    "compact_surface": True,
    "reflect_enabled": False,
    "best_of_n": 1,
    "model_prices": {},
}

THEMES = ("light", "dark")


def theme_of(cfg):
    """The configured theme, normalised: anything that is not
    exactly "dark" is "light" (the default), so a missing or
    hand-edited config value can never strand the UI themeless."""
    return "dark" if (cfg or {}).get("theme") == "dark" else "light"


def setup_required(cfg):
    """True when the first-run setup wizard (v3.6) must run: the
    config carries no completed-setup marker.  Every pre-v3.6
    install has no marker, so it sees the wizard exactly once -
    finishing or skipping sets setup_complete and it never
    auto-appears again (Settings can re-open it on demand)."""
    return not (cfg or {}).get("setup_complete")


def planner_display(mode_label):
    """Truthful human name for a planner mode label, e.g.
    'anthropic:claude-sonnet-4-5' -> 'Anthropic · claude-sonnet-4-5',
    'ollama:qwen2.5:1.5b' -> 'Ollama · qwen2.5:1.5b',
    'builtin' -> 'Built-in'."""
    if not mode_label:
        return ""
    if mode_label == "builtin":
        return "Built-in"
    head, sep, model = mode_label.partition(":")
    if head in SUBSCRIPTION_REGISTRY:
        name = SUBSCRIPTION_REGISTRY[head]["label"]
        return f"{name} · {model}" if model else name
    preset = PROVIDER_REGISTRY.get(head)
    if preset:
        name = preset["label"].replace(" (local)", "")
        return f"{name} · {model}" if model else name
    try:
        for custom in load_config().get("custom_providers") or []:
            if custom.get("id") == head:
                name = custom.get("name", head)
                return f"{name} · {model}" if model else name
    except Exception as _exc:
        log.warning('suppressed error in server: %s',_exc)
    return f"{head} · {model}" if sep else mode_label


# ---------------------------------------------------------------------
# Companion PIN storage: salted PBKDF2 hash, never plaintext.
# A PIN is low entropy by design, so the hash is deliberately slow
# and salted; a leaked config file still does not hand over the PIN
# itself.  Verification is constant-time on the derived digest.
_PIN_HASH_ITERATIONS = 600_000


def hash_companion_pin(pin):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", str(pin).encode("utf-8"), salt,
        _PIN_HASH_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        _PIN_HASH_ITERATIONS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"))


def pin_is_set(cfg):
    return bool((cfg or {}).get("companion_pin_hash")
                or (cfg or {}).get("companion_pin"))


def verify_companion_pin(cfg, presented):
    """True when `presented` matches the stored PIN.  Accepts the
    hashed form and, for in-memory legacy configs (tests, a config
    dict that has not been through save_config yet), the old
    plaintext form, compared in constant time either way."""
    if presented is None or presented == "":
        return False
    stored_hash = (cfg or {}).get("companion_pin_hash") or ""
    if isinstance(stored_hash, dict):
        # Earlier dict record form, still accepted on read.
        try:
            salt = bytes.fromhex(stored_hash["salt"])
            iterations = int(stored_hash["iterations"])
            if not 100_000 <= iterations <= 2_000_000:
                return False
            digest = hashlib.pbkdf2_hmac(
                "sha256", str(presented).encode("utf-8"), salt,
                iterations).hex()
            return hmac.compare_digest(
                digest, str(stored_hash.get("sha256") or ""))
        except Exception:
            return False
    if stored_hash:
        try:
            scheme, iterations, salt_b64, digest_b64 = \
                stored_hash.split("$", 3)
            if scheme != "pbkdf2_sha256":
                return False
            salt = base64.b64decode(salt_b64)
            expected = base64.b64decode(digest_b64)
            if not 100_000 <= int(iterations) <= 2_000_000:
                return False
            digest = hashlib.pbkdf2_hmac(
                "sha256", str(presented).encode("utf-8"), salt,
                int(iterations))
        except Exception:
            return False
        return hmac.compare_digest(digest, expected)
    legacy = (cfg or {}).get("companion_pin") or ""
    if not legacy:
        return False
    return hmac.compare_digest(str(presented), str(legacy))


def _scrub_pin_for_storage(cfg):
    """A copy of cfg that is safe to write to disk: any plaintext
    companion PIN becomes its hash and the plaintext is dropped."""
    out = dict(cfg or {})
    plain = out.get("companion_pin") or ""
    if plain:
        out["companion_pin_hash"] = hash_companion_pin(plain)
    out["companion_pin"] = ""
    return out


_config_error = ""
_credential_stores = {}
_migrating = False


def _credential_store():
    directory = os.path.dirname(os.path.abspath(CONFIG_PATH))
    if directory not in _credential_stores:
        from .credentials import CredentialStore
        _credential_stores[directory] = CredentialStore(
            path=os.path.join(directory, "credentials.enc.json"),
            allow_machine_key=True)
    return _credential_stores[directory]


def _secret_slots(cfg):
    slots = []
    providers = cfg.get("providers")
    if isinstance(providers, dict):
        for pid, stored in providers.items():
            if isinstance(stored, dict):
                slots.append((stored, f"provider:{pid}"))
    for custom in cfg.get("custom_providers") or []:
        if isinstance(custom, dict):
            slots.append((custom, "custom:{}".format(
                custom.get("id") or custom.get("name") or "custom")))
    voice_cfg = cfg.get("voice")
    if isinstance(voice_cfg, dict) and isinstance(
            voice_cfg.get("providers"), dict):
        for pid, stored in voice_cfg["providers"].items():
            if isinstance(stored, dict):
                slots.append((stored, f"voice:{pid}"))
    knowledge = cfg.get("knowledge")
    if isinstance(knowledge, dict) and isinstance(
            knowledge.get("web_search"), dict):
        slots.append((knowledge["web_search"], "web_search"))
    return slots


def _extract_secrets(cfg):
    """Return a copy safe to write to config.json. Provider keys go
    to the credential store (OS keyring first, encrypted file
    fallback); the PIN is stored only as a salted hash. A blank PIN
    keeps the current hash; removal needs the explicit remove flag
    handled by the config endpoint."""
    out = copy.deepcopy(cfg or {})
    store = None
    for slot, name in _secret_slots(out):
        key = slot.get("api_key")
        if isinstance(key, str) and key:
            if store is None:
                store = _credential_store()
            store.set(name, key)
            slot["api_key"] = ""
            slot["credential"] = name
            slot["has_key"] = True
            slot["key_last4"] = key[-4:]
        elif "api_key" not in slot and slot.get("credential"):
            if store is None:
                store = _credential_store()
            try:
                store.delete(slot["credential"])
            except Exception as exc:
                log.warning("credential delete failed: %s", exc)
            slot.pop("credential", None)
            slot["has_key"] = False
            slot["key_last4"] = ""
        elif slot.get("credential"):
            slot["has_key"] = True
    pin = out.get("companion_pin") or ""
    if isinstance(pin, str) and pin:
        out["companion_pin_hash"] = hash_companion_pin(pin)
    elif out.pop("companion_pin_remove", None) is True:
        out["companion_pin_hash"] = ""
    out["companion_pin"] = ""
    return out


def _rehydrate_secrets(cfg):
    out = copy.deepcopy(cfg or {})
    for slot, name in _secret_slots(out):
        cred = slot.get("credential") or name
        if slot.get("credential") and not slot.get("api_key"):
            try:
                value = _credential_store().get(cred)
            except Exception as exc:
                log.warning("credential read failed for %s: %s",
                            cred, exc)
                value = None
            slot["api_key"] = value or ""
            slot["has_key"] = bool(value)
            slot["key_last4"] = (value or "")[-4:]
    if out.get("companion_pin_hash"):
        out["companion_pin"] = ""
    return out


def _pin_configured(cfg):
    return pin_is_set(cfg)


def _pin_matches(request, cfg_or_pin):
    presented = request.headers.get("x-companion-pin")
    if presented is None:
        return False
    if isinstance(cfg_or_pin, dict):
        return verify_companion_pin(cfg_or_pin, presented)
    pin = cfg_or_pin or ""
    return bool(pin) and hmac.compare_digest(presented, pin)


_config_cache = {"key": None, "data": None}

def _has_plaintext_secrets(data):
    if not isinstance(data,dict): return False
    if data.get("companion_pin"): return True
    return any(isinstance(slot.get("api_key"),str) and slot.get("api_key") for slot,_ in _secret_slots(data))

def load_config():
    global _config_error,_migrating
    cfg=copy.deepcopy(DEFAULT_CONFIG)
    try:
        st=os.stat(CONFIG_PATH); key=(st.st_mtime_ns,st.st_size,CONFIG_PATH)
        if _config_cache["key"]==key and isinstance(_config_cache["data"],dict):
            cfg.update(copy.deepcopy(_config_cache["data"])); return _rehydrate_secrets(_sanitise_config(cfg))
        with open(CONFIG_PATH) as fh: data=json.load(fh)
        if not isinstance(data,dict): raise ValueError("config is not an object")
        _config_cache["key"]=key; _config_cache["data"]=copy.deepcopy(data)
        cfg.update(copy.deepcopy(data))
        if _has_plaintext_secrets(data) and not _migrating:
            _migrating=True
            try: save_config(cfg); log.warning("migrated plaintext secrets out of config.json")
            except Exception as exc: _config_error=f"secret migration failed: {exc}"; log.warning(_config_error)
            finally: _migrating=False
            cfg=copy.deepcopy(DEFAULT_CONFIG); cfg.update(copy.deepcopy(_config_cache["data"] or {}))
        return _rehydrate_secrets(_sanitise_config(cfg))
    except FileNotFoundError:
        return _sanitise_config(cfg)
    except Exception as exc:
        log.warning("config unreadable, quarantining: %s",exc)
        _config_error=f"config.json was unreadable and was quarantined: {exc}"
        try:
            if os.path.isfile(CONFIG_PATH): os.replace(CONFIG_PATH,CONFIG_PATH+f".corrupt-{int(time.time())}")
        except OSError as q: log.warning("config quarantine failed: %s",q)
        _config_cache["key"]=None; _config_cache["data"]=None
        return _sanitise_config(cfg)


def _sanitise_config(cfg):
    # A stored free-run level from an older build migrates to
    # confirm: confirmation is mandatory, there is no off switch.
    autonomy = cfg.get("autonomy")
    if isinstance(autonomy, dict):
        cfg["autonomy"] = {
            k: ("confirm" if v == "free" else v)
            for k, v in autonomy.items()}
    return cfg

def save_config(cfg):
    """Persist config atomically, with secrets extracted first."""
    stored=_extract_secrets(cfg)
    os.makedirs(DATA_DIR,exist_ok=True)
    config_dir=os.path.dirname(CONFIG_PATH) or "."; os.makedirs(config_dir,exist_ok=True)
    fd,tmp_path=tempfile.mkstemp(dir=config_dir,prefix="config-",suffix=".tmp")
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd,"w") as fh: json.dump(stored,fh,indent=2); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp_path,CONFIG_PATH)
    except BaseException:
        try: os.unlink(tmp_path)
        except OSError: pass
        raise
    _config_cache["key"]=None; _config_cache["data"]=copy.deepcopy(stored)

API_KEYS=ApiKeyStore(os.path.join(DATA_DIR,"api-key.json"))

def public_config(cfg):
    out=copy.deepcopy(cfg or {})
    pin=out.pop("companion_pin","") or ""
    pin_hash=out.pop("companion_pin_hash",None)
    out["has_pin"]=bool(pin or pin_hash)
    if _config_error: out["config_error"]=_config_error
    for slot,_name in _secret_slots(out):
        key=slot.pop("api_key","") or ""; slot.pop("credential",None)
        slot["has_key"]=bool(key or slot.get("has_key")); slot["key_last4"]=key[-4:] if key else slot.get("key_last4","")
    return out

def provider_state(cfg):
    stored=cfg.get("providers") or {}; out={}
    for pid,spec in PROVIDER_REGISTRY.items():
        s=stored.get(pid) or {}; key=s.get("api_key") or ""
        out[pid]={"model":s.get("model") or spec["default_model"],"base_url":s.get("base_url") or spec["base_url"],"has_key":bool(key or s.get("has_key")),"key_last4":key[-4:] if key else s.get("key_last4","")}
    for pid,spec in SUBSCRIPTION_REGISTRY.items():
        s=stored.get(pid) or {}
        out[pid]={"model":s.get("model") or "","base_url":"","binary_path":s.get("binary_path") or "","has_key":False,"key_last4":"","subscription":True,"label":spec["label"],"sign_in_hint":spec["sign_in_hint"]}
    return out

def recipient_for_config(cfg, planner_mode=None):
    """Who planner data goes to for the configured planner, in
    disclosure.py wording. The indicator and the consent gate
    both read this, so they can never disagree."""
    mode = str(planner_mode or cfg.get("planner") or "auto")
    pid, _, tail_model = mode.partition(":")
    stored = (cfg.get("providers") or {}).get(pid) or {}
    label = ""
    base_url = stored.get("base_url") or ""
    model = tail_model or stored.get("model") or ""
    if pid == "ollama":
        model = model or cfg.get("model") or ""
    for custom in cfg.get("custom_providers") or []:
        if custom.get("id") == pid:
            label = custom.get("name") or pid
            base_url = base_url or custom.get("base_url") or ""
            model = model or custom.get("model") or ""
    return disclosure_mod.recipient_for(
        pid, base_url=base_url, label=label, model=model)


def disclosure_gate(cfg, planner_mode=None):
    """Consent verdict for a run. A remote recipient without
    consent blocks; an explicit withdrawal blocks everything
    until the user agrees again. On-device planning with no
    record yet sends nothing, so it is not blocked here; the
    setup wizard still shows the disclosure before finishing."""
    recipient = recipient_for_config(cfg, planner_mode)
    record = cfg.get("disclosure_consent")
    withdrawn = isinstance(record, dict) and \
        record.get("withdrawn") is True
    satisfied = disclosure_mod.consent_satisfied(cfg, recipient)
    allowed = satisfied or (not withdrawn
                            and not recipient["sends_off_device"])
    return {
        "allowed": bool(allowed),
        "withdrawn": withdrawn,
        "recipient": recipient,
        "indicator": disclosure_mod.indicator_state(recipient),
        "disclosure_text": disclosure_mod.disclosure_text(recipient),
        "disclosure_version": disclosure_mod.DISCLOSURE_VERSION,
        "reason": "" if allowed else (
            "Consent was withdrawn. Agree to the disclosure "
            "again before DeskDora runs." if withdrawn else
            "Consent to the disclosure is required before "
            "sending data to this provider."),
    }


class _ManagerRunner:
    """Adapter between TaskQueue and RunManager: the queue speaks in
    plain callables, the manager in HTTP-flavoured methods."""

    def __init__(self, manager):
        self._m = manager

    def busy(self):
        return bool(self._m.state["running"])

    def start(self, goal, planner):
        try:
            self._m.start_run(goal, planner or None, source="queue")
        except HTTPException as exc:
            raise BusyError(str(exc.detail)) from exc

    def join(self):
        # Poll the manager's running flag, not just the worker
        # thread: after a watchdog force-clear (v3.4.1) the worker
        # may still be stuck inside a step as a fenced zombie, and
        # joining it directly would hang the queue forever.  The
        # queue item is marked from the run's recorded result, so
        # a wedged run still lands as "killed" in the queue (and
        # in queue.json) instead of stranding both forever.
        thread = self._m.thread
        while thread is not None and thread.is_alive():
            thread.join(timeout=0.2)
            if not self._m.state.get("running"):
                break
            if self._m.thread is not thread:
                break  # a newer run has taken over the manager
        return self._m.state.get("result")

    def kill_tripped(self):
        return self._m.kill.is_tripped()


def grab_screen_frame(max_width=960):
    """One screen-share frame as (bytes, content_type).

    Captures through the same scrot path the agent uses, then
    downscales and JPEG-encodes with GdkPixbuf (part of the GTK
    stack the app already ships).  Falls back to the raw PNG when
    GdkPixbuf is not importable in the service process."""
    from . import actions
    # Denied windows are never streamed. The foreground title is
    # the signal available here; a denied foreground refuses the
    # frame instead of blanking after capture.
    try:
        title = actions.active_window_title() or ""
    except Exception:
        title = ""
    if title and is_denied_app(title):
        raise RuntimeError(
            "screen sharing is paused while a password manager "
            "or secure prompt is in front")
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        actions.screenshot(path)
        try:
            import gi
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf
            pix = GdkPixbuf.Pixbuf.new_from_file(path)
            if pix.get_width() > max_width:
                scale = max_width / pix.get_width()
                pix = pix.scale_simple(
                    max_width, max(1, int(pix.get_height() * scale)),
                    GdkPixbuf.InterpType.BILINEAR)
            ok, buf = pix.save_to_bufferv("jpeg", ["quality"], ["62"])
            if ok:
                return actions.strip_image_bytes(bytes(buf)), \
                    "image/jpeg"
        except Exception as _exc:
            log.warning('suppressed error in server: %s',_exc)
        with open(path, "rb") as fh:
            return actions.strip_image_bytes(fh.read()), "image/png"
    finally:
        try:
            os.unlink(path)
        except OSError as _exc:
            log.warning('suppressed error in server: %s',_exc)


def _idempotency_ledger():
    from .reflect import IdempotencyLedger
    return IdempotencyLedger(os.path.join(DATA_DIR,"idempotency-ledger.json"))
def _circuit_breaker():
    from .planning import NoProgressBreaker
    return NoProgressBreaker(max_repeats=5,max_failures=5)

def _ledger_for_run(run_dir):
    from .reflect import IdempotencyLedger
    return IdempotencyLedger(
        os.path.join(run_dir, "idempotency.json"))


class RunManager:
    """Owns the (single) active run, the kill switch, and any pending
    confirmation request."""

    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.agent = None
        self.state = {
            "running": False, "goal": "", "planner_mode": "",
            "last_event": None, "run_dir": None, "result": None,
            # Connection-failure pop-up payload (v3.3) + the dry-run
            # plan awaiting approval.  Both ride /api/status, which
            # is how the companion mirrors them.
            "connection_error": None, "pending_plan": None,
            # Planner error-page payload (v3.7): a definitive setup
            # problem found by pre-run validation.  Rides /api/status
            # alongside connection_error; the UI routes on which of
            # the two is set - page for definitive, pop-up for
            # unreachable.
            "planner_error": None,
            # Completion payload (v3.7.2): set ONLY when a run
            # finishes successfully - goal, steps executed and
            # elapsed time as measured here, never guessed by the
            # client.  The Run view's "work done" card and the
            # floating window's DONE state render this; a failed or
            # killed run never sets it and keeps its own end state.
            # Cleared by the next run, by reset, and by the dismiss
            # endpoint.
            "completion": None,
            # Tone dispatch queue (v3.7.2): the server resolves
            # each sound event to its configured tone (sounds
            # module - master switch + per-event selection) and
            # queues it here; the app window plays what it finds
            # via WebAudio.  Playback moved into the window
            # because the old paplay path was silently dead
            # wherever paplay or an audio server was missing -
            # which included every environment the user ran in.
            "tone_events": [],
            "source": "ui",
        }
        self._tone_seq = 0
        self.kill = KillSwitch()
        self.pause_gate = PauseGate()
        # Kill-switch wedge fix (v3.4.1): the kill switch used to
        # be checked only between steps, so a step that never
        # returned wedged the run forever - running stayed True,
        # reset was refused, only a server restart recovered.
        # Now every run gets a generation number and a per-run
        # cancel event; tripping the kill starts a watchdog that
        # force-clears the run after a bounded grace period, and
        # the generation bump fences the stuck worker (its events,
        # its late result and its cleanup are all ignored, and
        # the agent checks the cancel event before every action
        # dispatch, so it can never act again).
        self.kill_grace_seconds = 5.0
        self._run_generation = 0
        self._run_cancel = None       # cancel Event of the active run
        self._kill_tripped_at = None
        self._watchdog_thread = None
        self._watchdog_generation = None
        self.progress = {"step_index": 0, "step_total": 0, "done": 0,
                         "current_action": ""}
        # Companion screen share (v3.2): live viewer count + the
        # frame source (indirected so tests can serve fake frames).
        self.screen_viewers = 0
        self.companion_sessions = {}   # cookie token -> expiry time
        self.frame_provider = grab_screen_frame
        self.queue = TaskQueue(
            _ManagerRunner(self),
            os.path.join(DATA_DIR, "queue.json"))
        # Queue fully drained: sound tone + ONE summary
        # notification for the whole queue (v3.3/v3.4).
        self.queue.on_drained = self._queue_drained
        self.templates = TemplateStore(
            os.path.join(DATA_DIR, "templates.json"))
        self.pending = None          # dict with an Event + verdict
        self._confirmations = {}     # id -> record, queued by id
        self._admission_lock = threading.Lock()
        self._admitted = False       # atomic run admission
        self._plan_claimed = False
        # Guide drawings live on the manager so the board survives
        # between runs and the UI overlay renders the same spec
        # the agent draws on.
        self.guide_board = GuideBoard()
        self.tasks = []              # task list from note/task steps
        # Dry-run plan approval (v3.3): the pending plan + decision.
        self._plan_event = threading.Event()
        self._plan_decision = None   # {"approved": bool, "skip": set}
        self.routines = RoutineStore()
        self.memory = MemoryStore(os.path.join(DATA_DIR, "memory.json"))
        self.scheduler = Scheduler(
            self.routines, self._run_routine,
            os.path.join(DATA_DIR, "scheduler-events.jsonl"))
        from .planning import SteerQueue as _SteerQueue
        self.steer_queue=_SteerQueue()
        self.proposals=ProposalStore(
            os.path.join(DATA_DIR, "proposals.json"))
        self.watcher = ProactiveWatcher(
            self.proposals, self._run_goal,
            policy=AutonomyPolicy(load_config()["autonomy"]))

    def _queue_drained(self):
        cfg = load_config()
        self.emit_tone("queue_finished", cfg)
        snap = self.queue.snapshot()
        finished = [it for it in snap["items"]
                    if it["status"] in ("success", "failed", "blocked",
                                        "killed", "interrupted")]
        if finished:
            ok = sum(1 for it in finished
                     if it["status"] == "success")
            notify.notify(
                "queue_finished", cfg,
                body=f"{len(finished)} tasks finished "
                     f"({ok} succeeded)")

    def _run_goal(self, goal):
        """Proactive/scheduler entry point: the normal run path."""
        try:
            self.start_run(goal, "builtin")
            return True, "run started"
        except HTTPException as exc:
            return False, str(exc.detail)

    # -- scheduler entry point: same path as pressing RUN NOW ---------
    def _run_routine(self, routine):
        try:
            self.routines.mark_run(routine["name"])
            self.start_run(render_goal(routine),
                           routine.get("planner_mode") or None,
                           routine_name=routine["name"])
            return True, "run started"
        except HTTPException as exc:
            return False, str(exc.detail)

    # -- tone dispatch (v3.7.2): resolve an event to its configured
    # tone and queue it for the window to play.  The sounds module
    # owns the gating (master switch, per-event selection); a
    # silent event queues nothing at all.  The queue is capped and
    # rides /api/status in the state payload.
    def emit_tone(self, event, cfg=None):
        tone = sounds.resolve_tone(
            cfg if cfg is not None else load_config(), event)
        if tone is None:
            return False
        with self.lock:
            self._tone_seq += 1
            entry = {"seq": self._tone_seq, "event": event,
                     "tone": tone, "at": time.time()}
            self.state["tone_events"] = (
                self.state["tone_events"] + [entry])[-8:]
        return True

    # -- webhooks + hooks: observe run events, never veto them --
    def _deliver_event(self, event, payload):
        """Synchronous delivery: outbound webhooks and plugin
        hooks for one run event. Failures are swallowed here on
        purpose; a dead receiver or a broken hook must never
        break the run it observed."""
        cfg = load_config()
        if cfg.get("feature_webhooks", True):
            try:
                from .webhooks import OutboundWebhooks
                OutboundWebhooks.from_file(
                    os.path.join(DATA_DIR, "webhooks.json")).deliver(
                        event, payload)
            except Exception as exc: log.warning("webhook delivery failed: %s",exc)
        if cfg.get("feature_plugins", True):
            try:
                from .plugins import PluginRegistry
                PluginRegistry(
                    os.path.join(DATA_DIR, "plugins")).run_hooks(
                        event, payload)
            except Exception as exc: log.warning("plugin hook delivery failed: %s",exc)
    _delivery_slots=threading.BoundedSemaphore(4)
    def _fire_event(self,event,payload):
        if not self._delivery_slots.acquire(blocking=False):
            log.warning("event delivery queue full; dropping %s",event); return
        def _run():
            try: self._deliver_event(event,payload)
            finally: self._delivery_slots.release()
        threading.Thread(target=_run,daemon=True,name=f"deskdora-{event}").start()

    # -- confirmation policy: blocks the agent thread until the UI answers
    def ui_policy(self, step, description=""):
        cid = uuid.uuid4().hex
        event = threading.Event()
        cfg = load_config()
        countdown = cfg.get("confirmation_countdown", 60)
        try:
            countdown = max(3, min(120, float(countdown)))
        except (TypeError, ValueError):
            countdown = 60
        risk = score_step(step).to_dict()
        summary = confirmation_summary(step)
        pill = ConfirmationPill(
            summary, detail=description or "",
            countdown_seconds=countdown)
        step_hash = hashlib.sha256(json.dumps(
            step, sort_keys=True, default=str).encode()).hexdigest()
        record = {"id": cid, "step": step, "description": description,
                  "summary": summary,
                  "created_at": time.time(), "event": event,
                  "approved": None, "pill": pill, "risk": risk,
                  "countdown_seconds": countdown,
                  "step_hash": step_hash,
                  "generation": self._run_generation,
                  "expires_at": time.time() + countdown + 30,
                  "hover_total": 0.0, "hover_since": None,
                  "claimed": False}
        with self.lock:
            self._confirmations[cid] = record
            if self.pending is None:
                self.pending = record
        # Webhook and notification carry category only: no typed
        # text, no summary, no goal.
        self._fire_event("confirmation_needed", {
            "action": str(step.get("action") or ""),
            "risk_level": risk.get("level", ""),
            "chars": len(str(step.get("text") or ""))})
        self.emit_tone("confirmation_waiting", load_config())
        notify.notify("confirmation_waiting", load_config(),
                      body="DeskDora needs a confirmation to "
                           "continue.")
        if load_config().get("voice_updates"):
            voice.speak("DeskDora needs your confirmation to continue.")
        # Absolute deadline: hover can pause the pill, never past
        # countdown plus a capped hover allowance. Timeout is no.
        deadline = time.time() + countdown + 30
        while not event.wait(timeout=0.25):
            render = pill.tick()
            if render["state"] == "denied" or \
                    time.time() > deadline:
                with self.lock:
                    if not record["claimed"]:
                        record["claimed"] = True
                        record["approved"] = False
                        record["decided_by"] = "timeout"
                break
            if self.kill.is_tripped():
                with self.lock:
                    if not record["claimed"]:
                        record["claimed"] = True
                        record["approved"] = False
                break
        with self.lock:
            self._confirmations.pop(cid, None)
            if self.pending is record:
                self.pending = next(
                    iter(self._confirmations.values()), None)
        return bool(record["approved"])

    def answer_confirmation(self, cid, approved, step_hash=None,
                            credential=None):
        # Approval authority: an API key that can start runs
        # cannot approve them. The desktop surface and the paired
        # phone companion are the human approvers.
        if credential == "api_key" and approved:
            raise HTTPException(
                403, "an API key cannot approve confirmations; "
                     "approve on the desktop or phone companion")
        with self.lock:
            record = self._confirmations.get(cid)
            if record is None and self.pending and \
                    self.pending["id"] == cid:
                record = self.pending
            if record is None:
                raise HTTPException(
                    404, "no such pending confirmation")
            if record["claimed"]:
                raise HTTPException(
                    409, "confirmation already decided")
            if step_hash is not None and \
                    step_hash != record["step_hash"]:
                raise HTTPException(
                    409, "confirmation does not match the step "
                         "that was shown")
            if time.time() > record["expires_at"]:
                record["claimed"] = True
                record["approved"] = False
                record["event"].set()
                raise HTTPException(
                    409, "confirmation expired; timeout is no")
            # First answer wins, claimed atomically.
            record["claimed"] = True
            pill = record.get("pill")
            if pill is not None:
                render = pill.approve() if approved else pill.deny()
                if render["state"] == "denied" and approved:
                    approved = False
            record["approved"] = bool(approved)
            record["event"].set()
            return {"ok": True, "approved": bool(approved)}

    def confirmation_hover(self, cid, hovering):
        with self.lock:
            record = self._confirmations.get(cid) or (
                self.pending if self.pending and
                self.pending["id"] == cid else None)
            if record is None:
                raise HTTPException(
                    404, "no such pending confirmation")
            # Cap total hover pause at 30 seconds.
            now = time.time()
            if hovering and record["hover_since"] is None:
                if record["hover_total"] >= 30:
                    return {"ok": True, "hover_capped": True}
                record["hover_since"] = now
            elif not hovering and record["hover_since"] is not None:
                record["hover_total"] += now - record["hover_since"]
                record["hover_since"] = None
            pill = record.get("pill")
        if pill is None:
            return {"ok": True}
        if hovering and record["hover_total"] >= 30:
            return {"ok": True, "hover_capped": True}
        render = pill.hover_start() if hovering else pill.hover_end()
        return {"ok": True, "pill": render}

    def start_run(self, goal, planner_mode=None, routine_name=None,
                  source="ui", dry_run=None,
                  allow_vision_fallback=False, run_mode=None,
                  bound_app=None):
        # Atomic admission: check-and-set under one lock, before
        # any validation or preflight. A second concurrent start
        # gets 409 and never reaches kill reset or a worker.
        with self._admission_lock:
            if self._admitted or self.state["running"]:
                raise HTTPException(
                    409, "a run is already in progress")
            if self.kill.is_tripped():
                raise HTTPException(
                    409, "the kill switch is tripped; resume it "
                         "explicitly before starting a run")
            self._admitted = True
        try:
            result = self._start_run_inner(
                goal, planner_mode=planner_mode,
                routine_name=routine_name, source=source,
                dry_run=dry_run,
                allow_vision_fallback=allow_vision_fallback,
                run_mode=run_mode, bound_app=bound_app)
        except BaseException:
            with self.lock:
                running = self.state["running"]
            if not running:
                with self._admission_lock:
                    self._admitted = False
            raise
        # Early-return payloads (disclosure/planner/connection)
        # never started a worker: release admission.
        with self.lock:
            running = self.state["running"]
        if not running:
            with self._admission_lock:
                self._admitted = False
        return result

    def _start_run_inner(self, goal, planner_mode=None,
                         routine_name=None, source="ui",
                         dry_run=None, allow_vision_fallback=False,
                         run_mode=None, bound_app=None):
        cfg = load_config()
        mode = planner_mode or cfg["planner"]
        run_mode = str(run_mode or cfg.get("mode") or "drive").lower()
        if run_mode not in ("guide", "drive", "background"):
            raise HTTPException(
                400, "mode must be guide, drive or background")
        bound_app = bound_app if bound_app is not None else \
            (cfg.get("bound_app") or None)
        if run_mode == "background" and not str(
                bound_app or "").strip():
            raise HTTPException(
                400, "background mode acts in one chosen app; "
                     "pick the app first")
        gate = disclosure_gate(cfg, mode)
        if not gate["allowed"]:
            # An unknown provider is a definitive local setup
            # problem, decided without any network contact, so it
            # keeps its error page instead of the disclosure gate.
            pid = str(mode or "").partition(":")[0]
            known = pid in ("", "auto", "builtin") or \
                pid in PROVIDER_REGISTRY or \
                pid in SUBSCRIPTION_REGISTRY or any(
                    c.get("id") == pid
                    for c in cfg.get("custom_providers") or [])
            if not known:
                problem = validation.validate_planner(mode, cfg)
                if problem is not None:
                    with self.lock:
                        self.state.update({
                            "goal": goal, "source": source,
                            "connection_error": None,
                            "planner_error": {**problem,
                                              "goal": goal,
                                              "planner": mode}})
                    return {"ok": False, "planner_error": problem}
            with self.lock:
                self.state.update({
                    "goal": goal, "source": source,
                    "disclosure_error": gate})
            return {"ok": False, "disclosure_error": gate}
        with self.lock:
            if self.state["running"]:
                raise HTTPException(409, "a run is already in progress")
        # Permission gate: without OS accessibility/input access
        # the agent cannot read or drive the desktop. Block with
        # the exact settings steps unless the user explicitly
        # chose the vision fallback for this run. The choice is
        # per run, never remembered, and confirmations still
        # apply either way.
        perm = permission_state()
        if not perm["ok"] and not allow_vision_fallback:
            raise HTTPException(403, {
                "error": "permission_required",
                "headline": perm["headline"],
                "missing": perm["missing"],
                "steps": perm["steps"],
                "platform": perm["platform"]})
        # Planner validation (v3.7), BEFORE pre-flight: a
        # definitive setup problem - unknown provider or model,
        # model not installed, API key missing or rejected - is a
        # full error page, not a pop-up, and the run never starts.
        # Validation never changes the configured planner (no
        # silent fallback, ever).  What it cannot decide -
        # unreachable - returns None here and falls through to
        # the pop-up path below, unchanged.
        problem = validation.validate_planner(mode, cfg)
        if problem is not None:
            with self.lock:
                self.state.update({
                    "goal": goal, "source": source,
                    "connection_error": None,
                    "planner_error": {**problem, "goal": goal,
                                      "planner": mode}})
            return {"ok": False, "planner_error": problem}
        # Connection pre-flight (v3.3): an Ollama/cloud planner that
        # can't be reached fails HERE, in seconds, with a plain-
        # language payload for the pop-up - never as a cryptic log
        # line mid-task, and never via a silent planner switch.
        failure = connfail.preflight(mode, cfg)
        if failure is not None:
            with self.lock:
                self.state.update({
                    "goal": goal, "source": source,
                    "planner_error": None,
                    "connection_error": {**failure, "goal": goal,
                                         "planner": mode}})
            notify.notify("connection_failed", cfg,
                          body=failure["headline"])
            return {"ok": False, "connection_error": failure}
        with self.lock:
            self.state.update({"running": True, "goal": goal,
                               "result": None, "source": source,
                               "connection_error": None,
                               "planner_error": None,
                               "disclosure_error": None,
                               "mode": run_mode,
                               "bound_app": bound_app or "",
                               "completion": None,
                               "pending_plan": None})
            self.progress = {"step_index": 0, "step_total": 0,
                             "done": 0, "current_action": "Planning",
                             "started_at": time.time()}
            self._run_generation += 1
            generation = self._run_generation
            cancel_event = threading.Event()
            self._run_cancel = cancel_event
            self._kill_tripped_at = None
        # Kill is never reset by starting. Admission already
        # refused while tripped; explicit resume clears it.
        self.pause_gate.clear()
        # Sound tones: dispatched to the window's tone queue,
        # never blocking (see emit_tone).
        if source == "ui":
            self.emit_tone("command_sent", cfg)
        elif source == "companion":
            self.emit_tone("command_received", cfg)
        if dry_run is None:
            dry_run = bool(cfg.get("dry_run_default"))

        def _on_event(kind, **fields):
            if generation != self._run_generation:
                return  # fenced zombie from a force-cleared run
            with self.lock:
                self.state["last_event"] = {
                    "ts": time.time(), "kind": kind,
                    **scrub_for_log(fields)}
                if kind == "plan":
                    steps = fields.get("steps") or []
                    # The trailing "done" marker is not a step the
                    # user watches execute - the app instrument
                    # excludes it, and so does this counter.
                    total = len(steps) - (
                        1 if steps and steps[-1].get("action") == "done"
                        else 0)
                    self.progress.update(
                        {"step_total": total,
                         "done": 0, "step_index": 0,
                         "current_action": "Plan ready"})
                elif kind == "step_start":
                    step = fields.get("step") or {}
                    self.progress["step_index"] = fields.get("index", 0)
                    self.progress["current_action"] = (
                        str(step.get("action", "")) + " " +
                        str(step.get("target") or step.get("key")
                            or "")).strip()
                elif kind == "step_result":
                    self.progress["done"] = max(
                        self.progress["done"],
                        int(fields.get("index", 0)) + 1)
                elif kind == "run_paused":
                    self.progress["current_action"] = "Paused"

        def _work():
            # EVERYTHING runs inside try/finally (v3.4.1): planner
            # init, RunLog creation and driver construction used to
            # sit outside any cleanup, so a setup failure (e.g. a
            # RunLog PermissionError from a failing audit disk)
            # killed this thread and stranded running=True forever.
            # The finally below owns the state - and only for THIS
            # run's generation: a force-cleared zombie finishing
            # late must not clear a newer run's state.
            result = {"status": "failed",
                      "reason": "run did not complete"}
            log = None
            try:
                planner, mode_label = get_planner(
                    mode, model=cfg["model"], known_apps=base_known_apps(),
                    memory=self.memory, providers=cfg.get("providers"),
                    customs=cfg.get("custom_providers"))
                try:
                    _bon=int(cfg.get("best_of_n") or 1)
                except (TypeError,ValueError): _bon=1
                if _bon>1:
                    planner=BestOfNPlanner(planner,n=min(_bon,5)); mode_label=f"best{_bon}:"+mode_label
                fast=bool(cfg.get("fast_mode"))
                if fast:
                    planner = FastPlanner(
                        planner, known_apps=base_known_apps(),
                        memory=self.memory)
                    mode_label = "fast:" + mode_label
                gate = ConfirmationGate(self.ui_policy)
                log = RunLog(RUNS_DIR, goal, mode_label, source=source)
                from .drivers import get_driver
                driver = get_driver(
                    None if cfg.get("driver", "auto") == "auto"
                    else cfg["driver"])
                try:
                    policy = AutonomyPolicy(cfg.get("autonomy"))
                except PolicyError:
                    # A hand-edited config must fail safe, never open.
                    policy = AutonomyPolicy()
                denied = (cfg.get("app_deny_list") or None) \
                    if cfg.get("feature_app_permissions", True) else None
                mcp_manager = None
                try:
                    from .mcp_client import McpClientManager
                    candidate = McpClientManager(config_path=os.path.join(
                        DATA_DIR, "mcp-servers.json"))
                    if any(s.enabled for s in candidate.servers):
                        mcp_manager = candidate
                except Exception as exc:
                    _on_event("mcp_config_error", error=str(exc))
                plugin_registry = None
                if cfg.get("feature_plugins", True):
                    from .plugins import PluginRegistry
                    plugin_registry = PluginRegistry(
                        os.path.join(DATA_DIR, "plugins"))
                agent = Agent(
                    planner, mode_label, gate, self.kill,
                    AllowList(cfg["allow_apps"]), log,
                    on_event=_on_event, driver=driver,
                    autonomy=policy, pause_gate=self.pause_gate,
                    denied_apps=denied,
                    recovery_enabled=bool(
                        cfg.get("self_recovery", True)) and not fast,
                    reflect_enabled=bool(cfg.get('reflect_enabled',False)),
                    budget=_build_budget(cfg),
                    idempotency_ledger=_idempotency_ledger(),
                    circuit_breaker=_circuit_breaker(),
                    steer_queue=self.steer_queue,
                    cancel_event=cancel_event,
                    mcp_manager=mcp_manager,
                    plugin_registry=plugin_registry,
                    vision_enabled=bool(
                        cfg.get("feature_vision", True)),
                    mode=run_mode, bound_app=bound_app,
                    guide_board=self.guide_board,
                    takeover_tolerance=int(
                        cfg.get("takeover_tolerance", 8) or 8),
                    streaming=bool(cfg.get("streaming", True)),
                    instant=bool(cfg.get("instant_commands", True)),
                    tasks_store=self._task_step,
                    dry_run=bool(dry_run))
                with self.lock:
                    if generation == self._run_generation:
                        self.agent = agent
                        self.state["planner_mode"] = mode_label
                        self.state["run_dir"] = log.dir
                try:
                    if dry_run:
                        result = self._dry_run(agent, goal, log)
                    else:
                        result = agent.run(goal)
                except Exception as exc:  # agent.run logs; be safe
                    result = {"status": "failed", "reason": str(exc)}
                # A planning/connection failure surfaces as the
                # pop-up payload too (mid-run failures land here
                # after the engine's one bounded replan retry).
                # The whole side-effect block (pop-up, tones,
                # notifications, memory learning, voice) runs only
                # while this run is still the current generation:
                # a force-cleared zombie finishing late stays
                # silent and changes nothing.
                if mcp_manager is not None:
                    try:
                        mcp_manager.close_all()
                    except Exception as _exc:
                        log.warning('suppressed error in server: %s',_exc)
                if generation == self._run_generation:
                    self._fire_event("run_finished", {
                        "source": source,
                        "status": result.get("status", ""),
                        "steps_executed": result.get(
                            "steps_executed", 0)})
                    if result.get("status") == "failed" and \
                            connfail.planner_kind(mode, cfg) != "builtin":
                        payload = connfail.classify(
                            result.get("reason", ""), mode, cfg)
                        if payload["cause"] != "unknown":
                            with self.lock:
                                self.state["connection_error"] = {
                                    **payload, "goal": goal,
                                    "planner": mode}
                            notify.notify("connection_failed", cfg,
                                          body=payload["headline"])
                    if result.get("status") == "success":
                        self.emit_tone("run_completed", cfg)
                    elif result.get("status") == "failed":
                        self.emit_tone("run_failed", cfg)
                    if result.get("status") == "success":
                        notify.notify(
                            "run_completed", cfg,
                            body="The run finished.")
                    elif result.get("status") == "failed":
                        notify.notify(
                            "run_failed", cfg,
                            body="The run did not finish. Open "
                                 "DeskDora for the reason.")
                    # Resident memory learns from finished runs
                    # (success only, inside learn_from_log) and
                    # habits count routine runs.
                    try:
                        learn_from_log(self.memory, log.dir,
                                       result.get("status", ""))
                        if routine_name:
                            self.memory.note_routine(routine_name)
                            self.memory.save()
                    except Exception as _exc:
                        log.warning('suppressed error in server: %s',_exc)
                    if cfg.get("voice_updates"):
                        summary = result.get("answer") \
                            or result.get("reason") or ""
                        voice.speak(
                            f"Run finished: {result.get('status', '')}. "
                            f"{summary}"[:200])
            except Exception as exc:
                # Run SETUP failed (planner init, RunLog creation,
                # audit write, driver construction): the run never
                # started, but running=True was already published -
                # the finally below is what keeps that from
                # stranding the manager in "a run is in progress"
                # forever (the RunLog PermissionError wedge).
                result = {"status": "failed",
                          "reason": f"run setup failed: "
                                    f"{type(exc).__name__}: {exc}"}
            finally:
                with self.lock:
                    if generation == self._run_generation:
                        self.state["running"] = False
                        safe_result = dict(result)
                        if isinstance(safe_result.get("answers"),
                                      dict):
                            safe_result["answers"] = {
                                k: scrub_secrets(str(v))[:4000]
                                for k, v in
                                safe_result["answers"].items()}
                        self.state["result"] = safe_result
                        if result.get("status") == "success":
                            # The completion moment (v3.7.2): a
                            # successful finish is its own state,
                            # with the numbers as measured here -
                            # the UIs render this payload instead of
                            # reconstructing an ending from client-
                            # side step tracking.  Failed and killed
                            # runs never reach this branch.
                            started = self.progress.get("started_at")
                            finished_at = time.time()
                            self.state["completion"] = {
                                "goal": goal,
                                "steps": int(result.get(
                                    "steps_executed",
                                    self.progress.get("done", 0))
                                    or 0),
                                "elapsed_seconds": (
                                    round(finished_at - started, 1)
                                    if started else None),
                                "finished_at": finished_at,
                                "answer": result.get("answer") or "",
                            }
                        if self._run_cancel is cancel_event:
                            self._run_cancel = None
                        with self._admission_lock:
                            self._admitted = False

        self.thread = threading.Thread(target=_work, daemon=True)
        self.thread.start()
        self.emit_tone("run_started", load_config())
        self._fire_event("run_started", {
            "source": source, "planner": mode})
        return {"ok": True, "goal": goal}

    def _task_step(self, action, text, step):
        with self.lock:
            if action == "task_add":
                self.tasks.append({"title": text, "status": "open",
                                   "at": time.time()})
            elif action in ("task_activate", "task_done"):
                status = "active" if action == "task_activate" \
                    else "done"
                for task in self.tasks:
                    if task["title"] == text:
                        task["status"] = status
                        break
                else:
                    self.tasks.append({"title": text,
                                       "status": status,
                                       "at": time.time()})
            elif action == "note":
                self.tasks.append({"title": text, "status": "note",
                                   "at": time.time()})
            self.tasks = self.tasks[-100:]

    def _dry_run(self, agent, goal, log):
        """Dry-run plan approval (v3.3): build the plan, park it in
        state for the UI, and wait for the user's decision.  The
        ENGINE executes with the user's skip set - unticked steps
        are never performed, and the audit log records them as
        skipped by the user."""
        try:
            plan = agent.build_plan(goal)
        except PlanError as exc:
            log.finish("failed", reason=f"planning failed: {exc}",
                       steps_executed=0)
            return {"status": "failed",
                    "reason": f"planning failed: {exc}",
                    "steps_executed": 0}
        self._plan_decision = None
        self._plan_claimed = False
        self._plan_event.clear()
        plan_id = uuid.uuid4().hex
        plan_hash = hashlib.sha256(json.dumps(
            plan, sort_keys=True, default=str).encode()).hexdigest()
        self._plan_id = plan_id
        self._plan_hash = plan_hash
        with self.lock:
            self.state["pending_plan"] = {
                "goal": goal, "planner": agent.planner_mode,
                "steps": [describe_step(s) for s in plan],
                "count": len(plan), "plan_id": plan_id,
                "plan_hash": plan_hash}
        deadline = time.time() + 600  # fail closed, like confirmations
        while not self._plan_event.wait(timeout=0.25):
            if self.kill.is_tripped() or time.time() > deadline:
                break
        decision = self._plan_decision or {"approved": False,
                                           "skip": set()}
        with self.lock:
            self.state["pending_plan"] = None
        if self.kill.is_tripped() or not decision["approved"]:
            log.finish("killed", reason="plan not approved",
                       steps_executed=0)
            return {"status": "killed",
                    "reason": "plan not approved by user",
                    "steps_executed": 0}
        return agent.execute_plan(goal, plan,
                                  skip=decision["skip"])

    def approve_plan(self, approved, skip=(), plan_id=None,
                     plan_hash=None, credential=None):
        if credential == "api_key" and approved:
            raise HTTPException(
                403, "an API key cannot approve a plan; approve "
                     "on the desktop or phone companion")
        with self.lock:
            pending = self.state.get("pending_plan")
            if not pending:
                raise HTTPException(
                    404, "no plan is waiting for approval")
            if self._plan_claimed:
                raise HTTPException(409, "plan already decided")
            if plan_id is not None and \
                    plan_id != pending.get("plan_id"):
                raise HTTPException(
                    409, "plan approval does not match the plan "
                         "that was shown")
            if plan_hash is not None and \
                    plan_hash != pending.get("plan_hash"):
                raise HTTPException(
                    409, "plan approval does not match the plan "
                         "that was shown")
            self._plan_claimed = True
            self._plan_decision = {
                "approved": bool(approved),
                "skip": {int(i) for i in skip}}
        self._plan_event.set()
        return {"ok": True}

    def _release_held_input(self):
        agent = self.agent
        if agent is not None:
            try:
                agent._release_held()
            except Exception:
                pass
            for attr in ("browser_session", "mcp_manager"):
                session = getattr(agent, attr, None)
                if session is not None:
                    for method in ("close", "close_all"):
                        fn = getattr(session, method, None)
                        if callable(fn):
                            try:
                                fn()
                            except Exception:
                                pass
                            break
        else:
            try:
                from .drivers import get_driver
                get_driver().release_all()
            except Exception:
                pass

    def trip_kill(self):
        self.kill.trip()
        # Release held input immediately, before anything else.
        self._release_held_input()
        self._fire_event("kill_tripped", {
            "running": bool(self.state.get("running"))})
        # The kill switch also fences the queue: nothing new starts
        # until the user explicitly resumes it.
        self.queue.halt()
        with self.lock:
            self._kill_tripped_at = time.time()
            running = self.state["running"]
            generation = self._run_generation
        if running:
            # A healthy worker notices the kill between steps and
            # finishes on its own; the watchdog exists for the one
            # that cannot - a step that never returns (v3.4.1).
            self._start_watchdog(generation)
        return {"ok": True, "tripped": True}

    # -- kill watchdog (v3.4.1) --------------------------------------
    def _start_watchdog(self, generation):
        """One watchdog per run generation.  It force-clears the
        run if the worker is still going kill_grace_seconds after
        the kill was tripped."""
        with self.lock:
            current = self._watchdog_thread
            if current is not None and current.is_alive() \
                    and self._watchdog_generation == generation:
                return
            thread = threading.Thread(
                target=self._watchdog_loop, args=(generation,),
                daemon=True, name="deskdora-kill-watchdog")
            self._watchdog_thread = thread
            self._watchdog_generation = generation
        thread.start()

    def _watchdog_loop(self, generation):
        deadline = time.time() + self.kill_grace_seconds
        while time.time() < deadline:
            with self.lock:
                if not self.state["running"] \
                        or self._run_generation != generation \
                        or not self.kill.is_tripped():
                    return  # finished in time, superseded, or reset
            time.sleep(0.05)
        self._force_clear(
            generation,
            "stopped, but the current step did not "
            f"return within {self.kill_grace_seconds:g}s - the "
            "run was force-cleared by the kill watchdog")

    def _force_clear(self, generation, reason):
        """End a wedged run without its worker's cooperation.

        The state is cleared HERE, not by the worker: running
        becomes False, the result is recorded as killed, and the
        generation bump fences the stuck worker - its per-run
        cancel event is set permanently (the agent checks it
        before every action dispatch, so when the hung call
        eventually returns, the worker unwinds without acting),
        its events and late cleanup are ignored, and any pending
        confirmation or plan approval is denied so a worker
        blocked there wakes up and exits too.  Returns True when
        this call actually cleared the run."""
        with self.lock:
            if not self.state["running"] \
                    or self._run_generation != generation:
                return False
            cancel = self._run_cancel
            agent = self.agent
            result = {"status": "killed", "reason": reason,
                      "answers": {},
                      "steps_executed": self.progress.get("done", 0),
                      "force_cleared": True}
            self.state["running"] = False
            self.state["result"] = result
            self.progress["current_action"] = \
                "Stopped, step did not return"
            self._run_generation += 1
            self._run_cancel = None
            pending = self.pending
            self.pending = None
        if cancel is not None:
            cancel.set()
        self._release_held_input()
        with self._admission_lock:
            self._admitted = False
        if pending is not None:
            pending["claimed"] = True
            pending["approved"] = False
            pending["event"].set()
        # Wake a dry-run plan wait so that worker can unwind too.
        self._plan_decision = {"approved": False, "skip": set()}
        self._plan_event.set()
        if agent is not None:
            try:
                agent.log.event("force_cleared", reason=reason)
            except Exception:
                pass  # the audit line is a bonus, never a blocker
        return True

    # -- companion / overlay controls (v3.2) --------------------------
    def pause_all(self):
        """Freeze: the active run pauses at its next step boundary
        and the queue holds its remaining items."""
        self.pause_gate.request()
        self.queue.pause()
        return {"ok": True, "paused": True}

    def resume_all(self):
        """Resume a frozen run and/or the queue.  After a kill this
        continues the QUEUE with its next item - a killed run is
        never resumed mid-action; it restarts cleanly or not at all."""
        self.pause_gate.clear()
        # Explicit resume is the only path that clears a tripped
        # kill switch. Starting a run never does.
        self.kill.reset()
        self.queue.resume()
        return {"ok": True, "paused": False,
                "kill_tripped": self.kill.is_tripped()}

    def reset_state(self):
        """Clear a finished/stopped run back to idle.

        A live, unkilled run still refuses (409) - reset is not a
        second stop button.  But a KILLED run can never refuse
        permanently (v3.4.1): if the worker has not finished, reset
        gives it the rest of the kill grace period to die on its
        own, then force-clears it and proceeds."""
        with self.lock:
            running = self.state["running"]
            tripped = self.kill.is_tripped()
            generation = self._run_generation
        if running and not tripped:
            raise HTTPException(409, "a run is in progress")
        if running and tripped:
            deadline = time.time() + self.kill_grace_seconds
            while time.time() < deadline:
                with self.lock:
                    if not self.state["running"]:
                        break
                time.sleep(0.05)
            with self.lock:
                wedged = self.state["running"] \
                    and self._run_generation == generation
            if wedged:
                self._force_clear(
                    generation,
                    "stopped; the run was cleared "
                    "on reset after the grace period")
            with self.lock:
                if self.state["running"]:
                    # A newer run took over while we waited - its
                    # state is not ours to clear.
                    raise HTTPException(409, "a run is in progress")
        with self.lock:
            if self.state["running"]:
                raise HTTPException(409, "a run is in progress")
            self.state.update({"goal": "", "planner_mode": "",
                               "run_dir": None, "result": None,
                               "last_event": None, "source": "ui",
                               "connection_error": None,
                               "planner_error": None,
                               "completion": None})
            self.progress = {"step_index": 0, "step_total": 0,
                             "done": 0, "current_action": ""}
        self.pause_gate.clear()
        self.kill.reset()
        return {"ok": True}

    def dismiss_completion(self):
        """Dismiss the completion state (v3.7.2): the user has seen
        the "work done" moment and moved on.  Only the completion
        marker clears - the run's result stays for History and the
        state pill until reset or the next run, exactly as before.
        A live run refuses: there is nothing to dismiss yet."""
        with self.lock:
            if self.state["running"]:
                raise HTTPException(409, "a run is in progress")
            self.state["completion"] = None
        return {"ok": True}

    def progress_payload(self):
        """Live work-completed view for companion + overlay."""
        q = self.queue.snapshot()
        total = self.progress["step_total"]
        done = self.progress["done"]
        result = self.state["result"]
        if total:
            percent = int(round(100 * done / total))
        elif result and result.get("status") == "success":
            percent = 100
        else:
            percent = 0
        active = [it for it in q["items"]
                  if it["status"] in ("running", "queued")]
        qpos = None
        if q["running_id"]:
            ids = [it["id"] for it in active]
            if q["running_id"] in ids:
                qpos = ids.index(q["running_id"]) + 1
        eta = None
        started = self.progress.get("started_at")
        if self.state["running"] and started and \
                load_config().get("feature_estimates", True):
            eta = estimates.eta_seconds(time.time() - started,
                                        done, total)
        return {
            "goal": self.state["goal"],
            "planner_mode": self.state["planner_mode"],
            "planner_display": planner_display(
                self.state["planner_mode"]),
            "source": self.state.get("source", "ui"),
            "running": self.state["running"],
            "paused": bool(self.pause_gate.paused
                           and self.state["running"]),
            "step_index": self.progress["step_index"],
            "step_total": total,
            "steps_done": done,
            "percent": percent,
            "eta_seconds": eta,
            "current_action": self.progress["current_action"],
            "queue_position": qpos,
            "queue_total": len(active),
            "queue_paused": q["paused"],
            "queue_halted": q["halted"],
        }

    def screen_info(self):
        return {"enabled": bool(load_config().get("screen_share")),
                "viewers": self.screen_viewers}


MANAGER = RunManager()
from . import __version__

_background_started = False


def start_background():
    """Start the scheduler and the proactive watcher exactly once,
    however the app is being served (serve(), uvicorn directly, or
    the desktop launcher)."""
    global _background_started
    if _background_started:
        return
    _background_started = True
    MANAGER.queue.start()
    MANAGER.scheduler.start()
    threading.Thread(target=_watcher_loop, daemon=True,
                     name="deskdora-watcher").start()


from contextlib import asynccontextmanager


@asynccontextmanager
async def _lifespan(_app):
    start_background()
    yield


# Docs and the OpenAPI schema are disabled entirely: served by
# default, they handed any unauthenticated LAN client a complete
# map of the control surface (vibe S3).  The UIs never use them.
app = FastAPI(title="DeskDora", version=__version__, lifespan=_lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def _no_store(request, call_next):
    # The UI is a local app shell: after an upgrade the window must never
    # be served a stale cached page (WebKitGTK happily caches the old UI).
    # The security-headers middleware below is registered last, so it
    # wraps this one and the guard, and sets no-store on guard
    # refusals too.
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}

# Companion PIN brute-force throttle: in-memory, per client IP.
# After 10 failed PIN guesses within 5 minutes the IP is refused
# (429) for a 5 minute cooldown.  Every path that accepts a PIN
# goes through _pin_auth_result below, which checks the throttle
# BEFORE comparing, so a lockout refuses correct guesses too and
# no endpoint is an unthrottled PIN oracle.  Only actual guesses
# (a PIN header was presented and did not match) count; requests
# with no credential at all do not.  A successful PIN auth clears
# the IP's failure history.  API-key and valid-session auth may
# bypass the PIN throttle; a presented PIN may not.
_PIN_MAX_FAILURES = 10
_PIN_WINDOW_SECONDS = 300.0
_PIN_COOLDOWN_SECONDS = 300.0
_pin_failures = {}
_pin_locked_until = {}
_pin_throttle_lock = threading.Lock()


def _pin_throttled(client):
    if not client:
        return False
    with _pin_throttle_lock:
        return _pin_locked_until.get(client, 0.0) > time.time()


def _pin_record_failure(client):
    if not client:
        return
    now = time.time()
    with _pin_throttle_lock:
        fails = [t for t in _pin_failures.get(client, [])
                 if now - t < _PIN_WINDOW_SECONDS]
        fails.append(now)
        if len(fails) >= _PIN_MAX_FAILURES:
            _pin_locked_until[client] = now + _PIN_COOLDOWN_SECONDS
            _pin_failures.pop(client, None)
        else:
            _pin_failures[client] = fails


def _pin_clear(client):
    if not client:
        return
    with _pin_throttle_lock:
        _pin_failures.pop(client, None)
        _pin_locked_until.pop(client, None)


def _client_host(request):
    return request.client.host if request.client else ""


def _is_private_client(client):
    """PIN and session auth are local-network credentials: only
    loopback, private and link-local client addresses may use
    them.  A public client address is refused even with the
    correct PIN, so a forwarded port does not turn the PIN into
    an internet-facing password."""
    if client in _LOCAL_HOSTS:
        return True
    try:
        addr = ipaddress.ip_address(client)
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback
                or addr.is_link_local)


def _pin_auth_result(request, cfg=None):
    """The one central PIN check, used by the guard, /api/status,
    the screen stream and /api/companion/auth.

    Returns "ok", "throttled", "bad", "none" (no PIN presented),
    "public" (non-private client) or "off" (companion switched
    off).  The throttle is checked before any comparison, a
    failure is recorded exactly once here, and success clears
    the failure history."""
    presented = request.headers.get("x-companion-pin")
    if presented is None:
        return "none"
    cfg = load_config() if cfg is None else cfg
    if not cfg.get("feature_companion", True):
        return "off"
    client = _client_host(request)
    if not _is_private_client(client):
        return "public"
    if _pin_throttled(client):
        return "throttled"
    if verify_companion_pin(cfg, presented):
        _pin_clear(client)
        return "ok"
    _pin_record_failure(client)
    return "bad"


def _api_key_ok(request):
    """DeskDora API-key authentication.  Refused entirely when API
    access is switched off in Settings > Features - the key stops
    working everywhere, not just in one place.  The API key is a
    full-scope owner credential (see README); the companion PIN
    and session are scoped to the allow-list below."""
    if not load_config().get("feature_api", True):
        return False
    return API_KEYS.verify(presented_key(request.headers))


# ---------------------------------------------------------------------
# Companion sessions: short-lived, capped, idle-expiring, recorded
# with the client that paired so Settings can list and disconnect
# them.  A session is a read-only companion credential (the screen
# stream <img> cannot send the PIN header); mutations still need
# the PIN header itself.
_SESSION_ABSOLUTE_SECONDS = 4 * 3600
_SESSION_IDLE_SECONDS = 30 * 60
_SESSION_MAX_TOTAL = 5
_SESSION_MAX_PER_CLIENT = 2
_session_lock = threading.Lock()


def _session_record(token):
    """Normalise a stored session (dict, or a legacy float expiry
    from older code/tests) to a record dict, or None."""
    raw = MANAGER.companion_sessions.get(token)
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return {"expires": float(raw), "created": 0.0,
                "last_seen": float(raw), "client": "",
                "user_agent": ""}
    if isinstance(raw, dict):
        return raw
    return None


def _prune_companion_sessions(now=None):
    now = time.time() if now is None else now
    with _session_lock:
        dead = []
        for tok in list(MANAGER.companion_sessions):
            rec = _session_record(tok)
            if rec is None or rec.get("expires", 0) <= now or \
                    now - rec.get("last_seen", now) > \
                    _SESSION_IDLE_SECONDS:
                dead.append(tok)
        for tok in dead:
            MANAGER.companion_sessions.pop(tok, None)


def _clear_companion_sessions():
    with _session_lock:
        MANAGER.companion_sessions.clear()


def _create_companion_session(request):
    _prune_companion_sessions()
    client = _client_host(request)
    now = time.time()
    with _session_lock:
        # Cap sessions per pairing client and in total; the
        # oldest sessions are disconnected first.
        mine = sorted(
            (tok for tok in MANAGER.companion_sessions
             if (_session_record(tok) or {}).get("client") == client),
            key=lambda tok: (_session_record(tok) or {}).get(
                "created", 0))
        while len(mine) >= _SESSION_MAX_PER_CLIENT:
            MANAGER.companion_sessions.pop(mine.pop(0), None)
        while len(MANAGER.companion_sessions) >= _SESSION_MAX_TOTAL:
            oldest = min(
                MANAGER.companion_sessions,
                key=lambda tok: (_session_record(tok) or {}).get(
                    "created", 0))
            MANAGER.companion_sessions.pop(oldest, None)
        token = secrets.token_urlsafe(24)
        MANAGER.companion_sessions[token] = {
            "expires": now + _SESSION_ABSOLUTE_SECONDS,
            "created": now, "last_seen": now, "client": client,
            "user_agent": (request.headers.get("user-agent")
                           or "")[:160],
        }
    return token


def _session_ok(request, cfg=None):
    cfg = load_config() if cfg is None else cfg
    if not cfg.get("feature_companion", True):
        return False
    if not _is_private_client(_client_host(request)):
        return False
    token = request.cookies.get("dd_companion_session")
    if not token:
        return False
    now = time.time()
    with _session_lock:
        rec = _session_record(token)
        if rec is None or rec.get("expires", 0) <= now or \
                now - rec.get("last_seen", now) > \
                _SESSION_IDLE_SECONDS:
            MANAGER.companion_sessions.pop(token, None)
            return False
        if isinstance(MANAGER.companion_sessions.get(token), dict):
            MANAGER.companion_sessions[token]["last_seen"] = now
    return True


def _authenticate(request, cfg=None):
    """Classify a caller: "local", "api", "companion" (PIN),
    "session", "none", "throttled", "public" or "off".
    A presented PIN is always judged by the central PIN check
    first, so it can never ride past the throttle on a session
    or API key presented alongside it."""
    cfg = load_config() if cfg is None else cfg
    pin_result = _pin_auth_result(request, cfg)
    if pin_result == "ok":
        return "companion"
    if pin_result in ("throttled", "public", "off"):
        return pin_result
    if pin_result == "bad":
        return "none"
    client = _client_host(request)
    if _api_key_ok(request):
        return "api"
    # The screen stream and companion auth are paired-only even
    # from loopback, so a session cookie outranks loopback there.
    # Everywhere else loopback is the owner at their own desktop
    # and a stray companion cookie must not shrink their scope.
    if request.url.path in ("/api/screen.mjpg",
                            "/api/companion/auth") \
            and _session_ok(request, cfg):
        return "session"
    if client in _LOCAL_HOSTS:
        return "local"
    if _session_ok(request, cfg):
        return "session"
    return "none"


# The companion scope: exactly what the phone companion page uses
# and what the README promises.  Settings, providers, disclosure,
# backup, access keys, sandbox control and deletes are NOT here;
# they need loopback or the API key.
_COMPANION_GET = (
    r"/api/status", r"/api/runs", r"/api/runs/[^/]+",
    r"/api/queue", r"/api/mcp", r"/api/proposals",
    r"/api/providers", r"/api/knowledge/search",
    r"/api/sandbox/status", r"/api/cost-caps", r"/api/mcp/client",
    r"/api/screen\.mjpg",
)
_COMPANION_POST = (
    r"/api/run", r"/api/queue", r"/api/kill", r"/api/pause",
    r"/api/resume", r"/api/reset", r"/api/completion/dismiss",
    r"/api/confirmations/[^/]+", r"/api/runs/approve-plan",
    r"/api/queue/pause", r"/api/queue/resume",
    r"/api/proposals/[^/]+/(approve|dismiss)",
    r"/api/sandbox/takeover", r"/api/companion/auth",
    r"/api/companion/logout",
)
_COMPANION_DELETE = (r"/api/queue/[^/]+",)


def _companion_scope_ok(method, path):
    patterns = {"GET": _COMPANION_GET, "POST": _COMPANION_POST,
                "DELETE": _COMPANION_DELETE}.get(method, ())
    return any(re.fullmatch(pat, path) for pat in patterns)


def _host_allowed(request, cfg):
    """Host allow-list (DNS-rebinding defence).  Loopback names,
    private/loopback IP literals (the LAN address the phone
    typed), single-label machine names and .local names are
    allowed; any other fully-qualified domain is refused, so a
    web page whose domain rebinds to this machine still arrives
    with a foreign Host and is turned away.  Operators behind a
    named reverse proxy can add hosts with
    DESKDORA_ALLOWED_HOSTS (comma separated)."""
    host = (request.headers.get("host") or "").strip().lower()
    if not host:
        return False
    if host.startswith("["):
        name = host[1:].split("]", 1)[0]
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 \
            else host
    if name in _LOCAL_HOSTS:
        return True
    extra = {h.strip().lower() for h in os.environ.get(
        "DESKDORA_ALLOWED_HOSTS", "").split(",") if h.strip()}
    if name in extra:
        return True
    lan_host = str(cfg.get("companion_lan_host") or "").strip().lower()
    if lan_host and name == lan_host:
        return True
    try:
        addr = ipaddress.ip_address(name)
        return bool(addr.is_private or addr.is_loopback
                    or addr.is_link_local)
    except ValueError:
        pass
    if name.endswith(".local") and re.fullmatch(
            r"[a-z0-9][a-z0-9.-]*", name):
        return True
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]*", name))


def _cross_site(request):
    """True when a browser labels this request cross-site or it
    carries a foreign Origin.  Requests with no Origin (desktop
    shell, curl, local processes) are not cross-site."""
    origin = request.headers.get("origin")
    if request.headers.get("sec-fetch-site") == "cross-site":
        return True
    if origin == "null":
        return True
    if origin:
        from urllib.parse import urlparse
        return urlparse(origin).netloc != \
            request.headers.get("host", "")
    return False


def _guard_refusal(detail, status_code):
    return JSONResponse({"detail": detail}, status_code=status_code)


@app.middleware("http")
async def _companion_guard(request, call_next):
    cfg = load_config()
    path = request.url.path
    # DNS rebinding: validate Host on every request, static
    # files included, before anything trusts loopback.
    if not _host_allowed(request, cfg):
        return _guard_refusal("host not allowed", 403)
    # CSRF / drive-by defence: state-changing requests, and the
    # two GETs with side effects (MCP discover connects to
    # configured servers; catalog refresh fetches provider models
    # with the stored key), refuse cross-site browser origins.
    state_changing = request.method in ("POST", "DELETE", "PUT",
                                        "PATCH")
    side_effect_get = request.method == "GET" and (
        (path == "/api/mcp/client"
         and request.query_params.get("discover") in ("true", "1"))
        or path.startswith("/api/catalog/"))
    if path.startswith("/api/") and path != "/api/webhooks/inbound" \
            and (state_changing or side_effect_get) \
            and _cross_site(request):
        return _guard_refusal(
            "cross-origin state-changing requests are refused", 403)
    companion_on = bool(cfg.get("feature_companion", True))
    if path in ("/companion.html", "/api/companion/auth",
                "/api/screen.mjpg") and not companion_on:
        return _guard_refusal(
            "companion is switched off in Settings", 403)
    if not path.startswith("/api/"):
        # The desktop shell is not public to the LAN: only
        # loopback or the API key may load it.  The companion
        # page and its fonts/logo stay reachable so the phone
        # can pair.
        if path in ("/", "/index.html"):
            kind = _authenticate(request, cfg)
            request.state.auth_kind = kind
            if kind not in ("local", "api"):
                return _guard_refusal(
                    "the desktop app is only served on this "
                    "computer; phones use /companion.html", 403)
        return await call_next(request)
    if path == "/api/webhooks/inbound":
        # The inbound webhook carries its own HMAC signature
        # check in the handler; the companion PIN is not its
        # credential and must not block signed deliveries.
        request.state.auth_kind = "webhook"
        return await call_next(request)
    kind = _authenticate(request, cfg)
    request.state.auth_kind = kind
    if kind == "throttled":
        return _guard_refusal(
            "too many failed companion PIN attempts - "
            "try again later", 429)
    if kind == "public":
        return _guard_refusal(
            "companion PIN access is only accepted from the "
            "local network", 403)
    if kind == "off":
        return _guard_refusal(
            "companion is switched off in Settings", 403)
    if kind in ("local", "api"):
        return await call_next(request)
    if kind == "companion":
        if _companion_scope_ok(request.method, path):
            # MCP client discover connects to servers; that is a
            # desktop action, not a companion read.
            if path == "/api/mcp/client" and \
                    request.query_params.get("discover") in \
                    ("true", "1"):
                return _guard_refusal(
                    "MCP discover is a desktop action", 403)
            return await call_next(request)
        return _guard_refusal(
            "the companion PIN does not allow this; use the "
            "desktop app or the API key", 403)
    if kind == "session":
        # Sessions are read-only companion credentials, plus
        # logging themselves out.
        if (request.method == "GET"
                and _companion_scope_ok("GET", path)
                and not (path == "/api/mcp/client" and
                         request.query_params.get("discover")
                         in ("true", "1"))) or \
                path == "/api/companion/logout":
            return await call_next(request)
        return _guard_refusal(
            "companion session is read-only; unlock with the "
            "PIN for controls", 403)
    # Unauthenticated: /api/status answers with its minimal
    # payload (the companion login screen), the screen stream
    # and companion auth answer 401 in their handlers; every
    # other API path is refused here.
    if path in ("/api/status", "/api/screen.mjpg",
                "/api/companion/auth"):
        return await call_next(request)
    return _guard_refusal(
        "companion authentication required for non-local access",
        401)


@app.middleware("http")
async def _security_headers(request, call_next):
    # Registered last, so outermost: these headers land on every
    # response, including guard refusals.  Inline script/style
    # are part of both single-file pages, so the CSP allows
    # those while still pinning every other source to this
    # origin and refusing framing outright.
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: "
        "blob:; font-src 'self'; connect-src 'self'; "
        "media-src 'self' blob:; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self'")
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    return response


class RunRequest(BaseModel):
    goal: str
    planner: str | None = None
    dry_run: bool | None = None
    allow_vision_fallback: bool = False
    mode: str | None = None
    bound_app: str | None = None


class SoundRequest(BaseModel):
    event: str


class ApprovePlanRequest(BaseModel):
    approved: bool
    skip: list[int] = []
    plan_id: str | None = None
    plan_hash: str | None = None


class AskRequest(BaseModel):
    question: str


class DescribeRequest(BaseModel):
    text: str


class RoutineRunRequest(BaseModel):
    params: dict = {}


class ConfirmRequest(BaseModel):
    approved: bool
    step_hash: str | None = None


class RoutineRequest(BaseModel):
    name: str
    goal: str
    planner_mode: str = ""
    schedule: str | None = None
    trigger: dict | None = None


class FromRunRequest(BaseModel):
    name: str
    run_id: str
    schedule: str | None = None


class PlaceRequest(BaseModel):
    alias: str
    path: str


class ForgetRequest(BaseModel):
    kind: str          # places | apps | goals | routines
    key: str


class SayRequest(BaseModel):
    text: str


def _require_confirmed(confirm):
    """Explicit per-action confirmation for destructive endpoints
    (vibe S5): transport auth alone is not a confirmation.  The
    caller must pass confirm=true, which the UIs do only from the
    button the user pressed for exactly this action (the desktop
    UI asks in a dialog first where it has one)."""
    if confirm is not True:
        raise HTTPException(
            409, "confirmation required: pass confirm=true to "
                 "confirm it explicitly")


_permission_cache = {"ts": 0.0, "value": None}


def permission_state():
    """OS permission, cached 5 s: /api/status polls every 1.2 s
    and the probes touch the accessibility bus."""
    now = time.time()
    if _permission_cache["value"] is not None and \
            now - _permission_cache["ts"] < 5:
        return _permission_cache["value"]
    value = permissions.check_permission()
    _permission_cache.update(ts=now, value=value)
    return value


_ollama_probe_cache = {"ts": 0.0, "available": False,
                       "refreshing": False}
_ollama_probe_lock = threading.Lock()


def _ollama_available(model):
    """Ollama reachability for /api/status, never blocking the poll.

    The probe is a synchronous HTTP call with a 3 s timeout and
    /api/status is polled every 1.2-2.5 s.  Probing inline meant
    every poll slower than the probe timeout started another probe
    before the cache landed, so status never answered at all on a
    slow loopback (Windows CI, 2026-12-26).  Serve the last known
    value and refresh it single-flight in the background; the next
    poll, a second or two later, carries the fresh answer."""
    now = time.time()
    with _ollama_probe_lock:
        fresh = now - _ollama_probe_cache["ts"] < 10
        if fresh or _ollama_probe_cache["refreshing"]:
            return _ollama_probe_cache["available"]
        _ollama_probe_cache["refreshing"] = True

    def refresh():
        try:
            available = OllamaPlanner(model=model).available()
        except Exception:
            available = False
        with _ollama_probe_lock:
            _ollama_probe_cache.update(
                ts=time.time(), available=available,
                refreshing=False)

    threading.Thread(target=refresh, daemon=True,
                     name="deskdora-ollama-probe").start()
    return _ollama_probe_cache["available"]


def _platform_name():
    import sys
    return {"darwin": "macos", "win32": "windows"}.get(
        sys.platform, "linux")


@app.get("/api/status")
def status(request: Request):
    cfg = load_config()
    kind = getattr(request.state, "auth_kind", "none")
    if kind not in ("local", "api", "companion", "session"):
        # Unauthenticated remote callers get the minimal payload
        # the companion login screen needs - and nothing else.
        # The full payload carries the run's goal, its result
        # (including answers: text extracted from the screen and
        # the clipboard), the pending plan and the pending
        # confirmation; the guard's exemption for this endpoint
        # was written when the payload was only flags, and it
        # grew.  The guard's central PIN check has already
        # judged any presented PIN (throttle first, failure
        # recorded once), so this endpoint is not a PIN oracle.
        return {
            "state": {"running": bool(MANAGER.state["running"]),
                      "goal": "", "planner_mode": "",
                      "result": None, "connection_error": None,
                      "pending_plan": None, "planner_error": None,
                      "completion": None, "tone_events": []},
            "last_event": None,
            "config": {
                "has_pin": pin_is_set(cfg),
                "feature_companion": bool(
                    cfg.get("feature_companion", True))},
            "ollama_available": False,
            "pending_confirmation": None,
            "kill_tripped": MANAGER.kill.is_tripped(),
            "progress": {"running": bool(MANAGER.state["running"])},
            "screen_share": MANAGER.screen_info(),
            "authenticated": False,
        }
    ollama = None  # probe goes through the cache below
    pending = None
    if MANAGER.pending:
        p = MANAGER.pending
        pill = p.get("pill")
        pending = {"id": p["id"],
                   "step": scrub_for_log(p["step"]),
                   "action": str(p["step"].get("action") or ""),
                   "description": p["description"],
                   "summary": p.get("summary")
                   or confirmation_summary(p["step"]),
                   "step_hash": p.get("step_hash"),
                   "expires_at": p.get("expires_at"),
                   "generation": p.get("generation"),
                   "risk": p.get("risk"),
                   "countdown_seconds": p.get("countdown_seconds"),
                   "pill": pill.tick() if pill is not None else None}
    gate = disclosure_gate(cfg)
    agent = MANAGER.agent
    takeover = agent.takeover.snapshot() if agent is not None \
        else {"paused": False, "reason": None}
    recent = [{"title": t["title"], "status": t["status"]}
              for t in MANAGER.tasks[-5:]][::-1]
    if MANAGER.state.get("goal"):
        recent.insert(0, {"title": MANAGER.state["goal"],
                          "status": "running" if MANAGER.state[
                              "running"] else "recent"})
    payload = {
        "state": {k: v for k, v in MANAGER.state.items()
                  if k != "last_event"},
        "last_event": MANAGER.state["last_event"],
        "config": public_config(cfg),
        "ollama_available": _ollama_available(cfg["model"]),
        "pending_confirmation": pending,
        "permission": permission_state(),
        "kill_tripped": MANAGER.kill.is_tripped(),
        "progress": MANAGER.progress_payload(),
        "screen_share": MANAGER.screen_info(),
        "mode": cfg.get("mode", "drive"),
        "bound_app": cfg.get("bound_app", ""),
        "recipient": gate["recipient"],
        "recipient_indicator": disclosure_mod.indicator_state(
            gate["recipient"],
            active=bool(MANAGER.state["running"])),
        "disclosure": {k: gate[k] for k in (
            "allowed", "withdrawn", "disclosure_version",
            "reason")},
        "guide": MANAGER.guide_board.render_spec(),
        "takeover": takeover,
        "tasks": list(MANAGER.tasks[-20:]),
    }
    payload["compact"] = compact_surface(
        status=payload, recent_tasks=recent,
        mode=payload["mode"], recipient=gate["recipient"],
        platform=_platform_name(),
        background_available=bool(
            agent.background_capability.get("available"))
        if agent is not None else True)
    payload["authenticated"] = True
    if kind in ("companion", "session"):
        # The phone gets the run state it renders, not the whole
        # settings document: config shrinks to the fields the
        # companion page reads, and desktop-only sections go.
        payload["config"] = {
            "has_pin": pin_is_set(cfg),
            "feature_companion": bool(
                cfg.get("feature_companion", True)),
            "theme": theme_of(cfg),
            "planner": cfg.get("planner", "auto"),
        }
        for key in ("guide", "compact", "tasks", "disclosure",
                    "permission", "recipient"):
            payload.pop(key, None)
    return payload


@app.post("/api/run")
def run(req: RunRequest, request: Request):
    # The source badge follows the credential, not a caller-
    # asserted header: a companion PIN/session run is a companion
    # run, the desktop UI badge needs loopback, and only the
    # remaining header values (mcp/api) are taken as asserted.
    kind = getattr(request.state, "auth_kind", "none")
    asserted = request.headers.get("x-deskdora-client", "api")
    if kind in ("companion", "session"):
        source = "companion"
    elif asserted == "ui" and kind == "local":
        source = "ui"
    elif asserted in ("mcp", "api"):
        source = asserted
    else:
        source = "api"
    # Features panel: with the MCP server switched off, runs that
    # arrive through it are refused at the service - the MCP process
    # also checks on startup, but the service is the enforcement.
    if source == "mcp" and not load_config().get("feature_mcp", True):
        raise HTTPException(403, "MCP server is switched off in "
                                 "Settings > Features")
    if not req.goal.strip():
        raise HTTPException(400, "goal is empty")
    return MANAGER.start_run(
        req.goal.strip(), req.planner, source=source,
        dry_run=req.dry_run,
        allow_vision_fallback=req.allow_vision_fallback,
        run_mode=req.mode, bound_app=req.bound_app)


@app.post("/api/kill")
def kill():
    return MANAGER.trip_kill()


_inbound_trigger = None


def _get_inbound_trigger():
    """The inbound webhook verifier, rebuilt when the configured
    secret changes. The secret comes from the
    DESKDORA_WEBHOOK_SECRET environment variable or the
    inbound_secret field of webhooks.json in the data directory.
    No secret means inbound triggers are off."""
    global _inbound_trigger
    secret = os.environ.get("DESKDORA_WEBHOOK_SECRET", "")
    if not secret:
        try:
            with open(os.path.join(DATA_DIR, "webhooks.json")) as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                secret = str(data.get("inbound_secret") or "")
                env_name = str(data.get("inbound_secret_env") or "")
                if not secret and env_name:
                    secret = os.environ.get(env_name, "")
        except (OSError, json.JSONDecodeError):
            secret = ""
    if _inbound_trigger is None or _inbound_trigger.secret != secret:
        from .webhooks import InboundTrigger
        _inbound_trigger = InboundTrigger(secret=secret)
    return _inbound_trigger


@app.post("/api/webhooks/inbound")
async def webhooks_inbound(request: Request):
    """Signed inbound trigger. A webhook can start a task or trip
    the kill switch; it can never approve anything. Runs go
    through the normal path, so confirmations, the money floor,
    the deny list and the kill switch all still apply."""
    if not load_config().get("feature_webhooks", True):
        return JSONResponse(
            {"error": "webhooks are switched off in Settings"},
            status_code=403)
    chunks=[]; total=0
    async for chunk in request.stream():
        total+=len(chunk)
        if total>65536: return JSONResponse({"error":"body too large"},status_code=413)
        chunks.append(chunk)
    body=b"".join(chunks)
    source=request.client.host if request.client else "unknown"
    status, payload = _get_inbound_trigger().handle(
        dict(request.headers), body, source=source)
    if status != 202:
        return JSONResponse(payload, status_code=status)
    action = payload.get("action")
    if action == "kill":
        MANAGER.trip_kill()
        return JSONResponse({"ok": True, "action": "kill"},
                            status_code=202)
    if action == "status":
        return JSONResponse({
            "ok": True, "action": "status",
            "running": bool(MANAGER.state["running"]),
            "kill_tripped": MANAGER.kill.is_tripped()},
            status_code=202)
    try:
        result = MANAGER.start_run(payload["goal"],
                                   payload.get("planner"),
                                   source="webhook")
    except HTTPException as exc:
        return JSONResponse({"error": str(exc.detail)},
                            status_code=exc.status_code)
    return JSONResponse({**result, "action": "run_task",
                         "note": payload.get("note", "")},
                        status_code=202)


class SteerRequest(BaseModel):
    text: str
    kind: str = "steer"
@app.post("/api/steer")
def steer(req: SteerRequest):
    try: item=MANAGER.steer_queue.push(req.text,kind=req.kind)
    except Exception as exc: raise HTTPException(400,str(exc))
    return {"ok":True,"item":item}
@app.post("/api/pause")
def pause():
    """Freeze: active run pauses at its next step boundary; the
    queue holds its remaining items."""
    return MANAGER.pause_all()


@app.post("/api/resume")
def resume():
    """Resume a frozen run and/or the queue.  After a kill, this
    continues the queue - a killed run never resumes mid-action."""
    return MANAGER.resume_all()


@app.post("/api/reset")
def reset():
    """Clear a finished/stopped run back to idle."""
    return MANAGER.reset_state()


@app.post("/api/completion/dismiss")
def completion_dismiss():
    """Dismiss the success completion state (v3.7.2) - the user
    has seen the "work done" moment and moved on."""
    return MANAGER.dismiss_completion()


@app.post("/api/confirmations/{cid}")
def confirm(cid: str, req: ConfirmRequest, request: Request):
    if req.approved and request.headers.get(
            "x-deskdora-client") == "mcp":
        raise HTTPException(
            403, "MCP clients cannot approve confirmations; "
                 "a person approves in the app or on the "
                 "companion")
    credential = "api_key" if presented_key(
        request.headers) else None
    return MANAGER.answer_confirmation(
        cid, req.approved, step_hash=req.step_hash,
        credential=credential)


def _safe_run_dir(run_id: str) -> str:
    """Resolve a caller-supplied run_id to a directory inside
    RUNS_DIR. The id is reduced to its final path component
    (treating both path separators alike) and the joined path is
    checked to sit directly inside the runs directory. Anything
    that would escape raises 404, matching the not-found behaviour
    for a run that does not exist."""
    name = os.path.basename(
        run_id.replace("\\", "/").rstrip("/"))
    if not name or name in (".", ".."):
        raise HTTPException(404, "run not found")
    path = os.path.join(RUNS_DIR, name)
    if os.path.dirname(os.path.realpath(path)) != \
            os.path.realpath(RUNS_DIR):
        raise HTTPException(404, "run not found")
    return path


@app.get("/api/runs")
def runs(limit: int = 200):
    # Summary only, capped: the full event list of every run ever
    # recorded used to ride this polling endpoint (vibe V1).  The
    # detail endpoint below serves one run's events on demand.
    out = list_runs(RUNS_DIR, include_events=False,
                    limit=max(1, min(limit, 1000)))
    for r in out:
        r["planner_display"] = planner_display(r.get("planner_mode"))
        try:
            r.update(_conversations().meta(r["id"]))
        except Exception:
            r.update({"tags": [], "pinned": False,
                      "archived": False})
    return out


@app.get("/api/runs/{run_id}")
def run_detail(run_id: str):
    run_dir = _safe_run_dir(run_id)
    path = os.path.join(run_dir, "log.jsonl")
    if not os.path.isfile(path):
        raise HTTPException(404, "run not found")
    events = read_log(path)
    shots = sorted(f for f in os.listdir(run_dir)
                   if f.endswith(".png"))
    start_ev = next((e for e in events if e["kind"] == "run_start"), {})
    from .protocol import TimingBreakdown
    timing = TimingBreakdown()
    for event in events:
        if event.get("kind") == "timing":
            timing.record(f"step{event.get('index')}",
                          act=event.get("act_ms") or 0)
    return {"id": run_id, "events": events, "screenshots": shots,
            "planner_display": planner_display(
                start_ev.get("planner_mode")),
            "source": start_ev.get("source", "ui"),
            "timing": timing.summary(),
            "timing_table": timing.format_table()}


@app.get("/api/runs/{run_id}/screenshots/{name}")
def run_screenshot(run_id: str, name: str):
    path = os.path.join(_safe_run_dir(run_id), os.path.basename(name))
    if not os.path.isfile(path):
        raise HTTPException(404, "screenshot not found")
    return FileResponse(path, media_type="image/png")


@app.delete("/api/runs/{run_id}")
def run_delete(run_id: str, confirm: bool = False):
    """Delete one run's history record (its log + screenshots)."""
    _require_confirmed(confirm)
    path = _safe_run_dir(run_id)
    if not os.path.isdir(path):
        raise HTTPException(404, "run not found")
    if MANAGER.state.get("running") \
            and MANAGER.state.get("run_dir") == path:
        raise HTTPException(409, "that run is still in progress")
    shutil.rmtree(path)


# ---------------------------------------------------------------------------
# v3.3 endpoints: sounds, plan approval, undo, report export, ask
# ---------------------------------------------------------------------------

@app.post("/api/sound")
def sound_test(req: SoundRequest):
    """Queue one event tone for the window to play (the app
    window's app-opened tone, posted by the window shell at
    launch).  Settings previews no longer come through here -
    they play locally in the page, so a preview can audition the
    tone currently picked, saved or not."""
    cfg = load_config()
    played = MANAGER.emit_tone(req.event, cfg)
    return {"ok": played, "event": req.event}


@app.post("/api/runs/approve-plan")
def approve_plan(req: ApprovePlanRequest, request: Request):
    if req.approved and request.headers.get(
            "x-deskdora-client") == "mcp":
        raise HTTPException(
            403, "MCP clients cannot approve a plan; a person "
                 "approves in the app or on the companion")
    credential = "api_key" if presented_key(
        request.headers) else None
    return MANAGER.approve_plan(
        req.approved, req.skip, plan_id=req.plan_id,
        plan_hash=req.plan_hash, credential=credential)


@app.post("/api/runs/{run_id}/undo")
def run_undo(run_id: str, confirm: bool = False):
    """Undo a run's journaled file changes (moves only).  Conflicts
    are reported, never silently overwritten."""
    cfg = load_config()
    if not cfg.get("feature_undo", True):
        raise HTTPException(403, "Undo is switched off in "
                                 "Settings > Features")
    _require_confirmed(confirm)
    path = _safe_run_dir(run_id)
    if not os.path.isdir(path):
        raise HTTPException(404, "run not found")
    return filejournal.undo_run(path)


@app.get("/api/runs/{run_id}/report")
def run_report(run_id: str):
    """Self-contained HTML report for one run (offline-viewable)."""
    path = _safe_run_dir(run_id)
    if not os.path.isdir(path):
        raise HTTPException(404, "run not found")
    from fastapi.responses import HTMLResponse
    return HTMLResponse(render_report(path))


@app.post("/api/ask")
def ask(req: AskRequest):
    """Ask about my screen: read-only Q&A over the accessibility
    tree.  Built-in mode answers extractively and says so; an LLM
    planner's answer is labelled with its provider/model."""
    cfg = load_config()
    if not cfg.get("feature_ask_screen", True):
        raise HTTPException(403, "Ask about screen is switched off "
                                 "in Settings > Features")
    if not req.question.strip():
        raise HTTPException(400, "question is empty")
    from .drivers import get_driver
    try:
        driver = get_driver(None if cfg.get("driver", "auto") == "auto"
                            else cfg["driver"])
        observation = driver.observe()
    except Exception as exc:
        raise HTTPException(503, str(exc))
    mode = cfg["planner"]
    gate = disclosure_gate(cfg, mode)
    if not gate["allowed"]:
        raise HTTPException(403, {
            "error": "disclosure_required", **gate})
    planner, mode_label = get_planner(
        mode, model=cfg["model"], known_apps=base_known_apps(),
        memory=MANAGER.memory, providers=cfg.get("providers"),
        customs=cfg.get("custom_providers"))
    completer = None
    complete = getattr(planner, "complete_text", None)
    if callable(complete):
        completer = complete
    return answer_question(req.question.strip(), observation,
                           planner_display(mode_label),
                           completer=completer)


@app.post("/api/routines/describe")
def routines_describe(req: DescribeRequest):
    """Plain-words routine draft.  The built-in parser handles the
    common shapes; with an LLM planner configured, its JSON draft
    is tried first and the parser is the fallback.  Either way the
    draft is shown for confirmation before anything is saved."""
    cfg = load_config()
    text = req.text.strip()
    if not text:
        raise HTTPException(400, "description is empty")
    planner, mode_label = get_planner(
        cfg["planner"], model=cfg["model"],
        known_apps=base_known_apps(), memory=MANAGER.memory,
        providers=cfg.get("providers"),
        customs=cfg.get("custom_providers"))
    complete = getattr(planner, "complete_text", None)
    if callable(complete):
        try:
            raw = complete(
                "Turn the user's sentence into a routine draft. "
                "Reply with ONLY a JSON object: {\"goal\": str, "
                "\"schedule\": cron string or null, \"trigger\": "
                "{\"folder\": path} or null}.  Schedules: 'every "
                "morning' = '0 9 * * *'.  If you cannot, reply "
                "{\"error\": \"reason\"}.",
                text)
            draft = json.loads(raw)
            if draft.get("goal") and not draft.get("error"):
                return {"draft": {"goal": draft["goal"],
                                  "schedule": draft.get("schedule"),
                                  "trigger": draft.get("trigger")},
                        "via": planner_display(mode_label)}
        except Exception:
            pass  # fall through to the built-in parser
    try:
        return {"draft": describe_routine(text), "via": "Built-in"}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# ---------------------------------------------------------------------------
# v3.4 endpoints: diagnostics, templates, estimates
# ---------------------------------------------------------------------------

class TemplateRequest(BaseModel):
    name: str
    goal: str


@app.get("/api/diagnostics")
def diagnostics_get():
    """Measured live, never hard-coded (diagnostics.py)."""
    cfg = load_config()
    from .drivers import get_driver
    driver = get_driver(None if cfg.get("driver", "auto") == "auto"
                        else cfg["driver"])
    diag = diagnostics.collect(driver, cfg)
    return {**diag, "summary": diagnostics.summary_text(diag)}


@app.get("/api/templates")
def templates_list():
    return {"builtin": builtin_templates(),
            "personal": MANAGER.templates.list()}


@app.post("/api/templates")
def templates_create(req: TemplateRequest):
    try:
        return MANAGER.templates.add(req.name, req.goal)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.delete("/api/templates/{template_id}")
def templates_delete(template_id: str, confirm: bool = False):
    _require_confirmed(confirm)
    if not MANAGER.templates.delete(template_id):
        raise HTTPException(404, "template not found")
    return {"ok": True}


@app.post("/api/templates/from-run")
def templates_from_run(req: FromRunRequest):
    """Save a history run as a personal template (its goal,
    verbatim - running it goes through the normal path)."""
    run_dir = _safe_run_dir(req.run_id)
    if not os.path.isdir(run_dir):
        raise HTTPException(404, "run not found")
    events = read_log(os.path.join(run_dir, "log.jsonl"))
    start = next((e for e in events if e["kind"] == "run_start"),
                 None)
    if not start:
        raise HTTPException(400, "run has no goal recorded")
    try:
        return MANAGER.templates.add(req.name, start["goal"])
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/estimate")
def estimate_get(goal: str = ""):
    """History-derived estimate, or null - never invented."""
    cfg = load_config()
    if not cfg.get("feature_estimates", True) or not goal.strip():
        return {"estimate": None}
    est = estimates.estimate_for_goal(goal.strip(), RUNS_DIR)
    return {"estimate": est,
            "text": estimates.format_estimate(est) if est else None}


@app.post("/api/routines/from-run-parameterized")
def routines_from_run_parameterized(req: FromRunRequest):
    """Teach a routine from history (v3.3): like from-run, but the
    goal's path literals become parameters with the original
    values as defaults."""
    run_dir = _safe_run_dir(req.run_id)
    if not os.path.isdir(run_dir):
        raise HTTPException(404, "run not found")
    try:
        return record_parameterized(MANAGER.routines, req.name,
                                    run_dir, schedule=req.schedule)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# ---------------------------------------------------------------------------
# Task queue (v3.2): multiple works, executed in order - one desktop
# has one pointer and one keyboard, so queued tasks take turns.
# ---------------------------------------------------------------------------

class QueueAddRequest(BaseModel):
    goal: str
    planner: str | None = None


class QueueMoveRequest(BaseModel):
    direction: str


@app.get("/api/queue")
def queue_get():
    return MANAGER.queue.snapshot()


@app.post("/api/queue")
def queue_add(req: QueueAddRequest):
    try:
        item = MANAGER.queue.add(req.goal, req.planner)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return item


@app.delete("/api/queue/{item_id}")
def queue_remove(item_id: str):
    if not MANAGER.queue.remove(item_id):
        raise HTTPException(404, "no such queued item")
    return {"ok": True}


@app.post("/api/queue/{item_id}/move")
def queue_move(item_id: str, req: QueueMoveRequest):
    try:
        moved = MANAGER.queue.move(item_id, req.direction)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not moved:
        raise HTTPException(404, "item cannot be moved")
    return MANAGER.queue.snapshot()


@app.post("/api/queue/pause")
def queue_pause():
    MANAGER.queue.pause()
    return MANAGER.queue.snapshot()


@app.post("/api/queue/resume")
def queue_resume():
    MANAGER.queue.resume()
    return MANAGER.queue.snapshot()


@app.post("/api/queue/clear")
def queue_clear(confirm: bool = False):
    _require_confirmed(confirm)
    removed = MANAGER.queue.clear()
    return {"ok": True, "removed": removed}


# ---------------------------------------------------------------------
# Companion: MCP status, screen-share session + stream (v3.2)
# ---------------------------------------------------------------------
@app.get("/api/mcp")
def mcp_info():
    """How an MCP client connects.  Read-only: no credential
    management is exposed to the companion."""
    return {
        "available": shutil.which("deskdora-mcp") is not None,
        "enabled": bool(load_config().get("feature_mcp", True)),
        "command": "deskdora-mcp",
        "transport": "stdio",
        "config": {"mcpServers": {"deskdora": {
            "command": "deskdora-mcp",
            "env": {"DESKDORA_API_KEY": "<your DeskDora API key>"}}}},
    }


def _screen_auth_ok(request):
    """Screen share is paired-only: DeskDora API key, companion PIN
    header, or a companion session cookie (from /api/companion/auth).
    Loopback is NOT exempt - a live screen is not a read endpoint.
    The guard has already run the central PIN check, so this only
    reads the classification it recorded; it never re-judges a PIN
    (which would double-count failures)."""
    return getattr(request.state, "auth_kind", "none") in (
        "api", "companion", "session")


@app.post("/api/companion/auth")
def companion_auth(request: Request):
    """Exchange the companion PIN for a session cookie, so the
    companion page can load the screen stream (an <img> cannot send
    the PIN header).  The guard's central PIN check has already
    applied the throttle and recorded any failure."""
    if getattr(request.state, "auth_kind", "none") != "companion":
        raise HTTPException(401, "companion PIN required")
    token = _create_companion_session(request)
    MANAGER.emit_tone("companion_connected", load_config())
    resp = JSONResponse({"ok": True})
    resp.set_cookie("dd_companion_session", token,
                    max_age=_SESSION_ABSOLUTE_SECONDS,
                    httponly=True, samesite="lax", path="/")
    return resp


@app.post("/api/companion/logout")
def companion_logout(request: Request):
    """Disconnect this phone: drop its session and cookie."""
    token = request.cookies.get("dd_companion_session")
    if token:
        with _session_lock:
            MANAGER.companion_sessions.pop(token, None)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("dd_companion_session", path="/")
    return resp


@app.get("/api/companion/sessions")
def companion_sessions_list():
    """Paired phones, for Settings.  Loopback/API-key only (not
    in the companion scope).  Tokens are never listed."""
    _prune_companion_sessions()
    rows = []
    for tok in list(MANAGER.companion_sessions):
        rec = _session_record(tok) or {}
        rows.append({
            "client": rec.get("client", ""),
            "user_agent": rec.get("user_agent", ""),
            "created": rec.get("created", 0),
            "expires": rec.get("expires", 0),
            "last_seen": rec.get("last_seen", 0),
        })
    rows.sort(key=lambda r: r["created"])
    return {"sessions": rows, "count": len(rows)}


@app.post("/api/companion/disconnect")
def companion_disconnect():
    """Disconnect every paired phone at once.  Loopback/API-key
    only; the PIN itself is unchanged."""
    _prune_companion_sessions()
    count = len(MANAGER.companion_sessions)
    _clear_companion_sessions()
    return {"ok": True, "disconnected": count}


@app.post("/api/companion/pin/remove")
def companion_pin_remove():
    """Remove the companion PIN entirely (distinct from leaving
    the Settings field blank, which keeps it) and disconnect
    every paired phone.  Loopback/API-key only."""
    cfg = load_config()
    cfg["companion_pin"] = ""
    cfg["companion_pin_hash"] = ""
    save_config(cfg)
    _clear_companion_sessions()
    return {"ok": True, "has_pin": False}


def _lan_addresses():
    """This machine's private IPv4 addresses, best effort."""
    found = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            addr = info[4][0]
            if _is_private_client(addr) and \
                    not ipaddress.ip_address(addr).is_loopback \
                    and addr not in found:
                found.append(addr)
    except OSError:
        pass
    if not found:
        # UDP-connect trick: no packet is sent, the kernel just
        # picks the outbound interface address.
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.connect(("192.168.1.1", 80))
                addr = sock.getsockname()[0]
            finally:
                sock.close()
            if _is_private_client(addr) and \
                    not ipaddress.ip_address(addr).is_loopback:
                found.append(addr)
        except OSError:
            pass
    return found


# What serve() actually bound, for the Settings bind-state line.
_SERVE_BIND = {"host": None, "port": None}


def _companion_lan_url(cfg):
    host = str(cfg.get("companion_lan_host") or "").strip()
    if not host:
        addresses = _lan_addresses()
        host = addresses[0] if addresses else ""
    if not host:
        return "", ""
    port = _SERVE_BIND.get("port") or 8765
    return host, f"http://{host}:{port}/companion.html"


@app.get("/api/companion/lan-info")
def companion_lan_info():
    """Phone companion address, QR code and bind state for
    Settings.  Loopback/API-key only."""
    cfg = load_config()
    host, url = _companion_lan_url(cfg)
    qr_svg = ""
    if url:
        try:
            import segno
            import io
            buf = io.BytesIO()
            segno.make(url, error="m").save(
                buf, kind="svg", scale=4, border=2)
            qr_svg = buf.getvalue().decode("utf-8")
        except Exception:
            qr_svg = ""
    bound_host = _SERVE_BIND.get("host")
    return {
        "enabled": bool(cfg.get("companion_lan_enabled")),
        "configured_host": str(cfg.get("companion_lan_host") or ""),
        "lan_host": host,
        "url": url,
        "qr_svg": qr_svg,
        "bound_host": bound_host,
        "bound_port": _SERVE_BIND.get("port"),
        "serving_lan": bool(bound_host) and bound_host not in (
            "127.0.0.1", "::1", "localhost"),
        "has_pin": pin_is_set(cfg),
        "feature_companion": bool(cfg.get("feature_companion", True)),
        "warning": ("Phone companion traffic on the local network "
                    "is not encrypted. Use it only on a trusted "
                    "home network, never on shared or public "
                    "Wi-Fi, and never forward the port."),
    }


_SCREEN_MAX_VIEWERS = 3
_screen_viewer_lock = threading.Lock()


@app.get("/api/screen.mjpg")
def screen_stream(request: Request):
    """View-only live screen for paired companions (MJPEG).

    Monitoring-grade: ~3 fps when capture is fast, backing off when
    it is not.  Serves nothing while sharing is off, and stops at
    the next frame the moment it is toggled off.  At most
    _SCREEN_MAX_VIEWERS concurrent viewers, so one paired client
    cannot multiply capture loops at will."""
    if not _screen_auth_ok(request):
        raise HTTPException(401, "companion authentication required")
    cfg = load_config()
    if not cfg.get("screen_share"):
        raise HTTPException(403, "screen sharing is off")
    with _screen_viewer_lock:
        if MANAGER.screen_viewers >= _SCREEN_MAX_VIEWERS:
            raise HTTPException(
                429, "too many screen viewers; close another "
                     "companion view first")
        MANAGER.screen_viewers += 1
    session_token = request.cookies.get("dd_companion_session")

    def frames():
        started = time.time()
        try:
            while time.time() - started < 900:
                cfg_now = load_config()
                if not cfg_now.get("screen_share") or not \
                        cfg_now.get("feature_companion", True):
                    break
                if session_token and _session_record(
                        session_token) is None:
                    break
                t0 = time.time()
                try:
                    data, ctype = MANAGER.frame_provider()
                except Exception:
                    time.sleep(0.5)
                    continue
                # Re-check after capture: a frame grabbed across
                # the toggle-off moment is not yielded.
                cfg_now = load_config()
                if not cfg_now.get("screen_share") or not \
                        cfg_now.get("feature_companion", True):
                    break
                if session_token and _session_record(
                        session_token) is None:
                    break
                yield (b"--frame\r\nContent-Type: " + ctype.encode()
                       + b"\r\nContent-Length: "
                       + str(len(data)).encode() + b"\r\n\r\n"
                       + data + b"\r\n")
                took = time.time() - t0
                time.sleep(max(0.05, max(0.34, took * 1.25) - took))
        finally:
            with _screen_viewer_lock:
                MANAGER.screen_viewers = max(
                    0, MANAGER.screen_viewers - 1)

    return StreamingResponse(
        frames(), media_type="multipart/x-mixed-replace; boundary=frame")


@app.get("/api/routines")
def routines_list():
    return MANAGER.routines.list()


@app.post("/api/routines")
def routines_create(req: RoutineRequest):
    if req.trigger is not None:
        t = req.trigger
        if t.get("type") != "folder_change" or not t.get("path"):
            raise HTTPException(
                400, "trigger must be {'type': 'folder_change', "
                     "'path': ...}")
    return MANAGER.routines.save(req.name, req.goal, req.planner_mode,
                                 schedule=req.schedule, trigger=req.trigger)


@app.post("/api/routines/from-run")
def routines_from_run(req: FromRunRequest):
    run_dir = _safe_run_dir(req.run_id)
    if not os.path.isdir(run_dir):
        raise HTTPException(404, "run not found")
    try:
        return MANAGER.routines.record_from_run(req.name, run_dir,
                                                schedule=req.schedule)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/routines/{name}/run")
def routines_run(name: str, req: RoutineRunRequest | None = None):
    routine = MANAGER.routines.get(name)
    if not routine:
        raise HTTPException(404, "routine not found")
    MANAGER.routines.mark_run(name)
    goal = render_goal(routine, (req.params if req else None))
    return MANAGER.start_run(goal,
                             routine.get("planner_mode") or None,
                             routine_name=routine["name"])


@app.get("/api/scheduler/events")
def scheduler_events():
    return MANAGER.scheduler.events()


# ---------------------------------------------------------------------------
# Resident memory
# ---------------------------------------------------------------------------

@app.get("/api/memory")
def memory_get():
    return MANAGER.memory.snapshot()


@app.post("/api/memory/places")
def memory_set_place(req: PlaceRequest):
    try:
        entry = MANAGER.memory.set_place(req.alias, req.path)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"alias": req.alias.strip().lower(), **entry,
            "exists": os.path.isdir(req.path)}


@app.post("/api/memory/forget")
def memory_forget(req: ForgetRequest):
    if not MANAGER.memory.forget(req.kind, req.key):
        raise HTTPException(404, "no such memory entry")
    return {"ok": True}


@app.post("/api/memory/clear")
def memory_clear(confirm: bool = False):
    _require_confirmed(confirm)
    MANAGER.memory.clear()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Voice (offline TTS out, pluggable STT in)
# ---------------------------------------------------------------------------

@app.get("/api/voice")
def voice_info():
    cfg = load_config()
    voice_cfg = cfg.get("voice") or {}
    return {**voice.voice_providers_status(
                voice_cfg.get("providers") or {}),
            "settings": public_config(cfg).get("voice") or {}}


@app.post("/api/voice/say")
def voice_say(req: SayRequest):
    engine = voice.get_tts()
    started = voice.speak(req.text, engine=engine)
    return {"ok": started, "engine": engine.name}


@app.post("/api/voice/render")
def voice_render(req: SayRequest):
    out_dir = os.path.join(DATA_DIR, "voice")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "render.wav")
    try:
        voice.render_speech(req.text, path)
    except voice.VoiceError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "engine": voice.get_tts().name,
            "path": path, "bytes": os.path.getsize(path)}


@app.post("/api/voice/transcribe")
async def voice_transcribe(file: UploadFile = File(...),
                           provider: str | None = None,
                           language: str | None = None):
    import tempfile
    suffix = os.path.splitext(file.filename or "clip.wav")[1] or ".wav"
    # Stream with a hard cap (vibe CR4): the whole upload used to
    # be read into memory with no limit.  25 MB is far beyond any
    # voice clip this endpoint exists for.
    max_bytes = 25 * 1024 * 1024
    written = 0
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                tmp.close()
                os.unlink(tmp.name)
                raise HTTPException(
                    413, "audio upload too large (25 MB limit)")
            tmp.write(chunk)
        tmp_path = tmp.name
    cfg = load_config()
    voice_cfg = cfg.get("voice") or {}
    chosen = (provider or voice_cfg.get("stt_provider")
              or "local").strip().lower()
    lang = language or voice_cfg.get("language") or "auto"
    try:
        if chosen in ("local", ""):
            text = voice.transcribe(tmp_path)
            engine = voice.get_transcriber()
            engine_name = engine.name if engine else None
        else:
            spec = voice.STT_PROVIDERS.get(chosen)
            if spec is None:
                raise HTTPException(
                    400, f"unknown speech-to-text provider: {chosen}")
            if spec["kind"] == "cloud":
                recipient = disclosure_mod.recipient_for(
                    chosen if chosen in ("openai", "groq", "gemini")
                    else "custom",
                    base_url=(voice_cfg.get("providers") or {})
                    .get(chosen, {}).get("base_url", ""),
                    label=spec["label"])
                if not disclosure_mod.consent_satisfied(
                        cfg, recipient):
                    raise HTTPException(403, {
                        "error": "disclosure_required",
                        "recipient": recipient,
                        "detail": "Cloud transcription sends audio "
                                  "to " + spec["recipient"]
                                  + ". Agree to the disclosure "
                                    "first, or pick a local "
                                    "provider."})
            settings = (voice_cfg.get("providers") or {}).get(
                chosen) or {}
            text = voice.transcribe_with(
                chosen, tmp_path, settings=settings, language=lang)
            engine_name = chosen
    except voice.TranscriptionError as exc:
        raise HTTPException(400, str(exc))
    finally:
        os.unlink(tmp_path)
    return {"text": text, "engine": engine_name,
            "provider": chosen, "language": lang}


@app.delete("/api/routines/{name}")
def routines_delete(name: str, confirm: bool = False):
    _require_confirmed(confirm)
    if not MANAGER.routines.delete(name):
        raise HTTPException(404, "routine not found")
    return {"ok": True}


@app.get("/api/benchmark")
def benchmark():
    # Results live in the data directory (copied there when a
    # benchmark run is published); DESKDORA_BENCHMARK_RESULTS can
    # point elsewhere.  No developer-machine paths in the product.
    path = (os.environ.get("DESKDORA_BENCHMARK_RESULTS")
            or os.path.join(DATA_DIR, "benchmark-results.json"))
    if os.path.isfile(path):
        with open(path) as fh:
            return json.load(fh)
    return JSONResponse([], status_code=200)


@app.get("/api/config")
def config_get():
    return public_config(load_config())


@app.post("/api/config")
def config_post(cfg: dict, request: Request = None):
    if "autonomy" in cfg:
        try:
            validate_policy(cfg.get("autonomy") or {})
        except PolicyError as exc:
            raise HTTPException(400, str(exc))
        # Loosening never to confirm needs a human surface, not
        # an API key that can also start runs.
        if request is not None and presented_key(request.headers):
            current = load_config().get("autonomy") or {}
            for category, level in (cfg.get("autonomy")
                                    or {}).items():
                if current.get(category) == "never" and \
                        level == "confirm":
                    raise HTTPException(
                        403, "an API key cannot loosen autonomy; "
                             "change it on the desktop")
    if "theme" in cfg and cfg["theme"] not in THEMES:
        raise HTTPException(400, "theme must be 'light' or 'dark'")
    if "companion_pin" in cfg:
        # A blank PIN field means "keep the current PIN" (the field
        # is write-only); removing the PIN is the explicit
        # companion_pin_remove action below.  A PIN that is
        # actually being set must be at least 8 characters: a
        # short passphrase is stronger than digits, and the phone
        # field accepts the same characters as this one.  PINs
        # set before this rule keep working until changed.
        new_pin = cfg["companion_pin"]
        if not isinstance(new_pin, str):
            raise HTTPException(400, "companion_pin must be text")
        if new_pin.strip() and len(new_pin.strip()) < 8:
            raise HTTPException(
                400, "companion PIN must be at least 8 characters")
        if len(new_pin.strip()) > 64:
            raise HTTPException(
                400, "companion PIN must be at most 64 characters")
    if "companion_pin_remove" in cfg and not isinstance(
            cfg["companion_pin_remove"], bool):
        raise HTTPException(
            400, "companion_pin_remove must be true or false")
    if "companion_lan_enabled" in cfg and not isinstance(
            cfg["companion_lan_enabled"], bool):
        raise HTTPException(
            400, "companion_lan_enabled must be true or false")
    if "companion_lan_host" in cfg:
        lan_host = cfg["companion_lan_host"]
        if not isinstance(lan_host, str):
            raise HTTPException(
                400, "companion_lan_host must be text")
        lan_host = lan_host.strip()
        if lan_host and not _is_private_client(lan_host) and \
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*",
                                 lan_host):
            raise HTTPException(
                400, "companion LAN host must be a local network "
                     "address or name")
        if lan_host:
            try:
                addr = ipaddress.ip_address(lan_host)
            except ValueError:
                addr = None
            if addr is not None and not _is_private_client(lan_host):
                raise HTTPException(
                    400, "companion LAN host must be a private "
                         "local network address, not a public one")
    if "user_name" in cfg and not isinstance(cfg["user_name"], str):
        raise HTTPException(400, "user_name must be text")
    if "setup_complete" in cfg \
            and not isinstance(cfg["setup_complete"], bool):
        raise HTTPException(400, "setup_complete must be true or false")
    if "disclosure_consent" in cfg:
        raise HTTPException(
            400, "disclosure consent is set through "
                 "/api/disclosure, not config saves")
    if "mode" in cfg and cfg["mode"] not in (
            "guide", "drive", "background"):
        raise HTTPException(
            400, "mode must be guide, drive or background")
    if cfg.get("mode") == "background" and not str(
            cfg.get("bound_app")
            or load_config().get("bound_app") or "").strip():
        raise HTTPException(
            400, "background mode acts in one chosen app; "
                 "pick the app first")
    if "confirmation_countdown" in cfg:
        value = cfg["confirmation_countdown"]
        if not isinstance(value, (int, float)) \
                or isinstance(value, bool) \
                or not 3 <= value <= 120:
            raise HTTPException(
                400, "confirmation_countdown must be 3 to 120")
    if "takeover_tolerance" in cfg:
        value = cfg["takeover_tolerance"]
        if not isinstance(value, int) or isinstance(value, bool) \
                or not 0 <= value <= 100:
            raise HTTPException(
                400, "takeover_tolerance must be 0 to 100")
    if "hotkey" in cfg:
        hk = cfg["hotkey"]
        if not isinstance(hk, dict):
            raise HTTPException(400, "hotkey must be an object")
        if "enabled" in hk and not isinstance(hk["enabled"], bool):
            raise HTTPException(400, "hotkey.enabled must be "
                                     "true or false")
        if "combo" in hk:
            try:
                parse_combo(hk["combo"])
            except ValueError as exc:
                raise HTTPException(400, f"hotkey: {exc}")
    if "knowledge" in cfg and not isinstance(cfg["knowledge"], dict):
        raise HTTPException(400, "knowledge must be an object")
    if isinstance(cfg.get("knowledge"), dict):
        web = cfg["knowledge"].get("web_search") or {}
        if not isinstance(web, dict):
            raise HTTPException(400, "knowledge.web_search must be "
                                     "an object")
        provider = str(web.get("provider") or "").strip().lower()
        if provider and provider not in (
                "searxng", "brave", "tavily", "custom_json"):
            raise HTTPException(400, "unknown web search provider")
        endpoint = str(web.get("endpoint") or "").strip()
        if endpoint and not endpoint.startswith(
                ("http://", "https://")):
            raise HTTPException(
                400, "web search endpoint must start with http:// "
                     "or https://")
    if "sandbox" in cfg and not isinstance(cfg["sandbox"], dict):
        raise HTTPException(400, "sandbox must be an object")
    if isinstance(cfg.get("sandbox"), dict):
        screen = str(cfg["sandbox"].get("screen") or "1280x800")
        if not re.fullmatch(r"\d{3,5}x\d{3,5}", screen):
            raise HTTPException(400, "sandbox screen must look "
                                     "like 1280x800")
        port = cfg["sandbox"].get("vnc_port", 5999)
        if not isinstance(port, int) or not 1024 <= port <= 65535:
            raise HTTPException(400, "sandbox vnc_port must be "
                                     "1024 to 65535")
    if "cost_caps" in cfg:
        if not isinstance(cfg["cost_caps"], dict):
            raise HTTPException(400, "cost_caps must be an object")
        for field in ("per_run_usd", "per_day_usd",
                      "per_run_tokens", "per_run_calls"):
            value = cfg["cost_caps"].get(field, 0)
            if not isinstance(value, (int, float)) \
                    or isinstance(value, bool) or value < 0:
                raise HTTPException(
                    400, f"cost_caps.{field} must be a number "
                         "of zero or more")
    merged = load_config()
    _prev_cfg = dict(merged)
    current_pin = merged.get("companion_pin", "")
    current_pin_hash = merged.get("companion_pin_hash", "")
    # Captured before the blanket copy below overwrites them: the
    # field-wise merges further down need the stored values.
    _prev_knowledge = json.loads(json.dumps(
        merged.get("knowledge") or {}))
    _prev_sandbox = dict(merged.get("sandbox") or {})
    _prev_caps = dict(merged.get("cost_caps") or {})
    for key in DEFAULT_CONFIG:
        if key in cfg:
            merged[key] = cfg[key]
    # The stored PIN hash is never client-writable: a config save
    # cannot plant a hash for a PIN the caller chose elsewhere.
    merged["companion_pin_hash"] = current_pin_hash
    if cfg.get("companion_pin_remove") is True:
        merged["companion_pin"] = ""
        merged["companion_pin_hash"] = ""
    elif "companion_pin" in cfg and \
            str(cfg.get("companion_pin") or "").strip():
        # New PIN: save_config stores only its hash.
        merged["companion_pin"] = \
            str(cfg["companion_pin"]).strip()
        merged["companion_pin_hash"] = ""
    else:
        # The PIN field is write-only (public_config never returns
        # it), so a blank field on save means "keep the current
        # PIN", exactly like the provider API key fields.  A
        # legacy plaintext PIN is carried through once so
        # save_config migrates it to a hash.
        merged["companion_pin"] = current_pin
    if merged.get("companion_lan_enabled") and not pin_is_set(merged):
        raise HTTPException(
            400, "set a companion PIN before turning on local "
                 "network access for the phone companion")
    if "user_name" in cfg:
        # Stored trimmed and length-capped; blank is a legitimate
        # value (the wizard's name step is optional).
        merged["user_name"] = cfg["user_name"].strip()[:80]
    if isinstance(cfg.get("sounds"), dict):
        # Sounds merge field-wise so a partial update can't drop
        # event selections it didn't mention.  Tone selections
        # validate strictly, like every other setting: an unknown
        # event or a tone that doesn't exist is a 400, never a
        # silent save of a value nothing can play.
        current = sounds.sounds_config(merged)
        update = cfg["sounds"]
        if "enabled" in update:
            current["enabled"] = bool(update["enabled"])
        if "volume" in update:
            current["volume"] = update["volume"]
        if isinstance(update.get("events"), dict):
            try:
                sounds.validate_event_tones(update["events"])
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            for event, value in update["events"].items():
                current["events"][event] = \
                    sounds._migrate_value(event, value)
        merged["sounds"] = current
    if isinstance(cfg.get("hotkey"), dict):
        # Field-wise, like sounds: a partial update (just the
        # toggle) must not drop the recorded combo.
        stored_hk = {"enabled": True, "combo": "Ctrl+Alt+D"}
        stored_hk.update(load_config().get("hotkey") or {})
        stored_hk.update(cfg["hotkey"])
        merged["hotkey"] = stored_hk
    if "autonomy" in cfg:
        try:
            merged["autonomy"] = validate_policy(cfg["autonomy"])
        except PolicyError as exc:
            raise HTTPException(400, str(exc))
    # Knowledge, sandbox and cost caps merge field-wise, like
    # sounds and hotkey: a partial update cannot drop siblings,
    # and a blank web-search key keeps the stored one.
    if isinstance(cfg.get("knowledge"), dict):
        current = json.loads(json.dumps(_prev_knowledge))
        stored_key = ((current.get("web_search") or {})
                      .get("api_key") or "")
        for field in ("embedding_model_dir",):
            if field in cfg["knowledge"]:
                current[field] = str(
                    cfg["knowledge"][field] or "")[:500]
        if isinstance(cfg["knowledge"].get("web_search"), dict):
            web = dict(current.get("web_search") or {})
            update = cfg["knowledge"]["web_search"]
            for field in ("provider", "endpoint"):
                if field in update:
                    web[field] = str(update[field] or "").strip()
            web["provider"] = web.get("provider", "").lower()
            if str(update.get("api_key") or "").strip():
                web["api_key"] = str(update["api_key"]).strip()
            else:
                web["api_key"] = stored_key
            current["web_search"] = web
        merged["knowledge"] = current
    if isinstance(cfg.get("sandbox"), dict):
        current = dict(_prev_sandbox)
        for field in ("screen", "vnc", "vnc_port"):
            if field in cfg["sandbox"]:
                current[field] = cfg["sandbox"][field]
        current["vnc"] = bool(current.get("vnc", True))
        merged["sandbox"] = current
    if isinstance(cfg.get("voice"), dict):
        # Field-wise, and stored provider keys survive a save
        # that does not mention them (they are write-only).
        current = json.loads(json.dumps(
            load_config().get("voice") or {}))
        update = cfg["voice"]
        for field in ("stt_provider", "language", "microphone",
                      "tts_voice", "tts_rate", "push_to_talk"):
            if field in update:
                current[field] = update[field]
        if isinstance(update.get("providers"), dict):
            providers = dict(current.get("providers") or {})
            for pid, stored in update["providers"].items():
                if isinstance(stored, dict):
                    merged_stored = dict(providers.get(pid) or {})
                    for field in ("model", "base_url"):
                        if field in stored:
                            merged_stored[field] = stored[field]
                    if str(stored.get("api_key") or "").strip():
                        merged_stored["api_key"] = str(
                            stored["api_key"]).strip()
                    providers[pid] = merged_stored
            current["providers"] = providers
        merged["voice"] = current
    if isinstance(cfg.get("catalog"), dict):
        current = dict(load_config().get("catalog") or {})
        for field in ("vision", "tools", "tested_only", "query"):
            if field in cfg["catalog"]:
                current[field] = cfg["catalog"][field]
        merged["catalog"] = current
    if isinstance(cfg.get("cost_caps"), dict):
        current = dict(_prev_caps)
        for field in ("per_run_usd", "per_day_usd",
                      "per_run_tokens", "per_run_calls"):
            if field in cfg["cost_caps"]:
                current[field] = cfg["cost_caps"][field]
        merged["cost_caps"] = current
    save_config(merged)
    # Revocation: changing or removing the PIN, switching the
    # companion off, or switching screen share off disconnects
    # every paired phone immediately.
    pin_changed = cfg.get("companion_pin_remove") is True or (
        "companion_pin" in cfg
        and str(cfg.get("companion_pin") or "").strip())
    companion_turned_off = _prev_cfg.get(
        "feature_companion", True) and not merged.get(
            "feature_companion", True)
    share_turned_off = _prev_cfg.get("screen_share") and not \
        merged.get("screen_share")
    if pin_changed or companion_turned_off or share_turned_off:
        _clear_companion_sessions()
    return public_config(merged)


# ---------------------------------------------------------------------------
# Planner validation (v3.7): the error page's "Check again".
# ---------------------------------------------------------------------------

class PlannerValidateRequest(BaseModel):
    planner: str | None = None


# ---------------------------------------------------------------------------
# Settings backup: export / import (v3.7.3).  The document carries
# setup only - config (secrets scrubbed by backup.py), routines,
# personal templates.  Import is preview-then-confirm, and every
# apply first snapshots the CURRENT state as a pre-import backup
# the same section can restore.
# ---------------------------------------------------------------------------

def _backup_stores():
    # The same stores the rest of the API reads and writes -
    # one source of truth for routines and templates.
    return MANAGER.routines, MANAGER.templates


def _current_backup_doc():
    routines, templates = _backup_stores()
    return build_backup(load_config(), routines.list(),
                        templates.list())


def _read_backup_file(path):
    # Every read failure gets the same response (S6): distinct
    # messages for a missing file, a non-JSON file and a JSON file
    # with the wrong format stamp turned this into a path-existence
    # oracle for any caller who can reach the endpoint.  One
    # uniform refusal reveals none of that; a file that IS a valid
    # backup still previews and imports with full detail.
    path = (path or "").strip()
    if not path:
        raise HTTPException(400, "Enter the path to a backup file.")
    try:
        if not os.path.isfile(path):
            raise BackupError("unusable backup path")
        with open(path) as fh:
            data = json.load(fh)
        return parse_backup(data)
    except Exception:
        raise HTTPException(400, "That path can't be used as a "
                                 "backup.")


def _capture_apply_state(routines, templates):
    """The exact pre-apply state, for rollback (DD-A2): the raw
    config file bytes, the raw routine file bytes, and the
    personal templates.  Captured before anything is mutated."""
    config_bytes = None
    if os.path.isfile(CONFIG_PATH):
        with open(CONFIG_PATH, "rb") as fh:
            config_bytes = fh.read()
    routine_files = {}
    if os.path.isdir(routines.root):
        for fname in sorted(os.listdir(routines.root)):
            if fname.endswith(".json"):
                with open(os.path.join(routines.root, fname),
                          "rb") as fh:
                    routine_files[fname] = fh.read()
    return config_bytes, routine_files, templates.list()


def _rollback_apply(state, routines, templates):
    """Restore the state captured by _capture_apply_state, so a
    failed apply leaves the install exactly as it was (DD-A2)."""
    config_bytes, routine_files, prev_templates = state
    if config_bytes is not None:
        config_dir = os.path.dirname(CONFIG_PATH) or "."
        fd, tmp_path = tempfile.mkstemp(dir=config_dir,
                                        prefix="config-",
                                        suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(config_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, CONFIG_PATH)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError as _exc:
                log.warning('suppressed error in server: %s',_exc)
            raise
        _config_cache["key"] = None
        _config_cache["data"] = None
    if os.path.isdir(routines.root):
        for fname in os.listdir(routines.root):
            if fname.endswith(".json") \
                    and fname not in routine_files:
                try:
                    os.unlink(os.path.join(routines.root, fname))
                except OSError as _exc:
                    log.warning('suppressed error in server: %s',_exc)
    for fname, blob in routine_files.items():
        with open(os.path.join(routines.root, fname), "wb") as fh:
            fh.write(blob)
    templates.replace_all(prev_templates)


def _validate_imported_config(raw):
    if not isinstance(raw,dict): raise HTTPException(400,"backup config is damaged")
    allowed=set(DEFAULT_CONFIG)|{"providers","custom_providers"}
    cfg=copy.deepcopy(DEFAULT_CONFIG)
    for key,value in raw.items():
        if key in allowed: cfg[key]=copy.deepcopy(value)
    cfg["disclosure_consent"]=None; cfg.pop("companion_pin",None); cfg.pop("companion_pin_hash",None)
    if cfg.get("theme") not in THEMES: raise HTTPException(400,"theme must be 'light' or 'dark'")
    if cfg.get("mode") not in ("guide","drive","background"): raise HTTPException(400,"mode is invalid in backup")
    for field in ("autonomy","sounds","hotkey","knowledge","sandbox","voice","catalog","cost_caps","notifications","model_prices"):
        if field in cfg and not isinstance(cfg[field],dict): raise HTTPException(400,f"{field} must be an object in backup")
    for field in ("allow_apps","watch_folders","app_deny_list"):
        if field in cfg and (not isinstance(cfg[field],list) or not all(isinstance(x,str) for x in cfg[field])): raise HTTPException(400,f"{field} must be a list of text in backup")
    caps=cfg.get("cost_caps") or {}
    for field in ("per_run_usd","per_day_usd","per_run_tokens","per_run_calls"):
        v=caps.get(field,0)
        if not isinstance(v,(int,float)) or isinstance(v,bool) or v<0: raise HTTPException(400,f"cost_caps.{field} is invalid in backup")
    providers=cfg.get("providers") or {}
    if not isinstance(providers,dict): raise HTTPException(400,"providers must be an object in backup")
    clean_providers={}
    for pid,stored in providers.items():
        if pid not in PROVIDER_REGISTRY and pid not in SUBSCRIPTION_REGISTRY: continue
        if not isinstance(stored,dict): raise HTTPException(400,"provider settings are damaged in backup")
        entry={}
        for field in ("model","binary_path"):
            if isinstance(stored.get(field),str): entry[field]=stored[field][:500]
        if stored.get("base_url"):
            try: entry["base_url"]=validate_base_url(str(stored["base_url"]),pid)
            except PlanError as exc: raise HTTPException(400,str(exc))
        clean_providers[pid]=entry
    cfg["providers"]=clean_providers
    customs=cfg.get("custom_providers") or []
    if not isinstance(customs,list): raise HTTPException(400,"custom_providers must be a list in backup")
    clean_customs=[]
    for custom in customs:
        if not isinstance(custom,dict): raise HTTPException(400,"custom provider is damaged in backup")
        try: entry=validate_custom_provider({**custom,"api_key":""})
        except ValueError as exc: raise HTTPException(400,str(exc))
        entry.pop("api_key",None)
        if isinstance(custom.get("id"),str): entry["id"]=custom["id"][:100]
        clean_customs.append(entry)
    cfg["custom_providers"]=clean_customs
    # Voice and web-search endpoints get the same URL rule.
    voice_cfg=cfg.get("voice") or {}
    if isinstance(voice_cfg.get("providers"),dict):
        for pid,stored in voice_cfg["providers"].items():
            if isinstance(stored,dict):
                stored.pop("api_key",None); stored.pop("credential",None)
                if stored.get("base_url"):
                    try: stored["base_url"]=validate_base_url(str(stored["base_url"]),pid)
                    except PlanError as exc: raise HTTPException(400,str(exc))
    web=((cfg.get("knowledge") or {}).get("web_search") or {})
    if isinstance(web,dict):
        web.pop("api_key",None); web.pop("credential",None)
        if web.get("endpoint"):
            try: web["endpoint"]=validate_base_url(str(web["endpoint"]),"web search")
            except PlanError as exc: raise HTTPException(400,str(exc))
    if isinstance(cfg.get("sounds"),dict): cfg["sounds"]=sounds.sounds_config(cfg)
    if isinstance(cfg.get("hotkey"),dict):
        try: parse_combo(cfg["hotkey"].get("combo") or "")
        except (ValueError,AttributeError) as exc: raise HTTPException(400,f"hotkey: {exc}")
    try: cfg["autonomy"]=validate_policy(cfg.get("autonomy"))
    except PolicyError as exc: raise HTTPException(400,str(exc))
    return cfg

def _apply_backup(doc):
    """Snapshot current state, then apply the backup.  Returns
    the pre-import snapshot's path.

    The apply is atomic (DD-A2): parse_backup has already
    validated the whole document, and if anything still fails
    mid-apply the pre-apply state is restored from the captured
    bytes, so a bad backup changes nothing."""
    routines, templates = _backup_stores()
    state = _capture_apply_state(routines, templates)
    backup_dir = os.path.join(DATA_DIR, "backups")
    os.makedirs(backup_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    pre_path = os.path.join(backup_dir, f"pre-import-{stamp}.json")
    with open(pre_path, "w") as fh:
        json.dump(_current_backup_doc(), fh, indent=2)
    try:
        new_config=_validate_imported_config(doc["config"])
        # Import clears secrets: delete stored credentials so a
        # re-entered key cannot be paired with a planted endpoint
        # by leftover state, and the PIN hash does not carry over.
        try:
            store=_credential_store()
            for slot,name in _secret_slots(load_config()):
                try: store.delete(slot.get("credential") or name)
                except Exception as exc: log.warning("credential clear on import failed: %s",exc)
        except Exception as exc: log.warning("credential store unavailable on import: %s",exc)
        save_config(new_config)
        # A backup never carries the PIN, so paired phones are
        # disconnected rather than left holding a session for a
        # PIN that no longer exists.
        _clear_companion_sessions()
        # Routines: replace the set with the backup's definitions.
        for existing in routines.list():
            routines.delete(existing["name"])
        for routine in doc["routines"]:
            routines.save(routine["name"], routine["goal"],
                          planner_mode=routine.get("planner_mode")
                          or "",
                          schedule=routine.get("schedule"),
                          trigger=routine.get("trigger"),
                          goal_template=routine.get("goal_template"),
                          params=routine.get("params") or [])
        templates.replace_all(doc["templates"])
    except Exception:
        try:
            _rollback_apply(state, routines, templates)
        except Exception:
            logging.getLogger(__name__).exception(
                "backup apply failed AND its rollback failed; the "
                "pre-import snapshot at %s holds the prior setup",
                pre_path)
        raise
    return pre_path


@app.get("/api/backup/export")
def backup_export():
    doc = _current_backup_doc()
    return JSONResponse(
        doc, headers={"Content-Disposition":
                      'attachment; filename="deskdora-backup.json"'})


class BackupPathRequest(BaseModel):
    path: str | None = None
    confirm: bool = False


@app.post("/api/backup/preview")
def backup_preview(req: BackupPathRequest):
    return preview_backup(_read_backup_file(req.path))


@app.post("/api/backup/import")
def backup_import(req: BackupPathRequest):
    if not req.confirm:
        raise HTTPException(
            400, "Import needs the confirmation step - preview "
                 "the backup and confirm before applying it.")
    doc = _read_backup_file(req.path)
    pre_path = _apply_backup(doc)
    return {"ok": True, "pre_import_backup": pre_path,
            "preview": preview_backup(doc)}


@app.post("/api/backup/restore-preimport")
def backup_restore_preimport(confirm: bool = False):
    # Restoring replaces the whole live setup: destructive, so
    # it takes the same explicit confirmation as the other S5
    # endpoints (DD-A3, residual wave 3 S5 scope).
    _require_confirmed(confirm)
    backup_dir = os.path.join(DATA_DIR, "backups")
    try:
        candidates = sorted(
            f for f in os.listdir(backup_dir)
            if f.startswith("pre-import-")
            and f.endswith(".json"))
    except FileNotFoundError:
        candidates = []
    if not candidates:
        raise HTTPException(
            400, "There is no pre-import backup to restore yet.")
    doc = _read_backup_file(
        os.path.join(backup_dir, candidates[-1]))
    pre_path = _apply_backup(doc)
    return {"ok": True, "restored": candidates[-1],
            "pre_import_backup": pre_path}


@app.post("/api/planner/validate")
def planner_validate(req: PlannerValidateRequest | None = None):
    """Re-run pre-run planner validation and mirror the verdict
    into state: a definitive problem (re)raises the error page, a
    pass clears it.  Validates the configured planner unless the
    caller names the mode the failed run used (a per-run planner
    override).  Changes nothing else - validation is read-only,
    and the fixes themselves go through the provider endpoints."""
    cfg = load_config()
    mode = (req.planner if req else None) or cfg["planner"]
    problem = validation.validate_planner(mode, cfg)
    with MANAGER.lock:
        if problem is not None:
            MANAGER.state["planner_error"] = {
                **problem, "planner": mode,
                "goal": MANAGER.state.get("goal", "")}
        else:
            MANAGER.state["planner_error"] = None
        current = MANAGER.state["planner_error"]
    return {"ok": problem is None, "planner_error": current}


# ---------------------------------------------------------------------------
# AI providers (v3.1): registry presets + user-defined custom providers.
# Keys live only in the local config file; every response masks them.
# ---------------------------------------------------------------------------

class ProviderSaveRequest(BaseModel):
    api_key: str | None = None
    model: str | None = None
    base_url: str | None = None
    binary_path: str | None = None


class CustomProviderRequest(BaseModel):
    name: str | None = None
    protocol: str | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None


def _custom_public(custom):
    key = custom.get("api_key") or ""
    return {"id": custom["id"], "name": custom["name"],
            "protocol": custom["protocol"],
            "base_url": custom["base_url"], "model": custom["model"],
            "has_key": bool(key), "key_last4": key[-4:] if key else ""}


def _resolve_planner_for(pid, cfg):
    if pid in SUBSCRIPTION_REGISTRY:
        return make_provider_planner(
            pid, (cfg.get("providers") or {}).get(pid, {}))
    if pid in PROVIDER_REGISTRY:
        return make_provider_planner(
            pid, (cfg.get("providers") or {}).get(pid, {}),
            customs=cfg.get("custom_providers"))
    if any(c.get("id") == pid for c in cfg.get("custom_providers") or []):
        return make_provider_planner(pid, {},
                                     customs=cfg.get("custom_providers"))
    raise HTTPException(404, "unknown provider")


@app.get("/api/providers")
def providers_get(request: Request):
    cfg = load_config()
    registry = [{"id": pid,
                 **{k: v for k, v in spec.items() if k != "env_base"}}
                for pid, spec in PROVIDER_REGISTRY.items()]
    registry += [{"id": pid, **spec}
                 for pid, spec in SUBSCRIPTION_REGISTRY.items()]
    if getattr(request.state, "auth_kind", "none") in (
            "companion", "session"):
        # The companion only needs to know which planners are
        # local and which are cloud; provider state, base URLs
        # and custom providers stay on the desktop.
        return {"registry": [
                    {"id": r["id"], "label": r.get("label", r["id"]),
                     "local": bool(r.get("local"))}
                    for r in registry],
                "state": {}, "customs": [],
                "planner": cfg.get("planner", "auto")}
    return {"registry": registry, "state": provider_state(cfg),
            "customs": [_custom_public(c)
                        for c in cfg.get("custom_providers") or []],
            "planner": cfg.get("planner", "auto")}


@app.post("/api/providers/{pid}")
def providers_save(pid: str, req: ProviderSaveRequest):
    if pid in SUBSCRIPTION_REGISTRY:
        # Plan providers have no API key and no base URL; only an
        # optional model override and CLI path are stored.
        cfg = load_config()
        providers = dict(cfg.get("providers") or {})
        stored = dict(providers.get(pid) or {})
        stored.pop("api_key", None)
        stored.pop("base_url", None)
        if req.model is not None:
            if req.model.strip():
                stored["model"] = req.model.strip()
            else:
                stored.pop("model", None)
        if req.binary_path is not None:
            if req.binary_path.strip():
                stored["binary_path"] = req.binary_path.strip()
            else:
                stored.pop("binary_path", None)
        providers[pid] = stored
        cfg["providers"] = providers
        save_config(cfg)
        _subscription_cache.update(ts=0.0, value=None)
        return {"provider": pid, **provider_state(cfg)[pid]}
    if pid not in PROVIDER_REGISTRY:
        raise HTTPException(404, "unknown provider")
    cfg = load_config()
    providers = dict(cfg.get("providers") or {})
    stored = dict(providers.get(pid) or {})
    if req.api_key is not None:
        if req.api_key.strip():
            stored["api_key"] = req.api_key.strip()
        else:
            stored.pop("api_key",None); stored.pop("credential",None); stored["has_key"]=False; stored["key_last4"]=""
    if req.model is not None:
        if req.model.strip():
            stored["model"] = req.model.strip()
        else:
            stored.pop("model", None)
    if req.base_url is not None:
        base = req.base_url.strip().rstrip("/")
        if base:
            try: base=validate_base_url(base,pid)
            except PlanError as exc: raise HTTPException(400,str(exc))
            stored["base_url"]=base
        else:
            stored.pop("base_url", None)
    providers[pid] = stored
    cfg["providers"] = providers
    save_config(cfg)
    return {"provider": pid, **provider_state(cfg)[pid]}


@app.post("/api/providers/{pid}/test")
def providers_test(pid: str):
    cfg = load_config()
    if pid in PROVIDER_REGISTRY \
            and PROVIDER_REGISTRY[pid]["protocol"] == "ollama":
        stored = (cfg.get("providers") or {}).get("ollama") or {}
        planner = OllamaPlanner(
            model=stored.get("model") or cfg["model"])
        ok = planner.available()
        return {"ok": ok,
                "detail": f"Ollama {'reachable' if ok else 'not reachable'}"
                          f" with model {planner.model}"}
    planner = _resolve_planner_for(pid, cfg)
    ok, detail = planner.test_connection()
    return {"ok": ok, "detail": detail}


@app.post("/api/providers/{pid}/models")
def providers_models(pid: str):
    cfg = load_config()
    planner = _resolve_planner_for(pid, cfg)
    fetch = getattr(planner, "fetch_models", None)
    if fetch is None:
        return {"provider": pid, "models": None}
    try:
        models = fetch()
    except PlanError as exc:
        raise HTTPException(400, str(exc))
    return {"provider": pid, "models": models}



# ---------------------------------------------------------------------------
# Modes, guide drawings, disclosure, compact surface, subscriptions,
# catalog, voice settings and history copy-log.
# ---------------------------------------------------------------------------

class ModeRequest(BaseModel):
    mode: str
    bound_app: str | None = None


class GuideCommandRequest(BaseModel):
    command: dict


class HoverRequest(BaseModel):
    hovering: bool


@app.get("/api/disclosure")
def disclosure_get(planner: str | None = None):
    cfg = load_config()
    gate = disclosure_gate(cfg, planner)
    return {**gate, "consent": cfg.get("disclosure_consent")}


@app.post("/api/disclosure/accept")
def disclosure_accept():
    cfg = load_config()
    recipient = recipient_for_config(cfg)
    cfg["disclosure_consent"] = disclosure_mod.consent_record(
        recipient)
    save_config(cfg)
    return {"ok": True, **disclosure_gate(cfg),
            "consent": cfg["disclosure_consent"]}


@app.post("/api/disclosure/withdraw")
def disclosure_withdraw():
    cfg = load_config()
    cfg["disclosure_consent"] = {
        "disclosure_version": disclosure_mod.DISCLOSURE_VERSION,
        "accepted": False, "withdrawn": True,
        "accepted_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    save_config(cfg)
    return {"ok": True, **disclosure_gate(cfg)}


@app.post("/api/mode")
def mode_set(req: ModeRequest):
    mode = str(req.mode or "").lower()
    if mode not in ("guide", "drive", "background"):
        raise HTTPException(
            400, "mode must be guide, drive or background")
    cfg = load_config()
    bound = req.bound_app if req.bound_app is not None else \
        cfg.get("bound_app", "")
    if mode == "background" and not str(bound or "").strip():
        raise HTTPException(
            400, "background mode acts in one chosen app; "
                 "pick the app first")
    cfg["mode"] = mode
    cfg["bound_app"] = str(bound or "").strip()[:120]
    save_config(cfg)
    return {"ok": True, "mode": mode, "bound_app": cfg["bound_app"]}


@app.get("/api/guide")
def guide_get():
    return {"board": MANAGER.guide_board.render_spec()}


@app.post("/api/guide/draw")
def guide_draw(req: GuideCommandRequest):
    try:
        result = MANAGER.guide_board.apply(req.command)
    except GuideError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "result": result,
            "board": MANAGER.guide_board.render_spec()}


@app.post("/api/guide/clear")
def guide_clear():
    removed = MANAGER.guide_board.clear()
    return {"ok": True, "removed": removed,
            "board": MANAGER.guide_board.render_spec()}


@app.post("/api/guide/pause")
def guide_pause(req: HoverRequest):
    MANAGER.guide_board.set_paused(req.hovering)
    return {"ok": True, "paused": MANAGER.guide_board.paused,
            "board": MANAGER.guide_board.render_spec()}


@app.post("/api/guide/answer/{card_id}/dismiss")
def guide_answer_dismiss(card_id: str):
    removed = MANAGER.guide_board.erase(drawing_id=card_id)
    return {"ok": bool(removed),
            "board": MANAGER.guide_board.render_spec()}


@app.post("/api/escape")
def escape_press():
    """Esc in the app window: first press dismisses transient
    drawings and answer cards, second press inside the window
    stops the run and releases held input."""
    agent = MANAGER.agent
    if agent is not None and MANAGER.state.get("running"):
        return {"ok": True, **agent.press_escape()}
    from .modes import StopController
    controller = getattr(MANAGER, "_stop_controller", None)
    if controller is None:
        controller = MANAGER._stop_controller = StopController()
    outcome = controller.press_escape()
    if outcome["action"] == "stop_all":
        MANAGER.guide_board.clear()
        MANAGER.trip_kill()
    else:
        MANAGER.guide_board.clear(only_transient=True)
    return {"ok": True, **outcome,
            "board": MANAGER.guide_board.render_spec()}


@app.post("/api/takeover/resume")
def takeover_resume():
    agent = MANAGER.agent
    if agent is None:
        return {"ok": True, "paused": False}
    return {"ok": True, **agent.resume_takeover()}


@app.post("/api/confirmations/{cid}/hover")
def confirmation_hover(cid: str, req: HoverRequest):
    return MANAGER.confirmation_hover(cid, req.hovering)


@app.get("/api/compact")
def compact_get():
    cfg = load_config()
    gate = disclosure_gate(cfg)
    recent = [{"title": t["title"], "status": t["status"]}
              for t in MANAGER.tasks[-5:]][::-1]
    status_payload = {
        "state": MANAGER.state,
        "progress": MANAGER.progress_payload(),
        "pending_confirmation": bool(MANAGER.pending)}
    return compact_surface(
        status=status_payload, recent_tasks=recent,
        mode=cfg.get("mode", "drive"),
        recipient=gate["recipient"], platform=_platform_name())


_subscription_cache = {"ts": 0.0, "value": None}


@app.get("/api/subscriptions")
def subscriptions_get(refresh: bool = False):
    """Sign-in cards for the plan providers. Cached briefly: the
    check asks each CLI, and Settings polls."""
    now = time.time()
    if not refresh and _subscription_cache["value"] is not None \
            and now - _subscription_cache["ts"] < 30:
        return {"providers": _subscription_cache["value"]}
    from .subscription import subscription_status
    cfg = load_config()
    stored = cfg.get("providers") or {}
    out = []
    for entry in subscription_status():
        pid = entry["provider"]
        entry = {**entry,
                 "model": (stored.get(pid) or {}).get("model", ""),
                 "binary_path": (stored.get(pid) or {}).get(
                     "binary_path", ""),
                 "sign_in_hint": SUBSCRIPTION_REGISTRY[pid][
                     "sign_in_hint"],
                 "recipient": SUBSCRIPTION_REGISTRY[pid][
                     "recipient"]}
        out.append(entry)
    _subscription_cache.update(ts=now, value=out)
    return {"providers": out}


@app.post("/api/catalog/{pid}")
def catalog_refresh(pid: str, refresh: bool = True,
                    vision: bool | None = None,
                    tools: bool | None = None,
                    tested_only: bool = False, q: str = ""):
    """Fetch provider models (a side effect: it calls the
    provider with the stored key), so it is a POST.  The GET
    below stays for cached/curated reads and refuses cross-site
    browser origins in the guard."""
    return catalog_get(pid, refresh=refresh, vision=vision,
                       tools=tools, tested_only=tested_only, q=q)


@app.get("/api/catalog/{pid}")
def catalog_get(pid: str, refresh: bool = False,
                vision: bool | None = None,
                tools: bool | None = None,
                tested_only: bool = False, q: str = ""):
    cfg = load_config()
    if pid in SUBSCRIPTION_REGISTRY:
        return {"provider": pid, "models": [], "source": "plan",
                "fetched_at": None, "error": None,
                "note": "The signed-in CLI picks its model; "
                        "type a model name in Settings to "
                        "override it."}
    if pid not in PROVIDER_REGISTRY:
        raise HTTPException(404, "unknown provider")
    from .catalog import ModelCatalog, filter_models
    stored = (cfg.get("providers") or {}).get(pid) or {}
    catalog = ModelCatalog(DATA_DIR)
    result = catalog.models(
        pid, api_key=stored.get("api_key", ""),
        base_url=stored.get("base_url", ""), refresh=refresh)
    result["models"] = filter_models(
        result["models"], vision=vision, tools=tools,
        tested_only=tested_only, query=q)
    result["provider"] = pid
    return result


class VoiceSettingsRequest(BaseModel):
    stt_provider: str | None = None
    language: str | None = None
    microphone: str | None = None
    tts_voice: str | None = None
    tts_rate: float | None = None
    push_to_talk: str | None = None
    provider: str | None = None
    api_key: str | None = None
    model: str | None = None
    base_url: str | None = None


@app.get("/api/voice/settings")
def voice_settings_get():
    cfg = load_config()
    voice_cfg = cfg.get("voice") or {}
    status = voice.voice_providers_status(
        voice_cfg.get("providers") or {})
    spoken = voice.spoken_reply_settings(
        voice=voice_cfg.get("tts_voice", ""),
        rate=voice_cfg.get("tts_rate", 1.0))
    return {"settings": public_config(cfg).get("voice") or {},
            "status": status, "spoken_reply": spoken}


@app.post("/api/voice/settings")
def voice_settings_save(req: VoiceSettingsRequest):
    cfg = load_config()
    voice_cfg = dict(cfg.get("voice") or {})
    providers = dict(voice_cfg.get("providers") or {})
    if req.stt_provider is not None:
        provider = req.stt_provider.strip().lower()
        if provider not in ("local", "") and provider not in \
                voice.STT_PROVIDERS:
            raise HTTPException(
                400, f"unknown speech-to-text provider: {provider}")
        voice_cfg["stt_provider"] = provider or "local"
    if req.language is not None:
        try:
            voice_cfg["language"] = voice.validate_language(
                req.language)
        except voice.VoiceError as exc:
            raise HTTPException(400, str(exc))
    if req.microphone is not None:
        voice_cfg["microphone"] = req.microphone.strip()[:120]
    if req.tts_voice is not None:
        voice_cfg["tts_voice"] = req.tts_voice.strip()[:120]
    if req.tts_rate is not None:
        if not 0.5 <= req.tts_rate <= 2.0:
            raise HTTPException(
                400, "tts_rate must be 0.5 to 2.0")
        voice_cfg["tts_rate"] = req.tts_rate
    if req.push_to_talk is not None:
        combo = req.push_to_talk.strip()
        if combo:
            try:
                parse_combo(combo)
            except ValueError as exc:
                raise HTTPException(400, f"push_to_talk: {exc}")
        voice_cfg["push_to_talk"] = combo
    if req.provider:
        pid = req.provider.strip().lower()
        if pid not in voice.STT_PROVIDERS:
            raise HTTPException(
                400, f"unknown speech-to-text provider: {pid}")
        stored = dict(providers.get(pid) or {})
        if req.api_key is not None and req.api_key.strip():
            stored["api_key"] = req.api_key.strip()
        if req.model is not None:
            stored["model"] = req.model.strip()
        if req.base_url is not None:
            base = req.base_url.strip().rstrip("/")
            if base:
                try: base=validate_base_url(base,pid)
                except PlanError as exc: raise HTTPException(400,str(exc))
            stored["base_url"]=base
        providers[pid] = stored
    voice_cfg["providers"] = providers
    cfg["voice"] = voice_cfg
    save_config(cfg)
    return {"ok": True,
            "settings": public_config(cfg).get("voice") or {}}


@app.get("/api/runs/{run_id}/copy-log")
def run_copy_log(run_id: str):
    """Plain-text log for copying into a bug report: goal, mode,
    steps, risk verdicts and the timing table. Secrets are
    scrubbed and the text is bounded."""
    from .protocol import TimingBreakdown
    from .safety import scrub_secrets
    run_dir = _safe_run_dir(run_id)
    path = os.path.join(run_dir, "log.jsonl")
    if not os.path.isfile(path):
        raise HTTPException(404, "run not found")
    events = read_log(path)
    start_ev = next((e for e in events
                     if e["kind"] == "run_start"), {})
    lines = [
        f"DeskDora run {run_id}",
        f"Goal: {start_ev.get('goal', '')}",
        f"Planner: {planner_display(start_ev.get('planner_mode'))}",
        f"Source: {start_ev.get('source', 'ui')}",
        "",
    ]
    timing = TimingBreakdown()
    for event in events:
        kind = event.get("kind")
        if kind == "plan":
            lines.append(
                f"Plan: {len(event.get('steps') or [])} steps")
        elif kind == "instant_command":
            lines.append("Instant command, no model call")
        elif kind == "step_result":
            mark = "ok" if event.get("ok") else "failed"
            detail = event.get("detail") or event.get("error") or ""
            lines.append(
                f"Step {event.get('index')}: {mark} - {detail}")
        elif kind == "risk":
            risk = event.get("risk") or {}
            lines.append(
                f"Risk step {event.get('index')}: "
                f"{risk.get('level')} ({risk.get('score')}) "
                + "; ".join(risk.get("reasons") or []))
        elif kind == "confirmation":
            lines.append(
                "Confirmation: "
                + ("approved" if event.get("approved")
                   else "denied"))
        elif kind == "timing":
            timing.record(f"step{event.get('index')}",
                          act=event.get("act_ms") or 0)
        elif kind == "run_end":
            lines.append(
                f"Result: {event.get('status')} "
                f"{event.get('answer') or event.get('reason') or ''}")
    lines += ["", "Timing:", timing.format_table()]
    text = scrub_secrets("\n".join(lines))
    if len(text) > 20000:
        text = text[:20000] + "\n[trimmed]"
    return {"id": run_id, "text": text,
            "timing": timing.summary()}


class PullRequest(BaseModel):
    model: str | None = None


def _ollama_planner(cfg):
    stored = (cfg.get("providers") or {}).get("ollama") or {}
    host = stored.get("base_url") \
        or PROVIDER_REGISTRY["ollama"]["base_url"]
    return OllamaPlanner(model=stored.get("model") or cfg["model"],
                         host=host)


@app.get("/api/providers/ollama/installed")
def providers_ollama_installed():
    """The models Ollama has on this machine, live from /api/tags
    (v3.7.2).  reachable=False is a 200, not an error: the picker
    needs to say 'Ollama isn't running' in plain words, which is
    a normal state, not a failure of this endpoint."""
    planner = _ollama_planner(load_config())
    try:
        models = planner.installed_models()
    except PlanError:
        return {"reachable": False, "models": []}
    return {"reachable": True, "models": models}


@app.post("/api/providers/ollama/pull")
def providers_pull_ollama(req: PullRequest):
    """Stream an Ollama model download as NDJSON progress events
    (v3.6, built for the setup wizard's AI step).

    Each line is one Ollama pull event enriched by PullAggregator
    (v3.7.2): Ollama reports bytes per layer, so the raw events
    carry completed_all / total_all / percent for the WHOLE
    model alongside the layer's own numbers - the UI renders the
    aggregates.  A failure - Ollama down, model unknown - arrives
    as a final {"error": ...} event rather than a hung or
    half-dead stream, so the wizard can show it inline and offer
    retry/skip.  Local path only: cloud providers have nothing
    to download."""
    cfg = load_config()
    stored = (cfg.get("providers") or {}).get("ollama") or {}
    model = (req.model or "").strip() \
        or stored.get("model") or cfg["model"]
    planner = _ollama_planner(cfg)
    planner.model = model

    def events():
        agg = PullAggregator()
        try:
            for event in planner.pull():
                yield json.dumps(agg.feed(event)) + "\n"
        except PlanError as exc:
            yield json.dumps({"error": str(exc)}) + "\n"

    return StreamingResponse(events(),
                             media_type="application/x-ndjson")


class ImportCheckRequest(BaseModel):
    path: str | None = None


class ImportRequest(BaseModel):
    path: str | None = None
    name: str | None = None


@app.post("/api/providers/ollama/import/check")
def providers_ollama_import_check(req: ImportCheckRequest):
    """Verify a .gguf file BEFORE importing (v3.7.2): existence,
    extension, GGUF magic, and the header's declared name /
    architecture.  Only the header is read - never the weights."""
    try:
        info = check_model_file(req.path or "")
    except GgufError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, **info,
            "suggested_name": model_name_from_filename(req.path)}


@app.post("/api/providers/ollama/import")
def providers_ollama_import(req: ImportRequest):
    """Import a local .gguf file into Ollama (v3.7.2), streamed
    as NDJSON progress in the same shape as the pull endpoint so
    one UI renderer serves both.  The file is validated first
    (header check); Ollama's create API does the importing -
    DeskDora never loads the model itself."""
    try:
        check_model_file(req.path or "")
        name = validate_model_name(
            req.name or model_name_from_filename(req.path or ""))
    except GgufError as exc:
        raise HTTPException(400, str(exc))
    planner = _ollama_planner(load_config())

    def events():
        agg = PullAggregator()
        try:
            for event in planner.create_from_file(
                    name, (req.path or "").strip()):
                yield json.dumps(agg.feed(event)) + "\n"
        except PlanError as exc:
            yield json.dumps({"error": str(exc)}) + "\n"

    return StreamingResponse(events(),
                             media_type="application/x-ndjson")


@app.post("/api/custom-providers")
def customs_create(req: CustomProviderRequest):
    try:
        cleaned = validate_custom_provider(req.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    slug = re.sub(r"[^a-z0-9]+", "-",
                  cleaned["name"].lower()).strip("-") or "provider"
    cid = f"custom-{slug}-{uuid.uuid4().hex[:4]}"
    cfg = load_config()
    customs = list(cfg.get("custom_providers") or [])
    customs.append({"id": cid, **cleaned})
    cfg["custom_providers"] = customs
    save_config(cfg)
    return _custom_public(customs[-1])


@app.post("/api/custom-providers/{cid}")
def customs_update(cid: str, req: CustomProviderRequest):
    cfg = load_config()
    customs = list(cfg.get("custom_providers") or [])
    for custom in customs:
        if custom.get("id") == cid:
            merged = dict(custom)
            for field in ("name", "protocol", "base_url", "model",
                          "api_key"):
                value = getattr(req, field)
                if value is not None:
                    merged[field] = value
            try:
                cleaned = validate_custom_provider(merged)
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            custom.update(cleaned)
            cfg["custom_providers"] = customs
            save_config(cfg)
            return _custom_public(custom)
    raise HTTPException(404, "unknown custom provider")


@app.delete("/api/custom-providers/{cid}")
def customs_delete(cid: str):
    cfg = load_config()
    before = cfg.get("custom_providers") or []
    customs = [c for c in before if c.get("id") != cid]
    if len(customs) == len(before):
        raise HTTPException(404, "unknown custom provider")
    cfg["custom_providers"] = customs
    if cfg.get("planner") == cid:
        cfg["planner"] = "auto"
    save_config(cfg)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Access (v3.1): DeskDora's own API key + MCP connection info
# ---------------------------------------------------------------------------

@app.get("/api/access")
def access_get():
    return {"api_key": API_KEYS.status(),
            "mcp": {"command": "deskdora-mcp", "transport": "stdio"}}


@app.post("/api/access/key/generate")
def access_generate(confirm: bool = False):
    # Generating rotates the key: the previous key stops working
    # at once, so rotation is destructive and takes the same
    # explicit confirmation as the other S5 endpoints (DD-A3).
    _require_confirmed(confirm)
    key = API_KEYS.generate()
    return {"key": key, **API_KEYS.status()}


@app.post("/api/access/key/revoke")
def access_revoke(confirm: bool = False):
    # Revoking breaks every API/MCP integration until a new key
    # is generated: destructive, confirmation required (DD-A3).
    _require_confirmed(confirm)
    API_KEYS.revoke()
    return {"ok": True, **API_KEYS.status()}


# ---------------------------------------------------------------------------
# Proactive proposals
# ---------------------------------------------------------------------------

@app.get("/api/proposals")
def proposals_list():
    return MANAGER.proposals.list()


@app.post("/api/proposals/{proposal_id}/approve")
def proposals_approve(proposal_id: str):
    result = MANAGER.watcher.approve(proposal_id)
    if result is None:
        raise HTTPException(404, "no such open proposal")
    return result


@app.post("/api/proposals/{proposal_id}/dismiss")
def proposals_dismiss(proposal_id: str):
    proposal = MANAGER.watcher.dismiss(proposal_id)
    if proposal is None:
        raise HTTPException(404, "no such proposal")
    return proposal



# ---------------------------------------------------------------------------
# Gap build D: knowledge, sandbox desktop, benchmark harness,
# MCP client status, demo replay, cost caps, conversations.
# ---------------------------------------------------------------------------

def _knowledge_store():
    cfg = load_config()
    embedding_dir = ((cfg.get("knowledge") or {})
                     .get("embedding_model_dir") or "")
    store = globals().get("_KNOWLEDGE")
    path = os.path.join(DATA_DIR, "knowledge.json")
    if store is None or store.path != path:
        store = KnowledgeStore(path, embedding_model_dir=embedding_dir)
        globals()["_KNOWLEDGE"] = store
    else:
        store.embedding_model_dir = embedding_dir
    return store


def _sandbox():
    cfg = load_config()
    state_dir = os.path.join(DATA_DIR, "sandbox")
    box = globals().get("_SANDBOX")
    if box is None or box.state_dir != state_dir:
        box = SandboxDesktop(state_dir, config=cfg.get("sandbox"))
        globals()["_SANDBOX"] = box
    else:
        fresh = SandboxDesktop(state_dir, config=cfg.get("sandbox"))
        box.screen, box.vnc_enabled, box.vnc_port = \
            fresh.screen, fresh.vnc_enabled, fresh.vnc_port
    return box


def _require_knowledge():
    if not load_config().get("feature_knowledge", True):
        raise HTTPException(403, "Knowledge search is switched off "
                                 "in Settings > Features")


def _require_sandbox():
    if not load_config().get("feature_sandbox", True):
        raise HTTPException(403, "Sandbox desktop is switched off "
                                 "in Settings > Features")


class DocumentRequest(BaseModel):
    path: str = ""
    title: str = ""
    text: str = ""


class EpisodeRequest(BaseModel):
    goal: str
    status: str = "success"
    summary: str = ""
    tags: list = []


class ElementRequest(BaseModel):
    app: str = ""
    role: str = ""
    name: str
    description: str = ""


class WebSearchRequest(BaseModel):
    query: str
    limit: int = 8


class CheckpointRequest(BaseModel):
    name: str


class TakeoverRequest(BaseModel):
    on: bool


class ConversationMetaRequest(BaseModel):
    tags: list | None = None
    pinned: bool | None = None
    archived: bool | None = None


@app.get("/api/knowledge/status")
def knowledge_status():
    _require_knowledge()
    cfg = load_config()
    web = WebSearchTool((cfg.get("knowledge") or {})
                        .get("web_search"))
    return {**_knowledge_store().status(),
            "web_search": web.status()}


@app.get("/api/knowledge/search")
def knowledge_search(q: str = "", limit: int = 8, kinds: str = ""):
    _require_knowledge()
    if not q.strip():
        raise HTTPException(400, "search query is empty")
    wanted = [k.strip() for k in kinds.split(",") if k.strip()] \
        or None
    return _knowledge_store().search(
        q, limit=max(1, min(limit, 30)), kinds=wanted,
        extra_episodes=MANAGER.memory.data.get("episodes") or [])


@app.get("/api/knowledge/answer")
def knowledge_answer(q: str = ""):
    _require_knowledge()
    if not q.strip():
        raise HTTPException(400, "question is empty")
    return _knowledge_store().answer(
        q, extra_episodes=MANAGER.memory.data.get("episodes") or [])


@app.get("/api/knowledge/help")
def knowledge_help(q: str = ""):
    _require_knowledge()
    if not q.strip():
        raise HTTPException(400, "search query is empty")
    return {"query": q,
            "hits": _knowledge_store().search_help(q)}


@app.get("/api/knowledge/documents")
def knowledge_documents():
    _require_knowledge()
    return _knowledge_store().documents()


@app.post("/api/knowledge/documents")
def knowledge_index_document(req: DocumentRequest):
    _require_knowledge()
    store = _knowledge_store()
    try:
        if req.path.strip():
            path = os.path.expanduser(req.path.strip())
            if os.path.isdir(path):
                return store.index_folder(path)
            return store.index_file(path)
        if req.text.strip():
            return store.index_text(req.title or "Pasted text",
                                    req.text)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))
    raise HTTPException(400, "give a file or folder path, or text")


@app.delete("/api/knowledge/documents/{doc_id}")
def knowledge_remove_document(doc_id: str, confirm: bool = False):
    _require_knowledge()
    _require_confirmed(confirm)
    if not _knowledge_store().remove_document(doc_id):
        raise HTTPException(404, "no such indexed document")
    return {"ok": True}


@app.get("/api/knowledge/episodes")
def knowledge_episodes(limit: int = 50):
    _require_knowledge()
    return _knowledge_store().episodes(limit=max(1, min(limit, 200)))


@app.post("/api/knowledge/episodes")
def knowledge_add_episode(req: EpisodeRequest):
    _require_knowledge()
    if not req.goal.strip():
        raise HTTPException(400, "episode goal is empty")
    return _knowledge_store().add_episode(
        req.goal.strip(), req.status, summary=req.summary,
        tags=req.tags)


@app.get("/api/knowledge/narrative")
def knowledge_narrative(days: int = 7):
    _require_knowledge()
    return _knowledge_store().narrative(
        days=max(1, min(days, 365)),
        extra_episodes=MANAGER.memory.data.get("episodes") or [])


@app.get("/api/knowledge/elements")
def knowledge_elements(app: str = "", q: str = ""):
    _require_knowledge()
    return _knowledge_store().elements(app=app, query=q)


@app.post("/api/knowledge/elements")
def knowledge_record_element(req: ElementRequest):
    _require_knowledge()
    try:
        return _knowledge_store().record_element(
            req.app, req.role, req.name, req.description,
            source="user")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/knowledge/web-search")
def knowledge_web_search(req: WebSearchRequest):
    _require_knowledge()
    cfg = load_config()
    tool = WebSearchTool((cfg.get("knowledge") or {})
                         .get("web_search"))
    return tool.search(req.query, limit=req.limit)


@app.get("/api/sandbox/status")
def sandbox_status():
    _require_sandbox()
    return _sandbox().status()


@app.post("/api/sandbox/start")
def sandbox_start(confirm: bool = False):
    _require_sandbox()
    _require_confirmed(confirm)
    try:
        return _sandbox().start()
    except SandboxError as exc:
        raise HTTPException(409, str(exc))


@app.post("/api/sandbox/stop")
def sandbox_stop(confirm: bool = False):
    _require_sandbox()
    _require_confirmed(confirm)
    return _sandbox().stop()


@app.post("/api/sandbox/takeover")
def sandbox_takeover(req: TakeoverRequest):
    _require_sandbox()
    return _sandbox().set_takeover(req.on)


@app.post("/api/sandbox/checkpoints")
def sandbox_checkpoint(req: CheckpointRequest):
    _require_sandbox()
    try:
        return _sandbox().checkpoint(req.name)
    except SandboxError as exc:
        raise HTTPException(409, str(exc))


@app.post("/api/sandbox/checkpoints/{name}/restore")
def sandbox_restore(name: str, confirm: bool = False):
    _require_sandbox()
    _require_confirmed(confirm)
    try:
        return _sandbox().restore(name)
    except SandboxError as exc:
        raise HTTPException(409, str(exc))


@app.delete("/api/sandbox/checkpoints/{name}")
def sandbox_delete_checkpoint(name: str, confirm: bool = False):
    _require_sandbox()
    _require_confirmed(confirm)
    try:
        return _sandbox().delete_checkpoint(name)
    except SandboxError as exc:
        raise HTTPException(404, str(exc))


@app.get("/api/benchmark/harness")
def benchmark_harness():
    from . import benchmark as bench
    return {"spec_version": bench.SPEC_VERSION,
            "desktop_tasks": bench.benchmark_specs(),
            "fixture_tasks": bench.fixture_tasks()}


@app.post("/api/benchmark/fixture-run")
def benchmark_fixture_run(confirm: bool = False):
    """Run the local fixture tasks in a throwaway folder under
    the data directory and score every check.  This exercises
    the harness, not the desktop agent, and says so."""
    _require_confirmed(confirm)
    from . import benchmark as bench
    work_root = os.path.join(DATA_DIR, "benchmark-fixtures")
    results = bench.run_fixture_tasks(work_root)
    report = bench.write_report(
        results, os.path.join(DATA_DIR, "benchmark"),
        title="DeskDora fixture benchmark report")
    return {"summary": bench.score_results(results),
            "results": results, "report": report,
            "note": "Fixture executor in a throwaway folder. "
                    "Desktop tasks run through deskdora bench."}


@app.get("/api/mcp/client")
def mcp_client_status(request: Request, discover: bool = False):
    """Configured MCP servers DeskDora can call.  Listing never
    connects; discover=true connects to enabled servers and
    lists their tools, with per-server errors kept.  The
    companion may list but never discover (the guard refuses),
    and never sees the config file path."""
    try:
        from .mcp_client import McpClientManager, McpError
    except Exception as exc:
        return {"available": False, "servers": [],
                "error": f"MCP client module unavailable: {exc}"}
    try:
        manager = McpClientManager(
            config_path=os.path.join(DATA_DIR, "mcp-servers.json"))
    except Exception as exc:
        return {"available": True, "servers": [],
                "error": str(exc),
                "config_path": os.path.join(DATA_DIR,
                                            "mcp-servers.json")}
    servers = manager.discover() if discover \
        else manager.list_servers()
    out = {"available": True, "servers": servers,
           "config_path": os.path.join(DATA_DIR,
                                       "mcp-servers.json"),
           "error": ""}
    if getattr(request.state, "auth_kind", "none") in (
            "companion", "session"):
        out.pop("config_path", None)
    return out


@app.post("/api/mcp/client/discover")
def mcp_client_discover(request: Request):
    """Connect to configured MCP servers and list their tools.
    A POST, because it has side effects: the old discover=true
    GET could be fired cross-site by an <img> tag.  Desktop/API
    scope only (not in the companion allow-list)."""
    return mcp_client_status(request, discover=True)


def _replay_for_run(run_id):
    path = os.path.join(_safe_run_dir(run_id), "log.jsonl")
    if not os.path.isfile(path):
        raise HTTPException(404, "run not found")
    events = read_log(path)
    start = next((e for e in events
                  if e.get("kind") == "run_start"), {})
    out = {"run_id": run_id, "goal": start.get("goal", ""),
           "replayable": False, "steps": [], "variables": [],
           "error": ""}
    try:
        from .demo import (DemoError, compile_script,
                           demonstration_from_events)
        script = compile_script(demonstration_from_events(events))
    except Exception as exc:
        out["error"] = str(exc)
        return out
    out["replayable"] = True
    out["variables"] = script.get("variables") or []
    out["model_calls"] = script.get("model_calls", 0)
    out["script_sha256"] = script.get("script_sha256", "")
    out["steps"] = [{
        "index": i,
        "action": (s.get("step") or {}).get("action", ""),
        "description": describe_step(s.get("step") or {}),
        "category": s.get("category", ""),
        "requires_confirmation": bool(
            s.get("requires_confirmation")),
        "checks": s.get("checks") or [],
    } for i, s in enumerate(script.get("steps") or [])]
    out["note"] = ("Replay runs as a normal task with the same "
                   "confirmations. Nothing runs from this view "
                   "without a person starting it.")
    return out


@app.get("/api/demo/replays")
def demo_replays(limit: int = 50):
    runs = list_runs(RUNS_DIR, include_events=False,
                     limit=max(1, min(limit, 200)))
    return [{"run_id": r["id"], "goal": r.get("goal", ""),
             "status": r.get("status", "")} for r in runs]


@app.get("/api/demo/replays/{run_id}")
def demo_replay_detail(run_id: str):
    return _replay_for_run(run_id)


def _today_cost_usd():
    today=time.strftime("%Y%m%d"); day=0.0; usage={"calls":0,"tokens":0,"cost_usd":0.0,"source":"budget events in run logs"}
    for run in list_runs(RUNS_DIR,include_events=True,limit=500):
        totals={}
        for ev in run.get("events") or []:
            if ev.get("kind")=="budget": totals=ev.get("totals") or totals
        if not totals: continue
        usage["calls"]+=int(totals.get("calls") or 0); usage["tokens"]+=int(totals.get("tokens") or 0)
        cost=float(totals.get("cost_usd") or 0.0); usage["cost_usd"]=round(usage["cost_usd"]+cost,6)
        if run["id"].startswith(today): day+=cost
    return round(day,6),usage

def _build_budget(cfg):
    from .planning import TokenBudget
    caps=cfg.get("cost_caps") if isinstance(cfg.get("cost_caps"),dict) else {}
    def num(field):
        v=caps.get(field) or 0
        return float(v) if isinstance(v,(int,float)) and not isinstance(v,bool) and v>0 else None
    prices=cfg.get("model_prices") if isinstance(cfg.get("model_prices"),dict) else {}
    clean={}
    for model,price in prices.items():
        if isinstance(price,dict):
            try: clean[str(model)]={"input_per_1k":float(price.get("input_per_1k") or 0),"output_per_1k":float(price.get("output_per_1k") or 0)}
            except (TypeError,ValueError): log.warning("ignoring bad model price for %s",model)
    today,_=_today_cost_usd()
    return TokenBudget(max_tokens=int(num("per_run_tokens")) if num("per_run_tokens") else None,
        max_cost_usd=num("per_run_usd"),max_calls=int(num("per_run_calls")) if num("per_run_calls") else None,
        prices=clean,max_day_cost_usd=num("per_day_usd"),prior_day_cost_usd=today)

def _cost_caps_status():
    cfg=load_config(); caps=dict(cfg.get("cost_caps") or {})
    day_cost,usage=_today_cost_usd()
    try:
        budget=_build_budget(cfg); snapshot=budget.snapshot()["caps"]
        note="Caps are enforced by the planning budget before a paid call that would cross them. A USD cap with no known model price refuses the paid call."
    except Exception as exc:
        snapshot={}; note=f"Planning budget unavailable: {exc}"; log.warning(note)
    return {"caps":caps,"enforced_caps":snapshot,"usage":usage,"today_cost_usd":day_cost,"note":note}

@app.get("/api/cost-caps")
def cost_caps_get():
    return _cost_caps_status()


@app.post("/api/cost-caps")
def cost_caps_post(caps: dict):
    merged = load_config()
    current = dict(merged.get("cost_caps") or {})
    for field in ("per_run_usd", "per_day_usd",
                  "per_run_tokens", "per_run_calls"):
        if field in caps:
            value = caps[field]
            if not isinstance(value, (int, float)) \
                    or isinstance(value, bool) or value < 0:
                raise HTTPException(
                    400, f"{field} must be a number of zero "
                         "or more")
            current[field] = value
    merged["cost_caps"] = current
    save_config(merged)
    return _cost_caps_status()


# Conversations: runs with tags, pin and archive state.  The meta
# lives beside the runs, never inside a run log, so history stays
# an untouched record.
class ConversationStore:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self.data = {}
        try:
            with open(path) as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                self.data = raw
        except (OSError, ValueError) as _exc:
            log.warning('suppressed error in server: %s',_exc)

    def meta(self, run_id):
        entry = self.data.get(run_id) or {}
        return {"tags": list(entry.get("tags") or []),
                "pinned": bool(entry.get("pinned")),
                "archived": bool(entry.get("archived"))}

    def set_meta(self, run_id, tags=None, pinned=None,
                 archived=None):
        with self._lock:
            entry = self.meta(run_id)
            if tags is not None:
                clean = []
                for tag in tags:
                    tag = re.sub(r"\s+", " ",
                                 str(tag)).strip()[:40]
                    if tag and tag not in clean:
                        clean.append(tag)
                entry["tags"] = clean[:12]
            if pinned is not None:
                entry["pinned"] = bool(pinned)
            if archived is not None:
                entry["archived"] = bool(archived)
            self.data[run_id] = entry
            os.makedirs(os.path.dirname(self.path) or ".",
                        exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(self.data, fh, indent=1)
            os.replace(tmp, self.path)
            return entry


def _conversations():
    path = os.path.join(DATA_DIR, "conversations.json")
    store = globals().get("_CONVERSATIONS")
    if store is None or store.path != path:
        store = ConversationStore(path)
        globals()["_CONVERSATIONS"] = store
    return store


def _conversation_rows(limit=200, include_archived=True, tag=""):
    store = _conversations()
    rows = []
    for run in list_runs(RUNS_DIR, include_events=False,
                         limit=max(1, min(limit, 1000))):
        meta = store.meta(run["id"])
        if meta["archived"] and not include_archived:
            continue
        if tag and tag not in meta["tags"]:
            continue
        rows.append({k: run.get(k) for k in
                     ("id", "goal", "planner_mode", "source",
                      "status", "answer", "event_count")}
                    | meta
                    | {"planner_display": planner_display(
                        run.get("planner_mode"))})
    rows.sort(key=lambda r: (not r["pinned"],))
    return rows


@app.get("/api/conversations")
def conversations_list(limit: int = 200,
                       include_archived: bool = True,
                       tag: str = ""):
    return _conversation_rows(limit, include_archived, tag)


@app.post("/api/conversations/{run_id}/meta")
def conversation_meta(run_id: str, req: ConversationMetaRequest):
    run_dir = _safe_run_dir(run_id)
    if not os.path.isdir(run_dir):
        raise HTTPException(404, "run not found")
    meta = _conversations().set_meta(
        os.path.basename(run_dir), tags=req.tags,
        pinned=req.pinned, archived=req.archived)
    return {"id": os.path.basename(run_dir), **meta}


def render_transcript(events, fmt="md", run_id=""):
    start = next((e for e in events
                  if e.get("kind") == "run_start"), {})
    end = next((e for e in reversed(events)
                if e.get("kind") == "run_end"), {})
    if fmt == "json":
        return json.dumps(scrub_for_log(
            {"run_id": run_id, "goal": start.get("goal", ""),
             "planner_mode": start.get("planner_mode", ""),
             "status": end.get("status", ""),
             "events": events}), indent=2, default=str)
    lines = []
    if fmt == "md":
        lines += [f"# DeskDora transcript {run_id}", "",
                  f"Goal: {start.get('goal', '')}",
                  f"Planner: {start.get('planner_mode', '')}",
                  f"Status: {end.get('status', 'unknown')}", ""]
    else:
        lines += [f"DeskDora transcript {run_id}",
                  f"Goal: {start.get('goal', '')}",
                  f"Planner: {start.get('planner_mode', '')}",
                  f"Status: {end.get('status', 'unknown')}", ""]
    for ev in events:
        kind = ev.get("kind") or ""
        if kind == "plan":
            lines.append(
                f"Plan: {len(ev.get('steps') or [])} steps")
            for i, step in enumerate(ev.get("steps") or [], 1):
                lines.append(f"  {i}. {describe_step(step)}")
        elif kind == "step_result":
            state = "done" if ev.get("ok") else "failed"
            detail = ev.get("detail") or ev.get("error") or ""
            lines.append(
                f"Step {(ev.get('index') or 0) + 1}: {state}"
                + (f" - {detail}" if detail else ""))
        elif kind == "confirmation":
            verdict = "approved" if ev.get("approved") else "denied"
            lines.append(f"Confirmation: {verdict}")
        elif kind == "run_end":
            tail = ev.get("answer") or ev.get("reason") or ""
            lines.append(
                f"Result: {ev.get('status', '')}"
                + (f" - {tail}" if tail else ""))
    return scrub_secrets("\n".join(lines)) + "\n"


@app.get("/api/conversations/{run_id}/transcript")
def conversation_transcript(run_id: str, format: str = "md"):
    fmt = (format or "md").lower()
    if fmt not in ("md", "txt", "json"):
        raise HTTPException(400, "format must be md, txt or json")
    run_dir = _safe_run_dir(run_id)
    path = os.path.join(run_dir, "log.jsonl")
    if not os.path.isfile(path):
        raise HTTPException(404, "run not found")
    name = os.path.basename(run_dir)
    body = render_transcript(read_log(path), fmt, name)
    media = {"md": "text/markdown", "txt": "text/plain",
             "json": "application/json"}[fmt]
    from fastapi.responses import Response
    return Response(
        body, media_type=media,
        headers={"Content-Disposition":
                 f'attachment; filename="{name}-transcript.{fmt}"'})


if os.path.isdir(STATIC_DIR):
    app.mount("/",StaticFiles(directory=STATIC_DIR,html=True),name="static")
else:
    log.warning("static UI directory missing at %s; API only",STATIC_DIR)


def _watcher_tick():
    cfg = load_config()
    MANAGER.watcher.policy = AutonomyPolicy(cfg.get("autonomy"))
    # Features panel: proposals off = the watcher does not scan at
    # all.  Existing proposals stay listed; no new ones are raised.
    if cfg.get("proposals_enabled", True):
        MANAGER.watcher.scan(cfg.get("watch_folders") or [])


def _watcher_loop():
    while True:
        try:
            _watcher_tick()
        except Exception:
            # A bad folder must never kill the watcher, but the
            # failure is logged, not swallowed silently (vibe V4).
            logging.getLogger(__name__).exception("watcher tick failed")
        time.sleep(45)


def serve(host=None, port=8765):
    import uvicorn
    os.makedirs(RUNS_DIR, exist_ok=True)
    cfg = load_config()
    # Phone companion on the local network is opt-in in
    # Settings.  When it is on and no explicit host was given
    # (host=None, which is how the launcher and a plain
    # `deskdora serve` arrive), bind the chosen LAN address (or
    # the first private LAN address found) so the installed app
    # actually serves the phone, instead of loopback only.  An
    # explicit host always wins.
    if host is None:
        host = "127.0.0.1"
        if cfg.get("companion_lan_enabled"):
            lan_host, _url = _companion_lan_url(cfg)
            if lan_host:
                host = lan_host
            else:
                logging.getLogger(__name__).warning(
                    "companion LAN access is on but no private "
                    "LAN address was found; serving on %s only",
                    host)
    if host not in ("127.0.0.1", "::1", "localhost"):
        # Cleartext warning, every start: companion traffic is
        # plain HTTP on the local network.
        print(
            "WARNING: DeskDora is serving on " + str(host) +
            " for the phone companion. Traffic on the local "
            "network is not encrypted. Use this only on a "
            "trusted home network, never on shared or public "
            "Wi-Fi, and never forward this port to the internet.",
            flush=True)
        if host in ("0.0.0.0", "::"):
            print(
                "WARNING: binding every interface exposes "
                "DeskDora on public and VPN interfaces too. "
                "Prefer the specific LAN address from Settings "
                "> Phone companion.", flush=True)
        if not pin_is_set(cfg):
            print(
                "WARNING: no companion PIN is set, so the phone "
                "companion stays locked until one is set in "
                "Settings.", flush=True)
    _SERVE_BIND["host"] = host
    _SERVE_BIND["port"] = port
    start_background()
    # proxy_headers=False: forwarded headers must never rewrite
    # the client address the guard trusts.
    uvicorn.run(app, host=host, port=port, log_level="info",
                proxy_headers=False)
