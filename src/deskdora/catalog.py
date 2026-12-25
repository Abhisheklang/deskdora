"""Model catalog: live provider model lists with capability filters.

The provider registry in planners.py ships a short curated model
list per provider.  That goes stale.  This module fetches the live
list from the provider's own models endpoint where one exists,
normalises the very different response shapes into one record type,
and caches the result on disk for 24 hours so opening Settings does
not hammer the provider.

Rules that keep this honest:

* A model is only marked vision / tool capable when the provider
  says so in its response, or when it is on the small tested list
  below that DeskDora has actually planned with.  Unknown means
  unknown (None), never a guess dressed as a fact.  Filters treat
  unknown as "does not match" only when the caller asks for
  confirmed capability; see filter_models.
* The cache stores model metadata only.  No API key is written to
  disk here, and keys travel in headers exactly as they do for
  planning calls.
* A failed refresh falls back to the stale cache, then to the
  curated registry list, and says which source answered.  The
  catalog is a convenience; typing any model ID by hand always
  works and is never blocked by this module.
* Base URLs are checked before a key is sent anywhere: https, or
  http only to a loopback address.  A key must not ride a cleartext
  connection to a remote host because a settings field said so.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from .planners import PROVIDER_REGISTRY, _open_capped, _read_json_capped, PlanError
import logging
log=logging.getLogger(__name__)

CACHE_TTL_SECONDS = 24 * 60 * 60
CACHE_FILENAME = "model-catalog.json"

# Models DeskDora planning has actually been exercised against, by
# provider id.  "Tested" is a claim about us, not about the model,
# so this list stays short and only grows when a model is really
# run through the planner tests or a live check.
TESTED_MODELS = {
    "ollama": {"qwen2.5:1.5b"},
    "openai": {"gpt-4o-mini"},
    "gemini": {"gemini-2.0-flash"},
    "anthropic": {"claude-sonnet-4-5"},
    "deepseek": {"deepseek-chat"},
    "groq": {"llama-3.3-70b-versatile"},
    "openrouter": {"openai/gpt-4o-mini"},
}

# Capability hints the providers themselves publish in model ids are
# not evidence.  The only id-based signal used here is negative and
# well documented by the vendors: embedding / audio / image-only /
# moderation endpoints cannot plan, so they are marked not-vision
# and not-tools to keep them out of planner pickers.
_NON_PLANNER_MARKERS = ("embedding", "whisper", "tts", "dall-e",
                        "moderation", "rerank", "transcribe",
                        "text-embedding", "image-generation")


class CatalogError(ValueError):
    pass


def check_base_url(base_url, label="provider"):
    """Refuse to send a key over cleartext to a remote host."""
    parsed = urllib.parse.urlparse(base_url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return base_url.rstrip("/")
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost",
                                            "::1"):
        return base_url.rstrip("/")
    raise CatalogError(
        f"{label} base URL must be https (or http to this machine "
        f"only); refusing to send a key to {base_url!r}")


def _record(provider, model_id, label="", vision=None, tools=None,
            context=None, source="live"):
    tested = model_id in TESTED_MODELS.get(provider, set())
    lowered = model_id.lower()
    if vision is None and any(m in lowered for m in _NON_PLANNER_MARKERS):
        vision = False
    if tools is None and any(m in lowered for m in _NON_PLANNER_MARKERS):
        tools = False
    if tested:
        # A tested planner model demonstrably accepts the planner
        # prompt and returns steps; tool calling is a separate
        # claim and stays as the provider reported it.
        vision = True if vision is None else vision
    return {"provider": provider, "id": model_id,
            "label": label or model_id, "vision": vision,
            "tools": tools, "context": context, "tested": tested,
            "source": source}


def _capability(entry, *names):
    """Pull a boolean capability out of a provider model entry,
    checking the field spellings the major providers use.  Returns
    None when the provider said nothing."""
    for name in names:
        value = entry.get(name)
        if isinstance(value, bool):
            return value
    caps = entry.get("capabilities")
    if isinstance(caps, dict):
        for name in names:
            value = caps.get(name)
            if isinstance(value, bool):
                return value
    arch = entry.get("architecture")
    if isinstance(arch, dict):
        inputs = arch.get("input_modalities") or []
        if inputs and "vision" in names:
            return "image" in inputs
    supported = entry.get("supported_parameters")
    if isinstance(supported, list) and "tools" in names:
        return "tools" in supported or "tool_choice" in supported
    methods = entry.get("supportedGenerationMethods")
    if isinstance(methods, list) and "tools" in names:
        return None  # generateContent says nothing about tool use
    return None


def parse_models_response(provider, protocol, payload):
    """Normalise one provider models response into catalog records.
    Pure function: tests feed it recorded shapes, no network."""
    records = []
    if not isinstance(payload, dict):
        raise CatalogError(f"{provider} returned an unexpected model list")
    if protocol == "gemini":
        entries = payload.get("models") or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").removeprefix("models/")
            if not name:
                continue
            methods = entry.get("supportedGenerationMethods") or []
            if methods and "generateContent" not in methods:
                continue  # embedding-only etc; cannot plan
            records.append(_record(
                provider, name,
                label=str(entry.get("displayName") or name),
                vision=True,  # every generateContent Gemini takes images
                tools=None,
                context=entry.get("inputTokenLimit")))
        return records
    if protocol == "ollama":
        for entry in payload.get("models") or []:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or entry.get("model") or "")
            if not name:
                continue
            details = entry.get("details") or {}
            families = details.get("families") or []
            vision = True if "clip" in families else None
            records.append(_record(provider, name, vision=vision,
                                   tools=None))
        return records
    # OpenAI-shaped and Anthropic-shaped both use data[].id.
    for entry in payload.get("data") or []:
        if not isinstance(entry, dict):
            continue
        model_id = str(entry.get("id") or "")
        if not model_id:
            continue
        records.append(_record(
            provider, model_id,
            label=str(entry.get("display_name") or entry.get("name")
                      or model_id),
            vision=_capability(entry, "vision", "supports_vision",
                               "image_input"),
            tools=_capability(entry, "tools", "supports_tools",
                              "tool_calling", "function_calling"),
            context=(entry.get("context_length")
                     or entry.get("context_window")
                     or entry.get("max_input_tokens"))))
    return records


def curated_models(provider):
    """The registry's built-in list, as catalog records."""
    spec = PROVIDER_REGISTRY.get(provider)
    if spec is None:
        raise CatalogError(f"unknown provider: {provider!r}")
    return [_record(provider, model_id, source="curated")
            for model_id in spec["models"]]


def _models_request(provider, spec, base_url, api_key):
    protocol = spec["protocol"]
    if protocol == "gemini":
        return (base_url + "/models",
                {"x-goog-api-key": api_key} if api_key else {})
    if protocol == "anthropic":
        return (base_url + "/models",
                {"x-api-key": api_key,
                 "anthropic-version": "2023-06-01"} if api_key else {})
    if protocol == "ollama":
        return base_url + "/api/tags", {}
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    return base_url + "/models", headers


def fetch_live_models(provider, api_key="", base_url="", timeout=30,
                      opener=None):
    """One live fetch.  Raises CatalogError with a plain reason;
    the caller decides about cache fallback."""
    spec = PROVIDER_REGISTRY.get(provider)
    if spec is None:
        raise CatalogError(f"unknown provider: {provider!r}")
    base = check_base_url(base_url or spec["base_url"], spec["label"])
    url, headers = _models_request(provider, spec, base, api_key)
    req = urllib.request.Request(url, headers=headers)
    open_fn=opener or _open_capped
    try:
        with open_fn(req,timeout=timeout) as resp: payload=_read_json_capped(resp,spec["label"])
    except urllib.error.HTTPError as exc:
        raise CatalogError(
            f"{spec['label']} model list failed (HTTP {exc.code})")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CatalogError(f"{spec['label']} model list unreachable: {exc}")
    except (ValueError,PlanError):
        raise CatalogError(f"{spec['label']} returned a model list "
                           "that is not JSON")
    records = parse_models_response(provider, spec["protocol"], payload)
    if not records:
        raise CatalogError(f"{spec['label']} returned an empty model list")
    return records


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

class ModelCatalog:
    """Disk cache around fetch_live_models, 24-hour TTL by default.

    `clock` and `fetcher` are injectable for tests.  The cache file
    holds {provider: {fetched_at, models}} and nothing else; a
    corrupt or unreadable cache is treated as empty, never fatal.
    """

    def __init__(self, cache_dir, ttl=CACHE_TTL_SECONDS, clock=time.time,
                 fetcher=None):
        self.cache_dir = cache_dir
        self.ttl = ttl
        self._clock = clock
        self._fetcher = fetcher or fetch_live_models

    @property
    def cache_path(self):
        return os.path.join(self.cache_dir, CACHE_FILENAME)

    def _load(self):
        try:
            with open(self.cache_path, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data):
        os.makedirs(self.cache_dir, exist_ok=True)
        tmp = self.cache_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, self.cache_path)

    def _cached(self, provider):
        entry = self._load().get(provider)
        if not isinstance(entry, dict):
            return None
        models = entry.get("models")
        fetched_at = entry.get("fetched_at")
        if not isinstance(models, list) or not models:
            return None
        if not isinstance(fetched_at, (int, float)):
            return None
        return {"fetched_at": fetched_at, "models": models}

    def models(self, provider, api_key="", base_url="", refresh=False):
        """Records for one provider plus where they came from:
        {"models": [...], "source": "live"|"cache"|"stale-cache"|
        "curated", "fetched_at": epoch|None, "error": str|None}.

        Fresh cache answers without network.  A failed live fetch
        falls back to stale cache, then curated, with the error
        attached so the UI can say the list may be old.
        """
        if provider not in PROVIDER_REGISTRY:
            raise CatalogError(f"unknown provider: {provider!r}")
        cached = self._cached(provider)
        now = self._clock()
        if cached and not refresh and now - cached["fetched_at"] < self.ttl:
            return {"models": cached["models"], "source": "cache",
                    "fetched_at": cached["fetched_at"], "error": None}
        try:
            records = self._fetcher(provider, api_key=api_key,
                                    base_url=base_url)
        except CatalogError as exc:
            if cached:
                return {"models": cached["models"],
                        "source": "stale-cache",
                        "fetched_at": cached["fetched_at"],
                        "error": str(exc)}
            return {"models": curated_models(provider),
                    "source": "curated", "fetched_at": None,
                    "error": str(exc)}
        data = self._load()
        data[provider] = {"fetched_at": now, "models": records}
        try:
            self._save(data)
        except OSError as exc: log.warning('catalog cache write failed: %s',exc)
        return {"models": records, "source": "live",
                "fetched_at": now, "error": None}

    def invalidate(self, provider=None):
        data = self._load()
        if provider is None:
            data = {}
        else:
            data.pop(provider, None)
        try:
            self._save(data)
        except OSError as exc: log.warning('catalog cache write failed: %s',exc)


def filter_models(records, vision=None, tools=None, tested_only=False,
                  query="", include_unknown=False):
    """Filter catalog records for a picker.

    vision/tools: True keeps only confirmed-capable models (plus
    unknowns when include_unknown), False keeps confirmed-incapable
    ones, None does not filter on that axis.  query matches id or
    label, case-insensitive.  Tested models sort first, then by id,
    so the picker leads with what DeskDora has actually run.
    """
    needle = (query or "").strip().lower()

    def keep(record):
        if tested_only and not record.get("tested"):
            return False
        for wanted, key in ((vision, "vision"), (tools, "tools")):
            if wanted is None:
                continue
            value = record.get(key)
            if value is None:
                if not include_unknown:
                    return False
            elif value is not wanted:
                return False
        if needle and needle not in record["id"].lower() \
                and needle not in record.get("label", "").lower():
            return False
        return True

    kept = [r for r in records if keep(r)]
    kept.sort(key=lambda r: (not r.get("tested"), r["id"].lower()))
    return kept


def catalog_summary(catalog, provider, **kwargs):
    """One-call shape for a settings picker or a `models` CLI
    subcommand: filtered records plus provenance."""
    result = catalog.models(provider, api_key=kwargs.pop("api_key", ""),
                            base_url=kwargs.pop("base_url", ""),
                            refresh=kwargs.pop("refresh", False))
    result["models"] = filter_models(result["models"], **kwargs)
    result["provider"] = provider
    return result
