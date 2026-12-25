"""Demonstration recording and deterministic replay.

A finished run, or a demonstration recorded step by step, can be
compiled into a replay script: the same validated steps, with
targets named instead of element indexes, variables marked, and
the confirmation each step needs recomputed from the safety
layer.  Replay then runs with zero model calls.  There is no
planner parameter anywhere in this module, so a replay cannot
quietly phone a model.

Replay keeps every locked rule:

* Destructive and money steps confirm with the user again, every
  replay.  A script that claims a step is safe is ignored; the
  autonomy policy and the classifier decide, and with no gate
  supplied a confirmation step blocks instead of running.
* Denied apps are refused before the step runs.
* Each step can carry read-back checks recorded from the
  demonstration; a failed check stops the replay and the receipt
  says so.
* Writes can go through the exactly-once ledger, keyed by the
  replay id, so a replay that is retried cannot send twice.
* The receipt is signed.  With the cryptography package present
  the signature is Ed25519 with a local key; without it, HMAC
  with a local key.  Either way the key lives on this machine:
  the signature proves the receipt was not altered after the
  fact, not who the user is to a third party, and the receipt
  states which scheme was used.
"""
from __future__ import annotations
import logging

import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import time

from .autonomy import AutonomyPolicy, categorise_step, evaluate
from .planners import validate_plan
from .reflect import (IdempotencyLedger, LedgerConflict, fingerprint,
                      is_write_step, snapshot_observation, verify_step,
                      write_key)
from .safety import (classify_step, is_denied_app, scrub_for_log,
                     scrub_secrets, step_denial_reason)

log=logging.getLogger(__name__)

SCRIPT_VERSION = 1
_VARIABLE = re.compile(r"\{\{([a-zA-Z_][a-zA-Z0-9_]*)\}\}")
# Fields that describe one particular run, not the task: stripped
# at compile time so the script is the task, not the occasion.
_VOLATILE_STEP_KEYS = frozenset({
    "screenshot", "ts", "timestamp", "detail", "approved",
    "confirmation", "recovered",
})


class DemoError(ValueError):
    pass


# ----------------------------------------------------------------------
# Recording
# ----------------------------------------------------------------------

class DemonstrationRecorder:
    """Collect the steps of a run or a human demonstration.

    Only steps recorded as successful compile into a script; a
    failed step stays in the demonstration as evidence and makes
    compilation refuse, rather than silently dropping the part
    that did not work."""

    def __init__(self, goal, source="run"):
        if not str(goal).strip():
            raise DemoError("a demonstration needs a goal")
        self.goal = str(goal)
        self.source = str(source)
        self.started_at = time.time()
        self.steps = []
        self.status = "recording"

    def record_step(self, step, ok=True, detail="", before=None,
                    after=None, confirmed=None):
        denial = step_denial_reason(step) if isinstance(
            step, dict) else "not a step"
        if denial:
            raise DemoError(
                "a demonstration never records a denied step: "
                + denial)
        entry = {
            "step": copy.deepcopy(step),
            "ok": bool(ok),
            "detail": scrub_secrets(str(detail or ""))[:300],
            "confirmed": confirmed,
            "before": snapshot_observation(before)
            if before is not None else None,
            "after": snapshot_observation(after)
            if after is not None else None,
        }
        self.steps.append(entry)
        return entry

    def finish(self, status="success"):
        self.status = str(status)
        return self.to_dict()

    def to_dict(self):
        return {"version": SCRIPT_VERSION, "goal": self.goal,
                "source": self.source, "status": self.status,
                "started_at": self.started_at,
                "finished_at": time.time(),
                "steps": copy.deepcopy(self.steps)}


def demonstration_from_events(events):
    """Build a demonstration from a run's audit events: the last
    plan, the steps that succeeded (skips excluded), and the
    confirmations that were given.  Raises DemoError when the
    log holds no successful plan to learn from."""
    events = [e for e in (events or []) if isinstance(e, dict)]
    goal = next((e.get("goal") for e in events
                 if e.get("kind") == "run_start"), "")
    plan = None
    for event in events:
        if event.get("kind") == "plan" and event.get("steps"):
            plan = event["steps"]
    if not plan:
        raise DemoError("the run log holds no plan to compile")
    results = {}
    for event in events:
        if event.get("kind") == "step_result" and "index" in event:
            results[event["index"]] = event
    confirmations = [e for e in events if e.get("kind") == "confirmation"]
    recorder = DemonstrationRecorder(goal or "recorded run",
                                     source="audit-log")
    for index, step in enumerate(plan):
        if step.get("action") in ("done", "fail"):
            continue
        result = results.get(index)
        if result is None or result.get("skipped"):
            continue
        confirmed = None
        for entry in confirmations:
            if entry.get("step") == step:
                confirmed = bool(entry.get("approved"))
        recorder.record_step(step, ok=bool(result.get("ok")),
                             detail=result.get("detail", ""),
                             confirmed=confirmed)
    if not recorder.steps:
        raise DemoError("the run log holds no executed steps")
    recorder.finish("success")
    return recorder.to_dict()


def demonstration_from_log_file(path):
    from .audit import read_log
    return demonstration_from_events(read_log(path))


# ----------------------------------------------------------------------
# Compilation
# ----------------------------------------------------------------------

def _stable_step(step):
    """One recorded step as a replayable step, or DemoError.

    An element-index click is only replayable when the recording
    also captured the element's name, so it can be re-found by
    name; a bare index points at whatever happens to be there
    next time and compilation refuses it."""
    if not isinstance(step, dict) or not step.get("action"):
        raise DemoError(f"recorded step is not a step: {step!r}")
    out = {k: copy.deepcopy(v) for k, v in step.items()
           if k not in _VOLATILE_STEP_KEYS}
    if "element" in out:
        target = out.pop("target", None)
        recorded = out.pop("element_name", None) or out.pop(
            "recorded_target", None)
        if isinstance(recorded, dict) and not target:
            target = recorded
        if not target and recorded:
            target = {"name_contains": str(recorded)}
        del out["element"]
        if not target:
            raise DemoError(
                "a click was recorded by element index only, with "
                "no element name; it cannot be replayed safely "
                "because the index will point somewhere else")
        out["target"] = target
    else:
        out.pop("element_name", None)
        out.pop("recorded_target", None)
    # Credential-looking typed text never lands in a script:
    # parameterise it, the value is supplied at replay.
    for key in ("text", "value"):
        val = out.get(key)
        if isinstance(val, str) and val and \
                "{{" not in val and scrub_secrets(val) != val:
            out[key] = "{{typed_secret}}"
    return out


def _readback_checks(entry, step):
    """Checks to run after this step on replay: the step's own
    expect_text, plus a small number of names that were present
    after the step in the demonstration and are distinctive
    enough to look for again."""
    checks = []
    if step.get("expect_text"):
        checks.append({"kind": "expect_text",
                       "text": str(step["expect_text"])})
    after = entry.get("after") or {}
    names = []
    for key in (after.get("elements") or {}):
        parts = key.split("|")
        name = parts[3] if len(parts) > 3 else ""
        if name and len(name) >= 3 and name not in names:
            names.append(name)
    # Only check names when the demonstration captured a screen;
    # cap the list so a busy desktop does not make replay brittle.
    for name in names[:3]:
        checks.append({"kind": "element_present", "name": name})
    return checks


def compile_script(demonstration, name=None):
    """Compile a demonstration into a deterministic replay
    script.  Refuses when any recorded step failed, when a step
    cannot be made stable, or when the result fails the shared
    plan validator.  Variables written as {{name}} in text or
    commands are collected into the script's variable list and
    must be supplied at replay time."""
    if not isinstance(demonstration, dict):
        raise DemoError("a demonstration must be an object")
    entries = demonstration.get("steps") or []
    if not entries:
        raise DemoError("the demonstration has no steps")
    failed = [i for i, e in enumerate(entries) if not e.get("ok")]
    if failed:
        raise DemoError(
            f"step(s) {failed} did not succeed in the "
            "demonstration; fix the demonstration instead of "
            "compiling around the failure")
    steps = []
    variables = []
    for entry in entries:
        step = _stable_step(entry.get("step") or {})
        if step.get("action") in ("done", "fail"):
            continue
        def collect(value):
            if isinstance(value, str):
                for var in _VARIABLE.findall(value):
                    if var not in variables:
                        variables.append(var)
            elif isinstance(value, dict):
                for item in value.values():
                    collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
        collect(step)
        category, significant = categorise_step(step)
        steps.append({
            "step": step,
            "category": category,
            "requires_confirmation": bool(
                significant
                or classify_step(step) == "destructive"),
            "is_write": is_write_step(step),
            "checks": _readback_checks(entry, step),
        })
    if not steps:
        raise DemoError("the demonstration has no replayable steps")
    plan = [s["step"] for s in steps] + [{"action": "done"}]
    validate_plan(copy.deepcopy(plan))
    script = {
        "version": SCRIPT_VERSION,
        "name": str(name or demonstration.get("goal") or "replay"),
        "goal": demonstration.get("goal", ""),
        "source": demonstration.get("source", ""),
        "compiled_at": time.time(),
        "variables": variables,
        "steps": steps,
        "model_calls": 0,
    }
    script["script_sha256"] = fingerprint(
        {k: script[k] for k in ("version", "goal", "variables",
                                "steps")})
    return script


def script_plan(script, variables=None):
    """The plain validated plan a script will run, with
    variables substituted.  Missing variables are refused here,
    before anything has run."""
    values = dict(variables or {})
    missing = [v for v in script.get("variables", [])
               if v not in values]
    if missing:
        raise DemoError(
            "replay variables not supplied: " + ", ".join(missing))

    def substitute(value):
        if isinstance(value, str):
            return _VARIABLE.sub(
                lambda m: str(values[m.group(1)]), value)
        if isinstance(value, dict):
            return {k: substitute(v) for k, v in value.items()}
        if isinstance(value, list):
            return [substitute(v) for v in value]
        return value

    plan = [substitute(copy.deepcopy(s["step"]))
            for s in script.get("steps", [])]
    plan.append({"action": "done"})
    return validate_plan(plan)


def save_script(script, path):
    _atomic_write_json(path, script)
    return path


def load_script(path):
    with open(path) as fh:
        script = json.load(fh)
    if script.get("version") != SCRIPT_VERSION:
        raise DemoError(
            f"unsupported replay script version "
            f"{script.get('version')!r}")
    expected = fingerprint(
        {k: script.get(k) for k in ("version", "goal", "variables",
                                    "steps")})
    if script.get("script_sha256") != expected:
        raise DemoError(
            "the replay script does not match its recorded hash; "
            "it was altered after compilation and will not run")
    return script


def _atomic_write_json(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


# ----------------------------------------------------------------------
# Signing
# ----------------------------------------------------------------------

def _canonical_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


class ReceiptSigner:
    """Signs replay receipts with a key that stays on this
    machine.  Ed25519 when the cryptography package is present,
    HMAC-SHA256 otherwise; the receipt names the scheme and the
    limit in plain words."""

    def __init__(self, key_path):
        self.key_path = key_path
        self.algorithm = "HMAC-SHA256"
        self._ed_key = None
        self._hmac_key = None
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 \
                import Ed25519PrivateKey
            self._ed_key = self._load_or_create_ed25519(
                Ed25519PrivateKey)
            self.algorithm = "Ed25519"
        except ImportError:
            self._hmac_key = self._load_or_create_hmac_key()

    def _load_or_create_hmac_key(self):
        if os.path.isfile(self.key_path):
            with open(self.key_path, "rb") as fh:
                key = fh.read().strip()
            if len(key) >= 32:
                return key
        key = secrets.token_hex(32).encode("ascii")
        self._write_key(key)
        return key

    def _load_or_create_ed25519(self, key_class):
        from cryptography.hazmat.primitives import serialization
        if os.path.isfile(self.key_path):
            with open(self.key_path, "rb") as fh:
                data = fh.read()
            try:
                return serialization.load_pem_private_key(
                    data, password=None)
            except ValueError:
                pass  # an HMAC key from an earlier install; replace
        key = key_class.generate()
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())
        self._write_key(pem)
        return key

    def _write_key(self, data):
        directory = os.path.dirname(os.path.abspath(self.key_path))
        os.makedirs(directory, exist_ok=True)
        fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT
                     | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        try:
            os.chmod(self.key_path, 0o600)
        except OSError as _exc:
            log.warning('suppressed error in demo: %s',_exc)

    def sign(self, payload):
        body = _canonical_bytes(payload)
        if self._ed_key is not None:
            from cryptography.hazmat.primitives import serialization
            public = self._ed_key.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo)
            return {
                "algorithm": "Ed25519",
                "signature": self._ed_key.sign(body).hex(),
                "public_key_pem": public.decode("ascii"),
                "note": "Signed with a key stored on this "
                        "machine. Verified against that key, it "
                        "proves the receipt was not altered after "
                        "signing; the public key inside the "
                        "receipt alone proves only internal "
                        "consistency, not identity.",
            }
        return {
            "algorithm": "HMAC-SHA256",
            "signature": hmac.new(self._hmac_key, body,
                                  hashlib.sha256).hexdigest(),
            "note": "Signed with a local HMAC key stored on this "
                    "machine (no Ed25519 library installed). It "
                    "proves the receipt was not altered after "
                    "signing; anyone with the key file could "
                    "re-sign, so it is tamper evidence, not "
                    "identity proof.",
        }

    def verify(self, receipt):
        return verify_receipt(receipt, signer=self)


def verify_receipt(receipt, signer=None, key_path=None):
    """True when the receipt's signature matches its contents.
    Ed25519 receipts verify from the public key they carry;
    HMAC receipts need the local key (signer or key_path)."""
    if not isinstance(receipt, dict):
        return False
    signature = receipt.get("signature") or {}
    payload = {k: v for k, v in receipt.items() if k != "signature"}
    body = _canonical_bytes(payload)
    algorithm = signature.get("algorithm")
    try:
        if algorithm == "Ed25519":
            from cryptography.hazmat.primitives import serialization
            if signer is not None and signer._ed_key is not None:
                trusted = signer._ed_key.public_key().public_bytes(
                    serialization.Encoding.PEM,
                    serialization.PublicFormat.SubjectPublicKeyInfo)
                if signature.get("public_key_pem") != \
                        trusted.decode("ascii"):
                    return False
            public = serialization.load_pem_public_key(
                signature["public_key_pem"].encode("ascii"))
            public.verify(bytes.fromhex(signature["signature"]), body)
            return True
        if algorithm == "HMAC-SHA256":
            key = None
            if signer is not None:
                key = signer._hmac_key
            elif key_path and os.path.isfile(key_path):
                with open(key_path, "rb") as fh:
                    key = fh.read().strip()
            if not key:
                return False
            expected = hmac.new(key, body, hashlib.sha256).hexdigest()
            return hmac.compare_digest(expected,
                                       signature.get("signature", ""))
    except Exception:
        return False
    return False


# ----------------------------------------------------------------------
# Replay
# ----------------------------------------------------------------------

def _denied_app_for(step, denied_apps):
    target = step.get("target") or {}
    if isinstance(target, dict) and is_denied_app(
            target.get("app_contains", "")):
        return str(target["app_contains"])
    if step.get("action") == "launch" and step.get("command"):
        from .safety import _command_app_denial
        if _command_app_denial(str(step["command"])):
            return str(step["command"]).split()[0]
    if not denied_apps:
        return None
    candidates = []
    target = step.get("target") or {}
    if isinstance(target, dict) and target.get("app_contains"):
        candidates.append(str(target["app_contains"]))
    if step.get("action") == "launch" and step.get("command"):
        candidates.append(str(step["command"]).split()[0]
                          .rsplit("/", 1)[-1])
        candidates.append(str(step["command"]))
    for candidate in candidates:
        lowered = candidate.lower()
        for denied in denied_apps:
            if denied and denied in lowered:
                return denied
    return None


def _run_checks(checks, observation):
    """Read-back checks against a fresh observation.  Returns a
    list of failure strings; empty means every check passed.
    With no observation the checks cannot pass, and say so."""
    failures = []
    if not checks:
        return failures
    if observation is None:
        return ["read-back checks were recorded but no observation "
                "was available to check against"]
    texts = "\n".join(str(t) for t in
                      (getattr(observation, "texts", {}) or {}).values())
    names = [str(getattr(el, "name", "") or "")
             for el in getattr(observation, "elements", []) or []]
    for check in checks:
        if check.get("kind") == "expect_text":
            if check["text"] not in texts \
                    and check["text"] not in names:
                failures.append(
                    f"expected text {check['text']!r} not present "
                    "on read-back")
        elif check.get("kind") == "element_present":
            if not any(check["name"] in name for name in names):
                failures.append(
                    f"element {check['name']!r} not present on "
                    "read-back")
    return failures


class ReplayEngine:
    """Runs a compiled script through an executor callable.

    ``executor(step) -> detail`` performs one step (in the app
    this is the agent's own primitive executor, with its focus
    guard and per-app checks).  ``gate`` is the confirmation
    gate, ``readback()`` returns a fresh observation for checks,
    and ``ledger`` makes writes exactly-once per replay id.
    There is deliberately no planner: model_calls in every
    receipt is 0 because no model exists in this path."""

    def __init__(self, executor, gate=None, readback=None,
                 autonomy=None, denied_apps=(), ledger=None,
                 signer=None, kill_check=None, on_event=None):
        self.executor = executor
        self.gate = gate
        self.readback = readback
        # AutonomyPolicy.validate_policy enforces the money floor;
        # a caller cannot hand replay a free-money policy.
        self.autonomy = autonomy or AutonomyPolicy()
        self.denied_apps = [str(a).lower() for a in (denied_apps or ())
                            if str(a).strip()]
        self.ledger = ledger
        self.signer = signer
        self.kill_check = kill_check
        self.on_event = on_event or (lambda kind, **fields: None)

    def replay(self, script, variables=None, replay_id=None):
        plan = script_plan(script, variables)  # refuses early
        replay_id = str(replay_id or secrets.token_hex(8))
        started = time.time()
        results = []
        status, reason = "success", ""
        for index, entry in enumerate(script.get("steps", [])):
            step = plan[index]
            record = {"index": index,
                      "step": scrub_for_log({"step": step})["step"],
                      "category": entry.get("category", ""),
                      "confirmed": None, "ok": False, "detail": ""}
            if self.kill_check is not None and self.kill_check():
                status, reason = "killed", "stopped by user"
                record["detail"] = reason
                results.append(record)
                break
            denied = _denied_app_for(step, self.denied_apps)
            if denied:
                status = "blocked"
                reason = (f"per-app permissions: '{denied}' is on "
                          "the deny list; replay will not touch it")
                record["detail"] = reason
                results.append(record)
                break
            decision, category, significant = evaluate(
                self.autonomy, step, context=step.get("context", ""))
            record["category"] = category
            # The script's own annotation can only add a
            # confirmation, never remove one the policy wants.
            needs_confirmation = (
                decision == "confirm" or significant
                or classify_step(step) == "destructive"
                or bool(entry.get("requires_confirmation")))
            if decision == "deny":
                status = "blocked"
                reason = (f"autonomy policy: '{category}' actions "
                          "are set to never; step refused")
                record["detail"] = reason
                results.append(record)
                break
            if needs_confirmation:
                if self.gate is None:
                    status = "blocked"
                    reason = ("this step needs the user's "
                              "confirmation and no confirmation "
                              "gate was supplied; replay does not "
                              "approve its own steps")
                    record["detail"] = reason
                    results.append(record)
                    break
                approved = self.gate.check(
                    step, f"Replay step {index + 1}: "
                          f"{step.get('action')}",
                    requires_confirmation=True)
                record["confirmed"] = bool(approved)
                self.on_event("replay_confirmation", index=index,
                              approved=bool(approved))
                if not approved:
                    status = "blocked"
                    reason = "confirmation denied during replay"
                    record["detail"] = reason
                    results.append(record)
                    break
            try:
                if self.ledger is not None and is_write_step(step):
                    key = write_key(
                        f"replay:{script.get('script_sha256')}:"
                        f"{replay_id}", step, occurrence=index)
                    detail, performed = self.ledger.execute_once(
                        key, lambda: self.executor(step),
                        payload={"script": script.get("script_sha256"),
                                 "index": index})
                    if not performed:
                        detail = (f"{detail} (already performed in "
                                  "this replay; not repeated)")
                else:
                    detail = self.executor(step)
            except LedgerConflict as exc:
                status, reason = "blocked", str(exc)
                record["detail"] = reason
                results.append(record)
                break
            except Exception as exc:
                status = "failed"
                reason = f"step {index} failed: {exc}"
                record["detail"] = reason
                results.append(record)
                break
            record["detail"] = str(detail or "")
            observation = None
            if self.readback is not None:
                try:
                    observation = self.readback()
                except Exception as exc:
                    observation = None
                    record["detail"] += f"; read-back failed: {exc}"
            failures = _run_checks(entry.get("checks") or [],
                                   observation)
            verdict = verify_step(step, after=observation,
                                  detail=record["detail"])
            record["verdict"] = verdict.to_dict()
            if verdict.status == "failed":
                failures.append("reflection verdict: "
                                + "; ".join(verdict.reasons))
            if failures:
                status = "failed"
                reason = ("read-back verification failed at step "
                          f"{index}: " + "; ".join(failures))
                record["detail"] = reason
                results.append(record)
                break
            record["ok"] = True
            results.append(record)
            self.on_event("replay_step", index=index, ok=True)
        receipt = {
            "version": SCRIPT_VERSION,
            "replay_id": replay_id,
            "script_name": script.get("name", ""),
            "script_sha256": script.get("script_sha256", ""),
            "goal": scrub_secrets(str(script.get("goal", ""))),
            "status": status,
            "reason": scrub_secrets(str(reason)),
            "started_at": started,
            "finished_at": time.time(),
            "steps": results,
            "steps_executed": sum(1 for r in results if r["ok"]),
            "model_calls": 0,
        }
        if self.signer is not None:
            receipt["signature"] = self.signer.sign(receipt)
        return receipt


def replay_script(script, executor, **kwargs):
    """One-call replay: build an engine and run the script."""
    variables = kwargs.pop("variables", None)
    replay_id = kwargs.pop("replay_id", None)
    engine = ReplayEngine(executor, **kwargs)
    return engine.replay(script, variables=variables,
                         replay_id=replay_id)
