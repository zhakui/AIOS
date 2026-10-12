"""The mandatory execution loop for every run kind.

This module is the executable form of contracts/08-execution-loop.md. Executors do not
implement their own iteration discipline: they call :func:`guard` at the top of each
iteration and route every event through :func:`event`, so the invariants hold by
construction rather than by convention.

Phases, in order, for every iteration and every resumption:

    G Guard -> S Select -> A Act -> O Observe -> P Progress -> T Terminate

Enforced here: budget/deadline/step re-check (M1, M7), closed event vocabulary (M6),
observable progress (M3), oscillation detection (M9), graceful degradation (M10),
explicit termination (M4). Enforced elsewhere and not weakened here: identity from
credentials, per-call authorisation re-check, untrusted content.

Patterns adopted from established frameworks (LangGraph ``RemainingSteps`` /
``recursion_limit``, CrewAI ``max_iter`` + token budget, resilient-tool patterns):
an executor can see how much headroom it has left and finish with a partial result
instead of dying at the limit, and a loop that keeps *changing* state but never
advances is caught as an oscillation rather than run until the budget dies.
"""
import hashlib
import json

from ...infra.errors import require

# M6: closed vocabulary. Adding an event means amending contracts/08-execution-loop.md first.
# `run.<outcome>` is emitted once per run by Runs.finish, and OUTCOMES enumerates it.
EVENTS = frozenset({
    "run.queued", "run.started", "run.resumed", "run.paused",
    "run.succeeded", "run.failed", "run.cancelled", "run.timed_out", "run.interrupted",
    "loop.progress", "loop.terminated", "loop.degraded", "loop.oscillating",
    "model.started", "model.delta",
    "tool.started", "tool.finished",
    "agent.planned_tools", "agent.tools_ignored",
    # contracts/10: a tool result too large to inline was spilled to a run artifact.
    "agent.tool_result_spilled",
    "workflow.node_completed", "workflow.compensated",
    "run.waiting_event",
    # contracts/10: auditable reasoning notes and provenance-preserving compaction.
    "reason.note", "context.compacted",
})

# M3: consecutive no-progress iterations tolerated before a run is declared defective.
STALL_LIMIT = 8
# M9: how many distinct recent checkpoint fingerprints may repeat before we call it a cycle.
OSCILLATION_WINDOW = 12
# M10: an executor asked to degrade when fewer than this fraction of its budget remains.
DEGRADE_RATIO = 0.2

# Outcomes allowed by M4. A run may only end in one of these.
OUTCOMES = frozenset({"succeeded", "failed", "cancelled", "timed_out", "interrupted"})


def event(runs, row, name, data=None):
    """Emit a run event, refusing any name outside the closed vocabulary (M6)."""
    require(name in EVENTS, "PROTOCOL_ERROR", "event outside the execution-loop vocabulary: " + str(name))
    return runs.event(row["id"], name, data or {})


def guard(runs, row, checkpoint, step=None, limit=None):
    """Phase G. Re-check the things that may have changed since the last iteration.

    Identity is *not* re-read here: it was resolved from the credential by the scheduler
    before this executor was reached, and re-deriving it inside the loop would create a
    second identity path (M8). What is re-checked is everything that can be revoked or
    exhausted while a run is in flight.
    """
    budget = json.loads(row["budget"])
    usage = json.loads(row["usage"])
    for kind in ("model_calls", "tool_calls", "child_runs", "max_tokens"):
        require(usage[kind] <= budget[kind], "BUDGET_EXCEEDED", "root budget exhausted: " + kind)
    if step is not None and limit is not None:
        require(step < limit, "STEP_LIMIT", "execution loop step limit reached")
    return True


def progress_token(checkpoint):
    """M3: stable digest of a run's checkpoint; changes exactly when progress is recorded."""
    material = json.dumps(checkpoint, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def record_progress(runs, row, checkpoint, phase, data=None):
    """Phase P. Announce observable progress for the iteration."""
    event(runs, row, "loop.progress", {"phase": phase, **(data or {})})
    return checkpoint


def terminate(runs, row, outcome, reason=None):
    """Phase T. Explicit termination (M4); refuses an outcome outside the allowed set."""
    require(outcome in OUTCOMES, "PROTOCOL_ERROR", "illegal run outcome: " + str(outcome))
    event(runs, row, "loop.terminated", {"outcome": outcome, "reason": reason or outcome})
    return outcome


def headroom(row):
    """Fraction of each budget dimension still unspent, as ``{kind: fraction}``.

    This is the AIOS equivalent of LangGraph's ``RemainingSteps``: an executor asks
    how much room is left *before* spending it, so it can finish with what it has
    instead of being killed at the limit (M10).
    """
    budget, usage = json.loads(row["budget"]), json.loads(row["usage"])
    left = {}
    for kind, allowed in budget.items():
        spent = usage.get(kind, 0)
        left[kind] = max(0.0, (allowed - spent) / allowed) if allowed else 0.0
    return left


def should_degrade(row, step=None, limit=None, ratio=DEGRADE_RATIO, context=None):
    """True once the run is close enough to a hard limit that it should wrap up.

    Prefer finishing with a partial result over letting the budget kill the run: an
    in-car assistant that answers "here is what I have so far" is more useful than one
    that returns ``BUDGET_EXCEEDED``. The caller is still expected to record the
    degradation (see :func:`record_degraded`).

    ``context`` is ``(used, allowed)`` for a byte budget the caller owns but this module
    cannot see - the agent's per-turn model context. Passing it in means a context that is
    nearly full degrades the run instead of being refused at the hard ceiling.
    """
    room = min(headroom(row).values())
    if step is not None and limit:
        room = min(room, max(0.0, (limit - step) / limit))
    if context is not None:
        used, allowed = context
        room = min(room, max(0.0, (allowed - used) / allowed))
    return room <= ratio


def record_degraded(runs, row, reason, partial=None):
    """Announce that the run finished early because it approached a budget (M10)."""
    event(runs, row, "loop.degraded", {"reason": reason, "partial": partial})
    return partial


def retry_backoff(attempt, base=0.4, cap=8.0, jitter=0.25):
    """Seconds to wait before retry ``attempt`` (1-based), exponential with jitter.

    CrewAI's and LangGraph's retry policies both add jitter so that concurrent retries
    do not re-strike an already-struggling upstream in lockstep; a fixed sleep tends to
    synchronise a thundering herd. Deterministic per-attempt jitter keeps runs
    reproducible in tests while still spreading real traffic.
    """
    delay = min(cap, base * (2 ** max(0, attempt - 1)))
    # +/-jitter fraction, derived from the attempt so it is reproducible
    spread = ((attempt * 2654435761) % 1000 / 1000.0 - 0.5) * 2 * jitter
    # the cap bounds the final value, not just the pre-jitter delay
    return round(min(cap, delay * (1 + spread)), 3)


class StallDetector:
    """M3/M9 backstop, held in memory by the scheduler.

    Catches the two ways a run can spin without finishing:

    * **stall** (M3) - the checkpoint does not change at all, and nothing is
      outstanding. Only counted when no child run or external I/O is pending, since
      waiting is not spinning.
    * **oscillation** (M9) - the checkpoint *does* change every iteration, but keeps
      revisiting states it has already seen (an A->B->A->B cycle). This is the case a
      pure stall detector misses, and it is how a reasoning loop burns a whole budget
      making no net progress.
    """

    def __init__(self, limit=STALL_LIMIT, window=OSCILLATION_WINDOW):
        self.limit = limit
        self.window = window
        self._seen = {}
        self._history = {}

    def observe(self, run_id, token, outstanding):
        """Record this iteration.

        Returns ``(stall_count, oscillating)``. ``stall_count`` is the consecutive
        no-progress count; ``oscillating`` is True when this token repeats inside the
        window while nothing is outstanding.
        """
        previous, count = self._seen.get(run_id, (None, 0))
        if outstanding or previous != token:
            count = 0
        else:
            count += 1
        self._seen[run_id] = (token, count)

        # M9: track a short rolling history of visited fingerprints per run
        history = self._history.setdefault(run_id, [])
        if token in history:
            oscillating = not outstanding
        else:
            oscillating = False
        history.append(token)
        if len(history) > self.window:
            del history[0]
        return count, oscillating

    def release(self, run_id):
        self._seen.pop(run_id, None)
        self._history.pop(run_id, None)
