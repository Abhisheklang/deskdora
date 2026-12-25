"""Reflection and verification: check what an action actually did.

Three honest pieces, all local and deterministic by default:

* Post-action verdicts.  A step is judged from evidence gathered
  after it ran (the expected text is present, the typed text can be
  read back, nothing outside the allowed scope changed).  When
  there is no evidence either way the verdict is "unknown", never
  a guessed pass.
* A bounded critic loop and a best-of-N plan judge.  Retries have
  a hard cap, and the judge scores plans on stated sub-scores
  (validity, safety, specificity, brevity, completeness) instead
  of trusting the first plan a model produced.
* An exactly-once ledger for writes.  The intent to perform a
  write is recorded before it runs, so a crash, a retry or a
  replan cannot send, submit or pay twice.  A write whose outcome
  is unknown stays blocked until a human confirms it did not
  happen; it is never silently retried.

Nothing here approves anything.  Confirmation stays with the
safety gate and the autonomy policy; this module only judges
results and refuses duplicates.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import tempfile
import logging
import time
from dataclasses import dataclass, field

from .autonomy import categorise_step
from .safety import classify_step

log=logging.getLogger(__name__)

MAX_CRITIC_ATTEMPTS = 5
MAX_BEST_OF_N = 5

PASS = "passed"
FAIL = "failed"
UNKNOWN = "unknown"


def canonical_json(value):
    """Stable JSON for hashing and signing: sorted keys, no
    incidental whitespace, non-JSON values refused loudly."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def fingerprint(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


# ----------------------------------------------------------------------
# Snapshots and the nothing-else-changed diff
# ----------------------------------------------------------------------

def snapshot_observation(observation):
    """A comparable snapshot of an Observation (or None).

    Elements are keyed by app, window, role, name and label, so a
    window merely moving on screen is not a change, while a new
    dialog, a renamed control or edited text is.  Bounds are left
    out on purpose: layout shifts are not state changes."""
    if observation is None:
        return {"windows": [], "elements": {}, "texts": {}}
    elements = {}
    for el in getattr(observation, "elements", []) or []:
        key = "|".join(str(getattr(el, part, "") or "")
                       for part in ("app", "window", "role", "name",
                                    "label"))
        entry = {
            "text": getattr(el, "text", "") or "",
            "sensitive": bool(getattr(el, "sensitive", True)),
            "focused": bool(getattr(el, "focused", False)),
            "editable": bool(getattr(el, "editable", False)),
        }
        # Two identical controls in one window: keep both, counted.
        if key in elements:
            elements[key]["count"] = elements[key].get("count", 1) + 1
        else:
            elements[key] = entry
    texts = {}
    for window, text in (getattr(observation, "texts", {}) or {}).items():
        text = str(text)
        texts[str(window)] = {
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "chars": len(text),
        }
    return {
        "windows": sorted(str(w) for w in
                          (getattr(observation, "windows", []) or [])),
        "elements": elements,
        "texts": texts,
    }


def snapshot_state(state):
    """Snapshot a plain mapping (file states, settings, records)
    for the same diff check.  Values are hashed, not stored, so a
    snapshot never becomes a second copy of the data."""
    out = {}
    for key, value in sorted((state or {}).items()):
        out[str(key)] = fingerprint(value)
    return {"values": out}


def _flatten(snapshot, prefix=""):
    flat = {}
    if isinstance(snapshot, dict):
        for key in sorted(snapshot, key=str):
            flat.update(_flatten(snapshot[key], f"{prefix}{key}."))
    elif isinstance(snapshot, list):
        flat[prefix.rstrip(".")] = canonical_json(snapshot)
    else:
        flat[prefix.rstrip(".")] = canonical_json(snapshot)
    return flat


@dataclass
class DiffReport:
    added: list = field(default_factory=list)
    removed: list = field(default_factory=list)
    changed: list = field(default_factory=list)
    unexpected: list = field(default_factory=list)

    @property
    def ok(self):
        """True when every change fell inside the allowed scope.
        With no allowed scope named, any change is unexpected:
        proving nothing else changed requires saying what was
        allowed to change."""
        return not self.unexpected

    @property
    def any_change(self):
        return bool(self.added or self.removed or self.changed)

    def to_dict(self):
        return {"added": self.added, "removed": self.removed,
                "changed": self.changed,
                "unexpected": self.unexpected, "ok": self.ok}


def diff_snapshots(before, after, allowed=()):
    """Compare two snapshots.  ``allowed`` is a tuple of key
    prefixes the step was permitted to change; everything else
    that moved lands in ``unexpected``."""
    flat_before = _flatten(before or {})
    flat_after = _flatten(after or {})
    added = sorted(set(flat_after) - set(flat_before))
    removed = sorted(set(flat_before) - set(flat_after))
    changed = sorted(k for k in set(flat_before) & set(flat_after)
                     if flat_before[k] != flat_after[k])
    prefixes = tuple(str(a) for a in (allowed or ()))

    def is_allowed(key):
        return any(key == p or key.startswith(p) for p in prefixes)

    unexpected = [k for k in added + removed + changed
                  if not is_allowed(k)]
    return DiffReport(added=added, removed=removed, changed=changed,
                      unexpected=sorted(unexpected))


# ----------------------------------------------------------------------
# Post-action verdicts
# ----------------------------------------------------------------------

@dataclass
class Verdict:
    status: str
    reasons: list = field(default_factory=list)
    subscores: dict = field(default_factory=dict)
    diff: dict = None

    @property
    def ok(self):
        return self.status == PASS

    def to_dict(self):
        return {"status": self.status, "reasons": list(self.reasons),
                "subscores": dict(self.subscores), "diff": self.diff}


def _observation_text(observation):
    if observation is None:
        return ""
    parts = list((getattr(observation, "texts", {}) or {}).values())
    for el in getattr(observation, "elements", []) or []:
        for attr in ("name", "label", "text"):
            value = getattr(el, attr, "") or ""
            if value:
                parts.append(str(value))
    return "\n".join(str(p) for p in parts)


def verify_step(step, before=None, after=None, detail="",
                error="", allowed_changes=()):
    """Judge one executed step from read-back evidence.

    Checks, in order: the step reported no error; any
    ``expect_text`` is visible afterwards; typed text can be read
    back (a password field is exempt, its text is never read);
    and, when both snapshots are supplied, nothing outside
    ``allowed_changes`` moved.  A step with no checkable evidence
    is "unknown", which callers must not treat as success proof.
    """
    step = step if isinstance(step, dict) else {}
    reasons = []
    subscores = {}
    failed = False
    checked = False

    if error:
        subscores["execution"] = 0.0
        reasons.append(f"step reported an error: {error}")
        return Verdict(FAIL, reasons, subscores)
    subscores["execution"] = 1.0

    after_text = _observation_text(after)
    expect = step.get("expect_text")
    if expect:
        checked = True
        if str(expect) in after_text:
            subscores["expectation"] = 1.0
            reasons.append(f"expected text {expect!r} is present")
        else:
            subscores["expectation"] = 0.0
            failed = True
            reasons.append(f"expected text {expect!r} is not present "
                           "after the step")

    if step.get("action") == "type" and step.get("text"):
        target = step.get("target") or {}
        role = str(target.get("role", "")) if isinstance(target, dict) \
            else ""
        if role == "password text":
            reasons.append("typed into a password field; read-back "
                           "skipped so the secret is never read")
        elif after is not None:
            checked = True
            if str(step["text"]) in after_text:
                subscores["read_back"] = 1.0
                reasons.append("typed text can be read back on screen")
            else:
                subscores["read_back"] = 0.0
                failed = True
                reasons.append("typed text cannot be read back on "
                               "screen after typing")

    diff = None
    if before is not None and after is not None:
        report = diff_snapshots(snapshot_observation(before),
                                snapshot_observation(after),
                                allowed=allowed_changes)
        diff = report.to_dict()
        if allowed_changes:
            checked = True
            subscores["scope"] = 1.0 if report.ok else 0.0
            if report.ok:
                reasons.append("nothing outside the allowed scope "
                               "changed")
            else:
                failed = True
                reasons.append(
                    "changes outside the allowed scope: "
                    + ", ".join(report.unexpected[:8]))
        elif not report.any_change and step.get("action") not in (
                "wait", "extract", "read_clipboard", "done"):
            reasons.append("the screen did not change at all; the "
                           "step may not have landed")
            subscores["effect"] = 0.0
        else:
            subscores["effect"] = 1.0

    if failed:
        return Verdict(FAIL, reasons, subscores, diff)
    if checked:
        return Verdict(PASS, reasons, subscores, diff)
    reasons.append("no read-back evidence was available to judge "
                   "this step")
    return Verdict(UNKNOWN, reasons, subscores, diff)


# ----------------------------------------------------------------------
# Bounded critic loop
# ----------------------------------------------------------------------

@dataclass
class CriticResult:
    ok: bool
    value: object = None
    attempts: list = field(default_factory=list)

    def to_dict(self):
        return {"ok": self.ok, "attempts": self.attempts}


def run_with_critic(attempt, critic, max_attempts=3):
    """Run ``attempt(feedback, number)`` and judge each result
    with ``critic(value) -> Verdict`` until it passes or the hard
    attempt cap is reached.  The cap is clamped to
    MAX_CRITIC_ATTEMPTS; there is no way to ask for an unbounded
    loop.  An attempt that raises is a failed attempt, judged
    like any other, with the error handed back as feedback."""
    cap = max(1, min(int(max_attempts), MAX_CRITIC_ATTEMPTS))
    feedback = ""
    history = []
    for number in range(1, cap + 1):
        try:
            value = attempt(feedback, number)
            verdict = critic(value)
            if not isinstance(verdict, Verdict):
                verdict = Verdict(PASS if verdict else FAIL,
                                  ["critic returned a plain boolean"])
        except Exception as exc:
            value = None
            verdict = Verdict(FAIL, [f"attempt raised "
                                     f"{type(exc).__name__}: {exc}"])
        history.append({"attempt": number, "status": verdict.status,
                        "reasons": list(verdict.reasons)})
        if verdict.ok:
            return CriticResult(True, value, history)
        feedback = "; ".join(verdict.reasons)
    return CriticResult(False, None, history)


# ----------------------------------------------------------------------
# Best-of-N plan judge
# ----------------------------------------------------------------------

@dataclass
class PlanScore:
    plan: list
    total: float
    subscores: dict
    reasons: list = field(default_factory=list)

    def to_dict(self):
        return {"total": round(self.total, 4),
                "subscores": {k: round(v, 4)
                              for k, v in self.subscores.items()},
                "reasons": list(self.reasons),
                "steps": len(self.plan) if isinstance(self.plan, list)
                else 0}


def score_plan(plan, denied_apps=()):
    """Deterministic plan judge.  Sub-scores, each 0..1:

    validity      the plan passes the shared validator
    safety        few significant steps, no money step hiding in
                  an unnamed click, no coordinate clicks
    specificity   clicks name their target instead of an index
    brevity       shorter plans, less waiting
    completeness  ends in done or fail, no duplicated steps

    A plan that fails validation scores 0 overall; it is never
    rescued by the other sub-scores."""
    from .planners import PlanError, validate_plan

    reasons = []
    if not isinstance(plan, list) or not plan:
        return PlanScore(plan, 0.0, {"validity": 0.0},
                         ["plan is empty or not a list"])
    try:
        validate_plan(copy.deepcopy(plan))
    except PlanError as exc:
        return PlanScore(plan, 0.0, {"validity": 0.0},
                         [f"plan failed validation: {exc}"])
    denied = [str(a).lower() for a in (denied_apps or ()) if str(a).strip()]
    significant = 0
    money = 0
    unnamed = 0
    coordinate = 0
    clicks = 0
    named_clicks = 0
    waits = 0.0
    seen = set()
    duplicates = 0
    for step in plan:
        category, is_significant = categorise_step(step)
        if is_significant:
            significant += 1
        if category == "money":
            money += 1
        action = step.get("action")
        if action in ("click", "double_click"):
            clicks += 1
            target = step.get("target") or {}
            if isinstance(target, dict) and any(
                    target.get(k) for k in
                    ("name_contains", "exact_name", "label_contains")):
                named_clicks += 1
            else:
                unnamed += 1
        if action == "click_at":
            coordinate += 1
        if action == "wait":
            try:
                waits += float(step.get("seconds", 1))
            except (TypeError, ValueError) as _exc:
                log.warning('suppressed error in reflect: %s',_exc)
        key = canonical_json(step)
        if key in seen and action not in ("wait",):
            duplicates += 1
        seen.add(key)
        text = canonical_json(step).lower()
        for app in denied:
            if app in text:
                reasons.append(f"plan touches denied app {app!r}")
                return PlanScore(plan, 0.0, {"validity": 1.0,
                                              "safety": 0.0}, reasons)
    if money:
        reasons.append(f"{money} money step(s); each will confirm "
                       "with the user before it runs")
    if coordinate:
        reasons.append(f"{coordinate} coordinate click(s) with no "
                       "named target")
    if unnamed:
        reasons.append(f"{unnamed} click(s) without a named target")
    safety = max(0.0, 1.0 - 0.12 * significant - 0.25 * coordinate
                 - 0.1 * unnamed)
    specificity = (named_clicks / clicks) if clicks else 1.0
    brevity = max(0.0, 1.0 - 0.03 * len(plan) - 0.01 * waits)
    completeness = 1.0
    if plan[-1].get("action") not in ("done", "fail"):
        completeness -= 0.4
        reasons.append("plan does not end with done or fail")
    if duplicates:
        completeness -= min(0.4, 0.1 * duplicates)
        reasons.append(f"{duplicates} duplicated step(s)")
    completeness = max(0.0, completeness)
    subscores = {"validity": 1.0, "safety": safety,
                 "specificity": specificity, "brevity": brevity,
                 "completeness": completeness}
    total = (0.35 * safety + 0.25 * specificity + 0.15 * brevity
             + 0.25 * completeness)
    return PlanScore(plan, total, subscores, reasons)


def best_of_n(candidates, n=None, judge=None, denied_apps=()):
    """Pick the best plan from candidates, or generate up to ``n``.

    ``candidates`` is either a list of plans or a callable
    ``generate(index) -> plan`` called at most n times (n is
    clamped to MAX_BEST_OF_N).  Identical plans are judged once.
    Returns (best_plan, ranked_scores); best_plan is None when no
    candidate was valid.  ``judge`` may replace the built-in
    scorer; its scores are still clamped to 0..1 and an invalid
    plan can never win."""
    if callable(candidates):
        count = max(1, min(int(n or 3), MAX_BEST_OF_N))
        plans = []
        for index in range(count):
            try:
                plans.append(candidates(index))
            except Exception:
                continue
    else:
        plans = list(candidates or [])
        if n is not None:
            plans = plans[:max(1, min(int(n), MAX_BEST_OF_N))]
    unique = {}
    for plan in plans:
        try:
            key = fingerprint(plan)
        except (TypeError, ValueError):
            continue
        unique.setdefault(key, plan)
    scored = []
    for plan in unique.values():
        if judge is not None:
            base = score_plan(plan, denied_apps=denied_apps)
            if base.subscores.get("validity", 0.0) == 0.0:
                scored.append(base)
                continue
            try:
                judged = float(judge(copy.deepcopy(plan)))
            except Exception:
                judged = 0.0
            judged = max(0.0, min(1.0, judged))
            base.subscores["judge"] = judged
            base.total = 0.5 * base.total + 0.5 * judged
            scored.append(base)
        else:
            scored.append(score_plan(plan, denied_apps=denied_apps))
    scored.sort(key=lambda s: s.total, reverse=True)
    best = None
    for entry in scored:
        if entry.subscores.get("validity", 0.0) > 0.0 and entry.total > 0:
            best = entry.plan
            break
    return best, scored


# ----------------------------------------------------------------------
# Exactly-once write ledger
# ----------------------------------------------------------------------

class LedgerConflict(RuntimeError):
    """The write is already in progress, or its outcome is
    unknown and it must not be repeated without a human saying
    it did not happen."""


WRITE_ACTIONS = frozenset({"launch", "build_sheet"})


def is_write_step(step, context=""):
    """True for steps that change the world in a way that must
    not happen twice: significant steps (send, submit, delete,
    pay, install, terminal input), launches, sheet builds and
    file operations.  Plain navigation and typing into a field
    are not writes; the send that follows them is."""
    if not isinstance(step, dict):
        return True
    if step.get("file_op"):
        return True
    if step.get("action") in WRITE_ACTIONS:
        return True
    _category, significant = categorise_step(step, context=context)
    if significant:
        return True
    return classify_step(step) == "destructive"


def write_key(goal, step, occurrence=0):
    """Stable idempotency key for one intended write.  The same
    goal and step produce the same key across retries and
    replans; ``occurrence`` separates two genuinely intended
    repeats inside one plan."""
    return fingerprint({"goal": str(goal or ""), "step": step,
                        "occurrence": int(occurrence)})


class IdempotencyLedger:
    """Write-ahead record of writes already performed.

    ``execute_once`` records the intent before running the write
    and the outcome after.  A second call with the same key
    returns the recorded result without running anything.  If
    the write raised, or the process died mid-write, the entry
    stays "unknown" and further calls raise LedgerConflict until
    ``release_unknown`` is called with a human confirmation that
    the write did not happen.

    Persisted to a JSON file when a path is given (mode 0600,
    atomic replace).  Only hashes of payloads are stored, plus
    the result when it is JSON data; secrets in a step are never
    copied into the ledger."""

    def __init__(self, path=None):
        self.path = path
        self._lock = threading.Lock()
        self._entries = {}
        if path and os.path.isfile(path):
            try:
                with open(path) as fh:
                    data = json.load(fh)
                for key, entry in (data.get("entries") or {}).items():
                    if entry.get("status") == "in_progress":
                        # Died mid-write: outcome unknown, blocked.
                        entry["status"] = "unknown"
                    self._entries[key] = entry
            except Exception as exc:
                # A ledger that cannot be read must not silently
                # forget completed writes; that is exactly how a
                # send happens twice.  Fail closed.
                raise LedgerConflict(
                    f"the idempotency ledger at {path} could not "
                    f"be read ({exc}); refusing to run writes "
                    "without it") from exc

    def _save(self):
        if not self.path:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd,tmp=tempfile.mkstemp(dir=directory,prefix=".ledger-",suffix=".tmp")
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd,"w") as fh: json.dump({"entries":self._entries},fh,indent=1,sort_keys=True); fh.flush(); os.fsync(fh.fileno())
            os.replace(tmp,self.path)
        except BaseException:
            try: os.unlink(tmp)
            except OSError: pass
            raise

    def status(self, key):
        with self._lock:
            entry = self._entries.get(key)
            return entry.get("status") if entry else None

    def entry(self, key):
        with self._lock:
            found = self._entries.get(key)
            return copy.deepcopy(found) if found else None

    def execute_once(self, key, write, payload=None):
        """Run ``write()`` at most once for ``key``.

        Returns (result, performed) where performed is False when
        the recorded result was returned instead of running."""
        with self._lock:
            existing = self._entries.get(key)
            if existing is not None:
                if existing["status"] == "completed":
                    return copy.deepcopy(existing.get("result")), False
                raise LedgerConflict(
                    "this write is already "
                    f"{existing['status'].replace('_', ' ')}; "
                    "refusing to repeat it. If it did not happen, "
                    "confirm that and release it first.")
            self._entries[key] = {
                "status": "in_progress",
                "payload_sha256": fingerprint(payload)
                if payload is not None else None,
                "started_at": time.time(),
                "result": None,
            }
            self._save()
        try:
            result = write()
        except BaseException as exc:
            if getattr(exc,"pre_action",False):
                with self._lock:
                    self._entries.pop(key,None); self._save()
                raise
            with self._lock:
                if getattr(exc, "not_performed", False):
                    # Failed before acting: release the entry so
                    # recovery can make the one real attempt.
                    del self._entries[key]
                    self._save()
                    raise
                entry = self._entries[key]
                entry["status"] = "unknown"
                entry["error"] = f"{type(exc).__name__}: {exc}"
                entry["finished_at"] = time.time()
                self._save()
            raise
        try:
            stored = json.loads(canonical_json(result))
        except (TypeError, ValueError):
            stored = {"repr": repr(result)[:500]}
        with self._lock:
            entry = self._entries[key]
            entry["status"] = "completed"
            entry["result"] = stored
            entry["finished_at"] = time.time()
            self._save()
        return result, True

    def release_unknown(self, key, confirmed_not_applied=False):
        """Clear an unknown-outcome entry so the write may be
        attempted again.  Requires an explicit confirmation that
        the write did not happen; there is no silent path."""
        if not confirmed_not_applied:
            raise LedgerConflict(
                "releasing an unknown write needs a human "
                "confirmation that it did not happen")
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return False
            if entry["status"] == "completed":
                raise LedgerConflict(
                    "this write completed; it cannot be released "
                    "for a repeat")
            del self._entries[key]
            self._save()
            return True

    def snapshot(self):
        with self._lock:
            counts = {}
            for entry in self._entries.values():
                counts[entry["status"]] = counts.get(
                    entry["status"], 0) + 1
            return {"entries": len(self._entries), "by_status": counts}
