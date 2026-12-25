"""Planning depth: task graphs, subagents, steering, ask-user
cards, a no-progress circuit breaker, context compaction and
token and cost accounting.

Everything here is local bookkeeping around the agent, not a
second agent.  Workers and subagents are callables the caller
supplies; this module never turns data into code, never approves
a step, and defaults to running desktop work one node at a time
because one screen has one pointer.  Parallel execution exists
only when the caller states the work does not touch the desktop.
"""
from __future__ import annotations

import copy
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .reflect import fingerprint

MAX_DAG_NODES = 200
MAX_SUBAGENTS = 16
MAX_STEER_QUEUE = 100


class PlanningError(ValueError):
    pass


class BudgetExceeded(RuntimeError):
    pass


class CircuitOpen(RuntimeError):
    pass


# ----------------------------------------------------------------------
# Token and cost accounting with hard caps
# ----------------------------------------------------------------------

def estimate_tokens(text):
    """Rough local token estimate: about four characters per
    token for English text.  It is an estimate for budgeting,
    labelled as one wherever it is reported; provider-reported
    counts, when a caller has them, should be charged instead."""
    if not text:
        return 0
    return max(1, (len(str(text)) + 3) // 4)


@dataclass
class Charge:
    label: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    estimated: bool
    at: float = field(default_factory=time.time)

    def to_dict(self):
        return {"label": self.label, "model": self.model,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "cost_usd": round(self.cost_usd, 6),
                "estimated": self.estimated, "at": self.at}


class TokenBudget:
    """Caps and accounting for model use in one run.

    A charge that would cross any cap is refused before it is
    recorded, so the caller can stop before making the call that
    would overspend.  Prices are supplied by the caller per
    model (USD per 1000 tokens, input and output); an unpriced
    model costs 0 in the ledger and is reported as unpriced,
    never invented."""

    def __init__(self, max_tokens=None, max_cost_usd=None,
                 max_calls=None, prices=None, max_day_cost_usd=None,
                 prior_day_cost_usd=0.0):
        for name, value in (("max_tokens", max_tokens),
                            ("max_cost_usd", max_cost_usd),
                            ("max_calls", max_calls),
                            ("max_day_cost_usd", max_day_cost_usd),
                            ("prior_day_cost_usd", prior_day_cost_usd)):
            if value is not None and value < 0:
                raise PlanningError(f"{name} cannot be negative")
        self.max_tokens = max_tokens
        self.max_cost_usd = max_cost_usd
        self.max_calls = max_calls
        self.max_day_cost_usd=max_day_cost_usd
        self.prior_day_cost_usd=float(prior_day_cost_usd or 0)
        self.prices = dict(prices or {})
        self._lock = threading.Lock()
        self._charges = []
        self._refused = 0

    def _cost(self, model, input_tokens, output_tokens):
        price = self.prices.get(model)
        if not price:
            return 0.0, False
        return (input_tokens * float(price.get("input_per_1k", 0.0))
                + output_tokens
                * float(price.get("output_per_1k", 0.0))) / 1000.0, True

    def is_priced(self,model): return bool(self.prices.get(model))
    def totals(self):
        with self._lock:
            return self._totals_locked()

    def _totals_locked(self):
        return {
            "calls": len(self._charges),
            "input_tokens": sum(c.input_tokens for c in self._charges),
            "output_tokens": sum(c.output_tokens
                                 for c in self._charges),
            "tokens": sum(c.input_tokens + c.output_tokens
                          for c in self._charges),
            "cost_usd": round(sum(c.cost_usd for c in self._charges), 6),
            "refused": self._refused,
        }

    def check(self, input_tokens=0, output_tokens=0, model=""):
        """Raise BudgetExceeded if this projected charge crosses
        a cap.  Records nothing."""
        cost, _priced = self._cost(model, input_tokens, output_tokens)
        with self._lock:
            totals = self._totals_locked()
        self._enforce(totals, input_tokens + output_tokens, cost)

    def _enforce(self, totals, tokens, cost):
        if self.max_calls is not None \
                and totals["calls"] + 1 > self.max_calls:
            raise BudgetExceeded(
                f"model call cap reached ({self.max_calls})")
        if self.max_tokens is not None \
                and totals["tokens"] + tokens > self.max_tokens:
            raise BudgetExceeded(
                f"token cap would be crossed: {totals['tokens']} "
                f"used, {tokens} more, cap {self.max_tokens}")
        if self.max_day_cost_usd is not None and self.prior_day_cost_usd + totals["cost_usd"] + cost > self.max_day_cost_usd:
            raise BudgetExceeded(f"daily cost cap would be crossed: ${self.prior_day_cost_usd + totals['cost_usd']:.4f} used today, ${cost:.4f} more, cap ${self.max_day_cost_usd:.4f}")
        if self.max_cost_usd is not None \
                and totals["cost_usd"] + cost > self.max_cost_usd:
            raise BudgetExceeded(
                f"cost cap would be crossed: "
                f"${totals['cost_usd']:.4f} used, ${cost:.4f} more, "
                f"cap ${self.max_cost_usd:.4f}")

    def check_headroom(self):
        """Raise BudgetExceeded when a cap is already reached.
        Unlike check(), this projects no new call; managers use
        it before starting work that may or may not call a
        model."""
        totals = self.totals()
        if self.max_calls is not None \
                and totals["calls"] >= self.max_calls:
            raise BudgetExceeded(
                f"model call cap reached ({self.max_calls})")
        if self.max_tokens is not None \
                and totals["tokens"] >= self.max_tokens:
            raise BudgetExceeded(
                f"token cap reached ({self.max_tokens})")
        if self.max_cost_usd is not None \
                and totals["cost_usd"] >= self.max_cost_usd:
            raise BudgetExceeded(
                f"cost cap reached (${self.max_cost_usd:.4f})")
        if self.max_day_cost_usd is not None and self.prior_day_cost_usd + totals["cost_usd"] >= self.max_day_cost_usd:
            raise BudgetExceeded(f"daily cost cap reached (${self.max_day_cost_usd:.4f})")

    def charge(self, label="plan", model="", input_tokens=None,
               output_tokens=None, prompt_text=None,
               completion_text=None):
        """Record one model call, refusing it first if it would
        cross a cap.  Token counts win over text estimates."""
        estimated = input_tokens is None or output_tokens is None
        if input_tokens is None:
            input_tokens = estimate_tokens(prompt_text or "")
        if output_tokens is None:
            output_tokens = estimate_tokens(completion_text or "")
        input_tokens = max(0, int(input_tokens))
        output_tokens = max(0, int(output_tokens))
        cost, priced = self._cost(model, input_tokens, output_tokens)
        with self._lock:
            try:
                self._enforce(self._totals_locked(),
                              input_tokens + output_tokens, cost)
            except BudgetExceeded:
                self._refused += 1
                raise
            entry = Charge(label=str(label), model=str(model or ""),
                           input_tokens=input_tokens,
                           output_tokens=output_tokens,
                           cost_usd=cost, estimated=estimated)
            self._charges.append(entry)
        result = entry.to_dict()
        result["priced"] = priced
        result["totals"] = self.totals()
        return result

    def remaining(self):
        totals = self.totals()
        return {
            "tokens": None if self.max_tokens is None
            else max(0, self.max_tokens - totals["tokens"]),
            "cost_usd": None if self.max_cost_usd is None
            else round(max(0.0, self.max_cost_usd
                           - totals["cost_usd"]), 6),
            "day_cost_usd": None if self.max_day_cost_usd is None else round(max(0.0,self.max_day_cost_usd-self.prior_day_cost_usd-totals["cost_usd"]),6),
            "calls": None if self.max_calls is None
            else max(0, self.max_calls - totals["calls"]),
        }

    def snapshot(self):
        with self._lock:
            charges = [c.to_dict() for c in self._charges]
            by_label = {}
            for entry in charges:
                bucket = by_label.setdefault(
                    entry["label"], {"calls": 0, "tokens": 0,
                                     "cost_usd": 0.0})
                bucket["calls"] += 1
                bucket["tokens"] += (entry["input_tokens"]
                                     + entry["output_tokens"])
                bucket["cost_usd"] = round(
                    bucket["cost_usd"] + entry["cost_usd"], 6)
        return {"totals": self.totals(), "remaining": self.remaining(),
                "by_label": by_label, "charges": charges,
                "caps": {"max_tokens": self.max_tokens,
                         "max_cost_usd": self.max_cost_usd,
                         "max_day_cost_usd": self.max_day_cost_usd,
                         "prior_day_cost_usd": self.prior_day_cost_usd,
                         "max_calls": self.max_calls}}


# ----------------------------------------------------------------------
# Context compaction
# ----------------------------------------------------------------------

# Event kinds that must survive compaction: they are the safety
# record of the run, and dropping them to save tokens would hide
# exactly what a later reader needs.
PROTECTED_KINDS = frozenset({
    "confirmation", "autonomy", "kill", "run_paused", "run_resumed",
    "file_op", "file_op_unverified", "recovery", "steering",
    "reflection", "budget", "circuit_breaker",
})


def _event_line(event):
    kind = event.get("kind", "event")
    bits = [str(kind)]
    for key in ("index", "detail", "error", "reason", "approved",
                "decision", "category", "status"):
        if event.get(key) not in (None, ""):
            bits.append(f"{key}={event[key]}")
    return " ".join(bits)[:300]


def compact_events(events, max_chars=6000, keep_recent=12):
    """Compact a run's event list into bounded context text.

    The goal line, every protected safety event and the most
    recent events survive verbatim; the middle is summarised by
    kind with counts, and failures are named.  The result states
    how much was dropped, so a reader knows it is a summary."""
    events = [e for e in (events or []) if isinstance(e, dict)]
    if max_chars < 200:
        raise PlanningError("max_chars is too small to compact into")
    keep_recent = max(0, int(keep_recent))
    protected = [e for e in events
                 if e.get("kind") in PROTECTED_KINDS]
    recent = events[-keep_recent:] if keep_recent else []
    kept_ids = {id(e) for e in protected} | {id(e) for e in recent}
    if events:
        kept_ids.add(id(events[0]))
    dropped = [e for e in events if id(e) not in kept_ids]
    lines = []
    goal = next((e.get("goal") for e in events
                 if e.get("kind") == "run_start" and e.get("goal")),
                None)
    if goal:
        lines.append(f"Goal: {goal}")
    if dropped:
        counts = {}
        failures = []
        for event in dropped:
            counts[event.get("kind", "event")] = counts.get(
                event.get("kind", "event"), 0) + 1
            if event.get("ok") is False or event.get("error"):
                failures.append(_event_line(event))
        summary = ", ".join(f"{kind} x{count}"
                            for kind, count in sorted(counts.items()))
        lines.append(f"Earlier activity compacted ({len(dropped)} "
                     f"events: {summary}).")
        for failure in failures[:10]:
            lines.append(f"Earlier failure: {failure}")
    for event in events:
        if id(event) in kept_ids and event.get("kind") != "run_start":
            lines.append(_event_line(event))
    text = "\n".join(lines)
    if len(text) > max_chars:
        # Trim from the middle of the kept lines, never the goal
        # line or the most recent lines.
        head = lines[:2]
        tail = lines[2:]
        while tail and len("\n".join(head + tail)) > max_chars:
            tail.pop(0)
        text = "\n".join(head + tail)
        if len(text) > max_chars:
            text = text[:max_chars]
    return {"text": text, "kept": len(kept_ids),
            "dropped": len(dropped), "chars": len(text),
            "estimated_tokens": estimate_tokens(text)}


def compact_history(history, max_chars=4000):
    """Bound a free-text history string for a replan prompt,
    keeping the head (the goal) and the tail (the latest
    failure) and saying what was cut."""
    text = str(history or "")
    if len(text) <= max_chars:
        return text
    if max_chars < 200:
        raise PlanningError("max_chars is too small to compact into")
    head = text[:max_chars // 3]
    tail = text[-(max_chars - len(head) - 80):]
    cut = len(text) - len(head) - len(tail)
    return (f"{head}\n[compacted: {cut} characters of earlier "
            f"history omitted]\n{tail}")


# ----------------------------------------------------------------------
# No-progress circuit breaker
# ----------------------------------------------------------------------

class NoProgressBreaker:
    """Trips when the run stops making progress: the same state
    fingerprint seen again and again, or failure after failure
    with no success between.  A changed fingerprint or a success
    resets the count.  Tripping is a stop, not a retry: the run
    ends and says why instead of looping on a stuck screen."""

    def __init__(self, max_repeats=3, max_failures=3):
        if max_repeats < 2 or max_failures < 1:
            raise PlanningError(
                "breaker thresholds must be max_repeats >= 2 and "
                "max_failures >= 1")
        self.max_repeats = int(max_repeats)
        self.max_failures = int(max_failures)
        self._last_fingerprint = None
        self._repeats = 0
        self._failures = 0
        self.tripped_reason = None

    @property
    def tripped(self):
        return self.tripped_reason is not None

    def observe(self, state=None, ok=True, action=""):
        """Record one step outcome.  Returns True while the run
        may continue; raises CircuitOpen once tripped."""
        if self.tripped:
            raise CircuitOpen(self.tripped_reason)
        if ok:
            self._failures = 0
        else:
            self._failures += 1
            if self._failures >= self.max_failures:
                self.tripped_reason = (
                    f"no-progress breaker: {self._failures} failed "
                    "steps in a row with no success between")
                raise CircuitOpen(self.tripped_reason)
        if state is not None:
            mark = fingerprint({"state": state, "action": str(action)})
            if mark == self._last_fingerprint:
                self._repeats += 1
            else:
                self._last_fingerprint = mark
                self._repeats = 1
            if self._repeats >= self.max_repeats:
                self.tripped_reason = (
                    "no-progress breaker: the screen and action "
                    f"repeated {self._repeats} times without "
                    "changing")
                raise CircuitOpen(self.tripped_reason)
        return True

    def reset(self):
        self._last_fingerprint = None
        self._repeats = 0
        self._failures = 0
        self.tripped_reason = None

    def snapshot(self):
        return {"tripped": self.tripped, "reason": self.tripped_reason,
                "repeats": self._repeats, "failures": self._failures,
                "max_repeats": self.max_repeats,
                "max_failures": self.max_failures}


# ----------------------------------------------------------------------
# Structured ask-user cards
# ----------------------------------------------------------------------

@dataclass
class AskUserCard:
    question: str
    options: list
    context: str = ""
    risk: str = ""
    allow_free_text: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "pending"
    answer: dict = None
    created_at: float = field(default_factory=time.time)
    answered_at: float = None

    def __post_init__(self):
        if not str(self.question).strip():
            raise PlanningError("an ask-user card needs a question")
        cleaned = []
        seen = set()
        for option in self.options or []:
            if isinstance(option, str):
                option = {"id": option, "label": option}
            option_id = str(option.get("id", "")).strip()
            label = str(option.get("label", "")).strip()
            if not option_id or not label:
                raise PlanningError(
                    "each option needs an id and a label")
            if option_id in seen:
                raise PlanningError(f"duplicate option id {option_id!r}")
            seen.add(option_id)
            cleaned.append({"id": option_id, "label": label,
                            "detail": str(option.get("detail", ""))})
        if len(cleaned) < 2 and not self.allow_free_text:
            raise PlanningError(
                "an ask-user card needs at least two options, or "
                "free text allowed")
        if len(cleaned) > 8:
            raise PlanningError("an ask-user card holds at most "
                                "8 options")
        self.options = cleaned

    def answer_with(self, option_id=None, free_text=None):
        if self.status != "pending":
            raise PlanningError(
                f"card {self.id} is already {self.status}")
        if option_id is not None:
            if option_id not in {o["id"] for o in self.options}:
                raise PlanningError(
                    f"option {option_id!r} is not on this card")
            self.answer = {"option_id": option_id}
        elif free_text is not None and str(free_text).strip():
            if not self.allow_free_text:
                raise PlanningError(
                    "this card does not accept free text")
            self.answer = {"free_text": str(free_text).strip()}
        else:
            raise PlanningError("an answer needs an option or text")
        self.status = "answered"
        self.answered_at = time.time()
        return self.to_dict()

    def cancel(self):
        if self.status == "pending":
            self.status = "cancelled"
        return self.to_dict()

    def to_dict(self):
        return {"id": self.id, "question": self.question,
                "options": copy.deepcopy(self.options),
                "context": self.context, "risk": self.risk,
                "allow_free_text": self.allow_free_text,
                "status": self.status, "answer": self.answer,
                "created_at": self.created_at,
                "answered_at": self.answered_at}


class AskUserQueue:
    """Pending question cards for one run.  The agent creates a
    card and the UI answers it; an unanswered card never turns
    into a default answer."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cards = {}

    def ask(self, question, options, context="", risk="",
            allow_free_text=False):
        card = AskUserCard(question=question, options=options,
                           context=context, risk=risk,
                           allow_free_text=allow_free_text)
        with self._lock:
            self._cards[card.id] = card
        return card

    def pending(self):
        with self._lock:
            return [c.to_dict() for c in self._cards.values()
                    if c.status == "pending"]

    def get(self, card_id):
        with self._lock:
            card = self._cards.get(card_id)
            return card.to_dict() if card else None

    def answer(self, card_id, option_id=None, free_text=None):
        with self._lock:
            card = self._cards.get(card_id)
            if card is None:
                raise PlanningError(f"unknown card {card_id!r}")
            return card.answer_with(option_id=option_id,
                                    free_text=free_text)

    def wait(self, card_id, timeout=None, poll=0.1):
        """Block until the card is answered or cancelled.
        Returns its dict, or None on timeout.  A timeout is not
        an answer and the caller must not proceed as if it were."""
        deadline = None if timeout is None else time.time() + timeout
        while True:
            card = self.get(card_id)
            if card is None:
                raise PlanningError(f"unknown card {card_id!r}")
            if card["status"] != "pending":
                return card
            if deadline is not None and time.time() >= deadline:
                return None
            time.sleep(poll)


# ----------------------------------------------------------------------
# Steer while running
# ----------------------------------------------------------------------

STEER_KINDS = ("steer", "constraint", "note", "abort")


class SteerQueue:
    """Instructions the user sends into a running task.  The
    agent drains the queue at step boundaries only, so steering
    never interrupts a half-finished action.  An abort steer
    stops the run at the next boundary, like the kill switch;
    the other kinds are recorded and handed to the next plan."""

    def __init__(self, max_size=MAX_STEER_QUEUE):
        self.max_size = int(max_size)
        self._lock = threading.Lock()
        self._items = []

    def push(self, text, kind="steer"):
        if kind not in STEER_KINDS:
            raise PlanningError(
                f"steer kind must be one of {STEER_KINDS}")
        text = str(text or "").strip()
        if not text and kind != "abort":
            raise PlanningError("a steer needs text")
        item = {"id": uuid.uuid4().hex[:12], "kind": kind,
                "text": text, "at": time.time()}
        with self._lock:
            if len(self._items) >= self.max_size:
                raise PlanningError("steer queue is full")
            self._items.append(item)
        return dict(item)

    def drain(self):
        with self._lock:
            items, self._items = self._items, []
        return items

    def peek(self):
        with self._lock:
            return [dict(i) for i in self._items]

    def __len__(self):
        with self._lock:
            return len(self._items)


# ----------------------------------------------------------------------
# Task DAG with manager and workers, and subagents
# ----------------------------------------------------------------------

NODE_STATUSES = ("pending", "ready", "running", "done", "failed",
                 "blocked", "skipped")


@dataclass
class TaskNode:
    id: str
    title: str
    goal: str = ""
    depends_on: tuple = ()
    worker: str = ""
    status: str = "pending"
    result: object = None
    error: str = ""
    attempts: int = 0
    max_attempts: int = 1

    def to_dict(self):
        return {"id": self.id, "title": self.title, "goal": self.goal,
                "depends_on": list(self.depends_on),
                "worker": self.worker, "status": self.status,
                "error": self.error, "attempts": self.attempts,
                "max_attempts": self.max_attempts,
                "result": self.result if _jsonable(self.result)
                else repr(self.result)[:500]}


def _jsonable(value):
    try:
        fingerprint(value)
        return True
    except (TypeError, ValueError):
        return False


class TaskDAG:
    """A dependency graph of sub-tasks.  Cycles and unknown
    dependencies are refused when the graph is built, a failed
    node blocks its dependents instead of letting them run on
    missing inputs, and retries are capped per node."""

    def __init__(self):
        self._nodes = {}
        self._order = []

    def add(self, node_id, title, goal="", depends_on=(), worker="",
            max_attempts=1):
        node_id = str(node_id).strip()
        if not node_id:
            raise PlanningError("a task node needs an id")
        if node_id in self._nodes:
            raise PlanningError(f"duplicate task node {node_id!r}")
        if len(self._nodes) >= MAX_DAG_NODES:
            raise PlanningError(
                f"task graph holds at most {MAX_DAG_NODES} nodes")
        deps = tuple(str(d) for d in (depends_on or ()))
        if node_id in deps:
            raise PlanningError(f"task node {node_id!r} depends on "
                                "itself")
        node = TaskNode(id=node_id, title=str(title), goal=str(goal),
                        depends_on=deps, worker=str(worker),
                        max_attempts=max(1, min(int(max_attempts), 5)))
        self._nodes[node_id] = node
        self._order.append(node_id)
        try:
            self._check_acyclic()
        except PlanningError:
            del self._nodes[node_id]
            self._order.remove(node_id)
            raise
        return node

    def _check_acyclic(self):
        visiting, done = set(), set()

        def visit(node_id, path):
            if node_id in done:
                return
            if node_id in visiting:
                raise PlanningError(
                    "task graph has a cycle: "
                    + " -> ".join(path + [node_id]))
            node = self._nodes.get(node_id)
            if node is None:
                return  # unknown deps are checked at validate()
            visiting.add(node_id)
            for dep in node.depends_on:
                visit(dep, path + [node_id])
            visiting.discard(node_id)
            done.add(node_id)

        for node_id in self._order:
            visit(node_id, [])

    def validate(self):
        for node in self._nodes.values():
            for dep in node.depends_on:
                if dep not in self._nodes:
                    raise PlanningError(
                        f"task node {node.id!r} depends on unknown "
                        f"node {dep!r}")
        self._check_acyclic()
        return True

    def get(self, node_id):
        return self._nodes.get(node_id)

    def nodes(self):
        return [self._nodes[i] for i in self._order]

    def ready(self):
        out = []
        for node in self.nodes():
            if node.status not in ("pending", "ready"):
                continue
            if all(self._nodes[d].status == "done"
                   for d in node.depends_on if d in self._nodes):
                node.status = "ready"
                out.append(node)
        return out

    def topological_order(self):
        self.validate()
        order, placed = [], set()
        remaining = list(self._order)
        while remaining:
            progressed = False
            for node_id in list(remaining):
                node = self._nodes[node_id]
                if all(d in placed for d in node.depends_on):
                    order.append(node_id)
                    placed.add(node_id)
                    remaining.remove(node_id)
                    progressed = True
            if not progressed:  # pragma: no cover - validate guards
                raise PlanningError("task graph has a cycle")
        return order

    def _propagate_blocked(self):
        changed = True
        while changed:
            changed = False
            for node in self.nodes():
                if node.status not in ("pending", "ready"):
                    continue
                blockers = [d for d in node.depends_on
                            if d in self._nodes
                            and self._nodes[d].status in
                            ("failed", "blocked", "skipped")]
                if blockers:
                    node.status = "blocked"
                    node.error = ("blocked by " + ", ".join(blockers))
                    changed = True

    def snapshot(self):
        counts = {}
        for node in self.nodes():
            counts[node.status] = counts.get(node.status, 0) + 1
        return {"nodes": [n.to_dict() for n in self.nodes()],
                "by_status": counts}


class ManagerWorkerRunner:
    """Runs a TaskDAG through worker callables.

    ``workers`` maps a worker name to ``fn(node, inputs)`` where
    inputs holds each dependency's result.  The manager owns
    scheduling, dependency order, retries and blocking; workers
    own the work.  Desktop work runs one node at a time by
    default.  ``parallel`` above 1 is for work the caller states
    does not touch the shared screen, and is capped."""

    def __init__(self, workers, parallel=1, budget=None,
                 on_event=None):
        if not workers:
            raise PlanningError("a manager needs at least one worker")
        self.workers = dict(workers)
        self.parallel = max(1, min(int(parallel), 8))
        self.budget = budget
        self.on_event = on_event or (lambda kind, **fields: None)

    def _worker_for(self, node):
        fn = self.workers.get(node.worker) or self.workers.get("default")
        if fn is None and len(self.workers) == 1:
            fn = next(iter(self.workers.values()))
        if fn is None:
            raise PlanningError(
                f"no worker named {node.worker!r} for node "
                f"{node.id!r}")
        return fn

    def _run_node(self, dag, node):
        fn = self._worker_for(node)
        inputs = {dep: dag.get(dep).result for dep in node.depends_on}
        while True:
            node.status = "running"
            node.attempts += 1
            self.on_event("dag_node_start", node=node.id,
                          attempt=node.attempts)
            try:
                if self.budget is not None:
                    self.budget.check_headroom()
                node.result = fn(node, inputs)
                node.status = "done"
                node.error = ""
                self.on_event("dag_node_done", node=node.id)
                return node
            except BudgetExceeded as exc:
                node.status = "failed"
                node.error = str(exc)
                self.on_event("dag_node_failed", node=node.id,
                              error=node.error)
                return node
            except Exception as exc:
                node.error = f"{type(exc).__name__}: {exc}"
                if node.attempts >= node.max_attempts:
                    node.status = "failed"
                    self.on_event("dag_node_failed", node=node.id,
                                  error=node.error)
                    return node
                self.on_event("dag_node_retry", node=node.id,
                              error=node.error)

    def run(self, dag):
        dag.validate()
        while True:
            ready = dag.ready()
            if not ready:
                break
            if self.parallel == 1:
                for node in ready:
                    self._run_node(dag, node)
                    dag._propagate_blocked()
            else:
                with ThreadPoolExecutor(
                        max_workers=self.parallel) as pool:
                    list(pool.map(lambda n: self._run_node(dag, n),
                                  ready))
                dag._propagate_blocked()
        dag._propagate_blocked()
        snapshot = dag.snapshot()
        snapshot["ok"] = all(n.status == "done" for n in dag.nodes())
        return snapshot


@dataclass
class SubagentSpec:
    name: str
    goal: str
    context: str = ""


def run_subagents(specs, runner, budget=None, parallel=1,
                  fail_fast=False):
    """Run bounded subagent tasks through ``runner(spec)``.

    Each spec is a named goal with its own context; results come
    back per name with failures stated, not hidden.  Sequential
    by default because subagents that touch the desktop share
    one screen.  The shared budget is checked before each
    subagent starts, so the group cannot overspend together."""
    specs = list(specs or [])
    if len(specs) > MAX_SUBAGENTS:
        raise PlanningError(
            f"at most {MAX_SUBAGENTS} subagents per group")
    names = [s.name for s in specs]
    if len(set(names)) != len(names):
        raise PlanningError("subagent names must be unique")
    results = {}

    def one(spec):
        if budget is not None:
            budget.check_headroom()
        started = time.time()
        try:
            value = runner(spec)
            return {"name": spec.name, "goal": spec.goal,
                    "status": "done", "result": value
                    if _jsonable(value) else repr(value)[:500],
                    "seconds": round(time.time() - started, 3)}
        except Exception as exc:
            return {"name": spec.name, "goal": spec.goal,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                    "seconds": round(time.time() - started, 3)}

    parallel = max(1, min(int(parallel), 8))
    if parallel == 1 or fail_fast:
        for spec in specs:
            entry = one(spec)
            results[spec.name] = entry
            if fail_fast and entry["status"] == "failed":
                break
    else:
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            for entry in pool.map(one, specs):
                results[entry["name"]] = entry
    return {"results": results,
            "ok": all(r["status"] == "done" for r in results.values())
            and len(results) == len(specs)}
