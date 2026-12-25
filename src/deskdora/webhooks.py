"""Webhook triggers, both directions.

Outbound: DeskDora tells another program that something happened
(a run finished, a confirmation is waiting, the kill switch
tripped). Each delivery is signed with HMAC-SHA256 over
"<timestamp>.<body>" so the receiver can check it really came from
this DeskDora and is not a replay of an old delivery.

Inbound: another program asks DeskDora to start a task or trip the
kill switch. The request must carry the same kind of signature
with a secret the user set, inside a short freshness window, under
a per-source rate limit. This module only verifies and returns the
requested action as data; the server wiring executes it through
the normal run path, so mandatory confirmations, the money floor,
the per-app deny list, and the kill switch all still apply. A
webhook can start a task; it can never approve one.

With no inbound secret configured, inbound triggers are off.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import threading
import logging

log = logging.getLogger(__name__)
MIN_SECRET_CHARS = 16

EVENTS = ("run_started", "run_finished", "confirmation_needed", "kill_tripped")
ACTIONS = ("run_task", "kill", "status")
MAX_BODY_BYTES = 65536
FRESHNESS_SECONDS = 300
_LOOPBACK = ("127.0.0.1", "localhost", "::1")


class WebhookError(Exception):
    pass


def sign(secret, body_bytes, timestamp):
    mac = hmac.new(secret.encode(), digestmod=hashlib.sha256)
    mac.update(str(int(timestamp)).encode() + b"." + body_bytes)
    return "sha256=" + mac.hexdigest()


def verify(secret, body_bytes, timestamp, signature, now=None, freshness=FRESHNESS_SECONDS):
    if not secret or not signature:
        return False
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs((now if now is not None else time.time()) - ts) > freshness:
        return False
    expected = sign(secret, body_bytes, ts)
    return hmac.compare_digest(expected, str(signature).strip())


def _check_url(url):
    parts = urllib.parse.urlparse(url or "")
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and parts.hostname in _LOOPBACK:
        return
    raise WebhookError("webhook url must be https, or http on loopback")


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        if req.full_url.startswith("https://") and not newurl.startswith("https://"):
            raise WebhookError("refusing redirect from https to http")
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        old = urllib.parse.urlparse(req.full_url)
        new = urllib.parse.urlparse(newurl)
        if new_req is not None and (old.hostname or "").lower() != (new.hostname or "").lower():
            for h in list(new_req.headers):
                if h.lower() in ("x-deskdora-signature", "authorization", "cookie"):
                    del new_req.headers[h]
        return new_req


def _default_opener():
    return urllib.request.build_opener(_HttpsOnlyRedirects()).open


class RateLimiter:
    """Token bucket per source. Small on purpose: webhook triggers
    are rare events, not a traffic channel."""

    def __init__(self, capacity=10, refill_per_second=0.2, clock=time.monotonic):
        self.capacity = capacity
        self.refill = refill_per_second
        self.clock = clock
        self._buckets = {}
        self._lock = threading.Lock()

    def allow(self, source):
        with self._lock:
            return self._allow_locked(source)

    def _allow_locked(self, source):
        now = self.clock()
        if len(self._buckets) > 10000:
            self._buckets = {k: v for k, v in self._buckets.items() if now - v[1] < 3600}
        tokens, last = self._buckets.get(source, (self.capacity, now))
        tokens = min(self.capacity, tokens + (now - last) * self.refill)
        if tokens < 1:
            self._buckets[source] = (tokens, now)
            return False
        self._buckets[source] = (tokens - 1, now)
        return True


class OutboundWebhooks:
    """Configured targets: [{"url": ..., "secret": ... or
    "secret_env": "NAME", "events": ["run_finished"], "enabled":
    true}]. Disabled unless enabled is true, like everything else
    that talks to the outside."""

    def __init__(self, targets=None, opener=None, sleep=time.sleep, clock=time.time):
        self.targets = []
        for raw in targets or []:
            if not isinstance(raw, dict):
                raise WebhookError("each webhook target must be an object")
            _check_url(str(raw.get("url") or ""))
            events = raw.get("events") or list(EVENTS)
            unknown = [e for e in events if e not in EVENTS]
            if unknown:
                raise WebhookError(f"unknown events: {', '.join(unknown)}")
            self.targets.append(
                {
                    "url": str(raw["url"]),
                    "secret": str(raw.get("secret") or ""),
                    "secret_env": str(raw.get("secret_env") or ""),
                    "events": list(events),
                    "enabled": raw.get("enabled") is True,
                }
            )
        self._opener = opener or _default_opener()
        self._sleep = sleep
        self._clock = clock

    @classmethod
    def from_file(cls, path=None, **kwargs):
        path = path or default_config_path()
        try:
            with open(path) as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return cls([], **kwargs)
        except (OSError, json.JSONDecodeError) as exc:
            raise WebhookError(f"cannot read webhook config: {exc}")
        targets = data.get("targets") if isinstance(data, dict) else None
        if not isinstance(targets, list):
            raise WebhookError("webhook config needs a 'targets' list")
        return cls(targets, **kwargs)

    def _secret_for(self, target):
        if target["secret_env"]:
            return os.environ.get(target["secret_env"], "")
        return target["secret"]

    def deliver(self, event, payload, retries=2, timeout=10.0):
        """Send one event to every enabled target that wants it.
        Returns one result per target; a dead receiver is reported,
        never raised into the run that produced the event."""
        if event not in EVENTS:
            raise WebhookError(f"unknown event {event!r}")
        from .safety import scrub_for_log
        payload = dict(payload or {})
        payload.pop("goal", None)
        payload = scrub_for_log(payload)
        results = []
        for target in self.targets:
            if not target["enabled"] or event not in target["events"]:
                continue
            results.append(self._deliver_one(target, event, payload, retries, timeout))
        return results

    def _deliver_one(self, target, event, payload, retries, timeout):
        from .safety import scrub_for_log
        payload = scrub_for_log(payload or {})
        body = json.dumps({"event": event, "payload": payload},
                          default=str).encode()
        if len(body) > MAX_BODY_BYTES:
            return {
                "url": target["url"],
                "ok": False,
                "status": None,
                "error": "payload too large",
                "attempts": 0,
            }
        secret = self._secret_for(target)
        secret = self._secret_for(target)
        if not secret or len(secret) < MIN_SECRET_CHARS:
            return {
                "url": target["url"],
                "ok": False,
                "status": None,
                "error": "webhook secret is missing or too short; refusing unsigned delivery",
                "attempts": 0,
            }
        delivery_id = uuid.uuid4().hex
        attempts_made = 0
        last_error = ""
        for attempt in range(retries + 1):
            attempts_made = attempt + 1
            timestamp = int(self._clock())
            headers = {
                "Content-Type": "application/json",
                "X-DeskDora-Event": event,
                "X-DeskDora-Timestamp": str(timestamp),
                "X-DeskDora-Delivery": delivery_id,
            }
            headers["X-DeskDora-Signature"] = sign(secret, body, timestamp)
            req = urllib.request.Request(target["url"], data=body, headers=headers, method="POST")
            try:
                with self._opener(req, timeout=timeout) as resp:
                    resp.read(4096)
                    return {
                        "url": target["url"],
                        "ok": True,
                        "status": resp.status,
                        "error": "",
                        "attempts": attempt + 1,
                    }
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code}"
                if exc.code < 500 and exc.code != 429:
                    break
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = str(exc)
            if attempt < retries:
                self._sleep(0.5 * (2**attempt))
        return {
            "url": target["url"],
            "ok": False,
            "status": None,
            "error": last_error,
            "attempts": attempts_made,
        }


def default_config_path():
    data_dir = os.environ.get("DESKDORA_DATA_DIR", os.path.expanduser("~/.local/share/deskdora"))
    return os.path.join(data_dir, "webhooks.json")


def generate_secret():
    return secrets.token_urlsafe(32)


class InboundTrigger:
    """Verify one inbound webhook request and return the action it
    asks for, as data. The caller (server wiring) executes it.

    handle(headers, body_bytes, source) -> (http_status, dict)
    headers keys are matched case-insensitively.
    """

    def __init__(self, secret="", limiter=None, clock=time.time):
        self.secret = secret or ""
        self.limiter = limiter or RateLimiter()
        self._clock = clock
        self._seen_deliveries = {}
        self._lock = threading.Lock()

    @property
    def enabled(self):
        return len(self.secret) >= MIN_SECRET_CHARS

    def handle(self, headers, body_bytes, source="unknown"):
        if not self.enabled:
            return 503, {"error": "inbound webhooks are not configured"}
        if not self.limiter.allow(source):
            return 429, {"error": "rate limited"}
        if len(body_bytes or b"") > MAX_BODY_BYTES:
            return 413, {"error": "body too large"}
        lowered = {str(k).lower(): v for k, v in (headers or {}).items()}
        signature = lowered.get("x-deskdora-signature", "")
        timestamp = lowered.get("x-deskdora-timestamp", "")
        if not verify(self.secret, body_bytes or b"", timestamp, signature, now=self._clock()):
            return 401, {"error": "bad or stale signature"}
        delivery = str(lowered.get("x-deskdora-delivery") or "")
        if not delivery or len(delivery) > 200:
            return 400, {"error": "delivery id is required"}
        with self._lock:
            pass
        if delivery:
            # A signed request is valid for the freshness window;
            # a delivery id makes each one single-use inside it.
            now = self._clock()
            with self._lock:
                self._seen_deliveries = {
                    d: exp for d, exp in self._seen_deliveries.items() if exp > now
                }
                if len(self._seen_deliveries) > 10000:
                    self._seen_deliveries = dict(list(self._seen_deliveries.items())[-5000:])
                if delivery in self._seen_deliveries:
                    return 409, {"error": "delivery already processed"}
                self._seen_deliveries[delivery] = now + FRESHNESS_SECONDS
        try:
            data = json.loads((body_bytes or b"").decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return 400, {"error": "body must be JSON"}
        if not isinstance(data, dict):
            return 400, {"error": "body must be a JSON object"}
        action = str(data.get("action") or "")
        if action not in ACTIONS:
            return 400, {"error": f"action must be one of {', '.join(ACTIONS)}"}
        if action == "run_task":
            goal = str(data.get("goal") or "").strip()
            if not goal:
                return 400, {"error": "goal is required"}
            if len(goal) > 2000:
                return 400, {"error": "goal too long"}
            planner = data.get("planner")
            return 202, {
                "action": "run_task",
                "goal": goal,
                "planner": str(planner) if planner else None,
                "note": "the run still needs the usual confirmations on the desktop",
            }
        return 202, {"action": action}
