"""Durable tenant-scoped run scheduler shared by models, tools, RAG and agents."""
import copy
import json
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from ...infra.states import TERMINAL
from ...infra.catalog import RUN_KIND_PERMISSIONS as PERMISSIONS
from ...infra.errors import AiosError, integer, require, text
from ...infra.trace import trace
from .loop import STALL_LIMIT, StallDetector, awaiting_retry, progress_token
from ...policy import digest, permit, uid, state_budget
from ...infra.manifest import MAX_ACTIVE_RUNS, QUEUE_LIMIT
from ...infra.database.store import encode

WAIT = object()
# `model_calls` is deliberately not a small number. A run is bounded by the work it
# actually does, and an arbitrary round cap rejected legal work (an agent that needed 20
# turns simply failed). It is a backstop against a runaway loop, not a budget policy.
#
# `max_tokens` has no default limit either, in the only sense that is honest here: a run
# cannot spend more than `model_calls x the ceiling`, so a budget sitting at that product is
# unreachable and behaves exactly as "no cap". 131072 x 1024 = 134217728. It cannot be
# smaller than that, because a call that declares no `max_tokens` reserves the whole
# ceiling - a tighter budget would cap rounds at one and silently contradict `model_calls`.
#
# Both are settable through the SDK and the install manifest: `budget.model_calls` and
# `budget.max_tokens` on run.submit / agent.run / workflow.run. `timeout_ms` is the
# wall-clock bound; the token budget is a money bound an admin may tighten, not a cap the
# platform imposes.
DEFAULTS = {"model_calls": 1024, "tool_calls": 32, "child_runs": 32,
            "max_tokens": 134217728, "timeout_ms": 120000}

# The budget dimensions a chain carries across its links. `timeout_ms` is deliberately not
# one of them: wall-clock is bounded by `chain.deadline_at`, not by re-granting each link
# another timeout window. The executor reads the same tuple when it builds a successor.
CHAIN_BUDGET_KEYS = ("model_calls", "tool_calls", "child_runs", "max_tokens")

# Defaults for the orchestration definition. They live here as well as in the validator
# because the worst-case child count has to be computed before a run is inserted - an
# orchestration that cannot possibly fit its own budget should fail at submission, not
# halfway through, after the user has paid for planning.
ORCHESTRATOR_DEFAULTS = {"max_steps": 5, "max_replans": 1, "max_step_attempts": 2}
ORCHESTRATOR_CHAIN_FIELDS = {"chain_id", "index", "max_runs", "deadline_at", "budget_cap",
                             "spent", "replans", "steps_done", "history",
                             "definition_digest"}

# Run history is bounded per application for the life of the installation, not per unit of
# concurrency. It still bounds storage - that is its purpose - but hitting it evicts the
# oldest terminal work rather than refusing, so one client filling the history cannot lock
# every other client out until an operator intervenes.
RUN_HISTORY_CAP = 512

# How many events one run tree may keep.
#
# The `runs` table is bounded per installation by `RUN_HISTORY_CAP`, but its event log
# was not bounded at all: every step of every run wrote a row, and a run that took
# thirty steps wrote thirty rows that outlived the run itself. An installation that
# ran a few hundred long runs accumulated a hundred thousand event rows, all of them
# counted against the installation's state budget - so the budget was consumed by
# history nobody could read, and a long-lived installation eventually refused its own
# writes.
#
# The cap is per tree, and it keeps the *newest* events: a run's trace is read forwards
# from a cursor, so the events that explain how a run ended are the ones worth keeping.
RUN_EVENT_CAP = 200


class Runs:
    def __init__(self, platform):
        self.platform = platform
        self.core = platform.core
        self.store = self.core.store
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="aios-tool")
        self.jobs = {}
        self.stalls = StallDetector(STALL_LIMIT)
        self.last_owner = None

    def row(self, app, run_id):
        text(run_id, "run_id", 128)
        row = self.store.db.execute("SELECT * FROM runs WHERE id=? AND user_id=?", (run_id, app["user_id"])).fetchone()
        # A run is readable by its owner, and by the installation that triggered it - a
        # capability executes under the provider's identity but belongs to whoever asked
        # for it. Read-only: nothing here changes what the run is allowed to do.
        require(row is not None and (row["owner"] == app["id"] or
                json.loads(row["authority"]).get("requester") == app["id"]),
                "NOT_FOUND", "run not found")
        return row

    def context(self, row):
        app = self.core._resolve_app(row["owner"], row["user_id"])
        authority = json.loads(row["authority"])
        require(app["token_hash"] == authority["credential_hash"], "REVOKED", "run credential rotated")
        app["grants"] = sorted(set(app["grants"]) & set(authority["grants"]))
        services = set(app["manifest"]["resources"].get("network", {}).get("services", [])) & set(authority["services"])
        app["manifest"]["resources"].setdefault("network", {})["services"] = sorted(services)
        if PERMISSIONS[row["kind"]]:
            permit(app, PERMISSIONS[row["kind"]])
        if row["session_id"]:
            self.core.sessions.active(app, row["session_id"])
        app["_run_id"] = row["id"]
        app["_root_id"] = row["root_id"]
        root = self.store.db.execute("SELECT kind,request FROM runs WHERE id=?", (row["root_id"],)).fetchone()
        app["_read_only"] = root["kind"] == "evaluation" or json.loads(root["request"]).get("_replay_readonly", False)
        for name in ("_team_id", "_role"):
            if name in authority:
                app[name] = authority[name]
        return app

    def _evict_history(self, app, room):
        """Free at least ``room`` run-history slots, oldest terminal work first.

        The cap is a per-application *lifetime* bound, not a concurrency budget. Refusing
        outright meant that one long-lived process could fill the history and then refuse
        every other client forever - the holder had to notice and clean up, and a client
        that treated the 429 as rate-limiting would retry indefinitely and never succeed.

        Two rules keep this from destroying anything worth keeping:

        * **Whole trees only.** A run is forgotten through `forget`, which cascades over
          `root_id`. Evicting one member of a live tree would leave a hole in a run the
          caller is still watching, so a tree is eligible only when every run in it is
          terminal.
        * **Never live work.** Anything not terminal is skipped, and if nothing is
          evictable the caller still gets `QUOTA_EXCEEDED` - the cap still bounds storage,
          it just stops being a denial-of-service lever.

        Returns how many trees were dropped.
        """
        dropped = 0
        while dropped < room:
            candidates = self.store.db.execute(
                "SELECT id FROM runs WHERE owner=? AND user_id=? AND parent_id IS NULL "
                "AND state IN ('succeeded','failed','cancelled','timed_out','interrupted') "
                "ORDER BY created ASC", (app["id"], app["user_id"])).fetchall()
            if not candidates:
                return dropped
            # An explicit flag rather than the `for`/`else` this used to rely on.
            #
            # The `else` branch of a `for` runs when the loop ends *without* a `break`,
            # and the loop had two ways to end: `break` (enough room) and falling
            # through (every candidate was skipped). The comment on the `else` said
            # "every remaining candidate was skipped" - but that was only true because
            # the `break` was the only other exit. It was correct, and it was correct
            # by a coincidence of control flow: a reader who added a third `continue`
            # path, or moved the `break`, would change the meaning without being able
            # to see it from the `else` alone.
            #
            # The flag says what the `else` meant. `skipped_all` is set whenever a
            # candidate could not be evicted, and the loop stops as soon as a whole
            # pass produced no eviction at all - because another pass over the same
            # candidates would skip them again.
            skipped_all = True
            for candidate in candidates:
                if dropped >= room:
                    break
                live = self.store.db.execute(
                    "SELECT COUNT(*) FROM runs WHERE root_id=? AND state NOT IN "
                    "('succeeded','failed','cancelled','timed_out','interrupted')",
                    (candidate["id"],)).fetchone()[0]
                if live:
                    # A root that finished while its children are still running is not
                    # evictable; skip it rather than failing the whole sweep.
                    continue
                owner, user = app["id"], app["user_id"]
                try:
                    freed = self.store.db.execute(
                        "SELECT COUNT(*) FROM runs WHERE root_id=?",
                        (candidate["id"],)).fetchone()[0]
                    self.forget(app, candidate["id"])
                except AiosError:
                    # `RESOURCE_BUSY` means an external worker is still finishing. Leave it.
                    continue
                # Written *after* the forget, and directly rather than through `event()`:
                # the cascade deletes `run_events WHERE root_id=?`, so a row written first
                # is erased by the operation it records, while `event()` cannot write
                # afterwards because it resolves a run row that no longer exists. A silent
                # deletion is how history disappears without anyone noticing.
                self.store.db.execute(
                    "INSERT INTO run_events(run_id,root_id,owner,user_id,type,data,created)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (candidate["id"], candidate["id"], owner, user, "run.evicted",
                     encode({"owner": owner, "reason": "run history cap",
                             "freed": freed}), time.time()))
                self.store.db.execute(
                    "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE "
                    "SET value=CAST(CAST(value AS INTEGER)+? AS TEXT)",
                    ("history.evicted."+owner, "1", 1))
                dropped += 1
                skipped_all = False
            if skipped_all:
                # Every candidate was skipped; another pass over the same rows would
                # skip them again, so there is nothing more to free here.
                return dropped
        return dropped

    def submit(self, app, kind, request, parent=None, label=None):
        require(kind in PERMISSIONS, "NOT_SUPPORTED", "unsupported run kind")
        if PERMISSIONS[kind]:
            permit(app, PERMISSIONS[kind])
        if kind == "orchestrator":
            # The root never calls a model itself, but every child it starts is an Agent
            # run. Checking both here turns a missing manifest grant into a submission
            # error instead of a run that fails after paying for its planner.
            permit(app, "agent.run", "ai.generate")
        require(isinstance(request, dict) and len(encode(request).encode()) <= 262144, "INVALID_ARGUMENT", "invalid run request")
        request = copy.deepcopy(request)
        # No run request may carry a reserved (underscore-prefixed) field.
        #
        # It used to be allowed for a *child* run, on the reasoning that a child is
        # built by the platform and not by the caller. But the field it protects is
        # `_replay_readonly`, and it is read off the *root* run's request - so the
        # protection depended on the root being checked, while a caller who could get
        # a child request built with the field would find the read-only mark set on a
        # root it does not control. The check is now unconditional: the platform
        # builds child requests itself and has no use for a reserved field in them.
        require(not any(k.startswith("_") for k in request), "INVALID_ARGUMENT", "reserved run request field")
        if kind == "orchestrator":
            self._orchestrator_shape(request, parent)
        key = text(request.pop("idempotency_key", None) if not parent else f"child:{parent['id']}:{label}:{parent['generation']}", "idempotency_key", 128)
        fingerprint = digest([kind, request])
        # The idempotency check and the insert have to be one step, or two callers with
        # the same key both see "new" and both insert. The second one used to fail on the
        # primary key with a bare `UNIQUE constraint failed`, which names neither the run
        # the caller asked for nor the fact that it already existed. The check is
        # repeated under the lock immediately before the insert - the same shape
        # `AIRuntime.submit` uses for tasks.
        with self.store.lock:
            old = self.store.db.execute("SELECT * FROM runs WHERE owner=? AND user_id=? AND request_key=?", (app["id"], app["user_id"], key)).fetchone()
            if old:
                require(old["fingerprint"] == fingerprint, "CONFLICT", "run idempotency key changed")
                return self.view(app, old)
        count = self.store.db.execute("SELECT COUNT(*) FROM runs WHERE owner=?", (app["id"],)).fetchone()[0]
        if count >= RUN_HISTORY_CAP:
            self._evict_history(app, count - RUN_HISTORY_CAP + 1)
            count = self.store.db.execute(
                "SELECT COUNT(*) FROM runs WHERE owner=?", (app["id"],)).fetchone()[0]
        require(count < RUN_HISTORY_CAP, "QUOTA_EXCEEDED",
                "run history full of %d live runs; none can be evicted"
                % RUN_HISTORY_CAP)
        policy = app["manifest"]["resources"].get("ai", {})
        if not parent:
            queued = self.store.db.execute("SELECT COUNT(*) FROM runs WHERE owner=? AND parent_id IS NULL AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted')", (app["id"],)).fetchone()[0]
            require(queued < policy.get("queue_limit", QUEUE_LIMIT)
                    + policy.get("max_active_runs", MAX_ACTIVE_RUNS),
                    "QUOTA_EXCEEDED", "root run queue full")
        budget_request = request.get("budget", {})
        require(isinstance(budget_request, dict) and set(budget_request) <= set(DEFAULTS), "INVALID_ARGUMENT", "invalid run budget")
        budget = {k: integer(budget_request.get(k, policy.get(k, default)), k, 1, policy.get(k, default)) for k, default in DEFAULTS.items()}
        now = time.time()
        if kind == "orchestrator":
            # The worst case is computed from the definition, not from the plan: the plan
            # is model output and arrives after the run is admitted. Refusing here turns
            # "the plan needs more child runs than the application ever granted" into a
            # submission error instead of a mid-run BUDGET_EXCEEDED.
            worst = self._orchestrator_worst_case(request["definition"])
            require(worst <= budget["child_runs"], "INVALID_ARGUMENT",
                    "orchestration can need %d child runs but child_runs is %d; "
                    "raise budget.child_runs or lower max_steps/max_replans"
                    % (worst, budget["child_runs"]))
            chain = request.get("chain")
            if chain is not None:
                self._orchestrator_chain_check(chain, request["definition"], budget, policy, now)
            else:
                built = self._orchestrator_chain_bootstrap(request["definition"], budget, now)
                if built is not None:
                    # Built after the fingerprint on purpose: a caller replaying the same
                    # initial request does not send a chain, so the fingerprint it computes
                    # stays comparable. The stored request is the complete successor input.
                    request["chain"] = built
        run_id = "run." + uid()
        root_id = parent["root_id"] if parent else run_id
        deadline = min(parent["deadline"], now + budget["timeout_ms"] / 1000) if parent else now + budget["timeout_ms"] / 1000
        session_id = request.get("session_id") if not parent else None
        checkpoint = {"stage": "new"}
        initial_refs = [{"kind": "permission", "id": PERMISSIONS[kind]}] if PERMISSIONS[kind] else []
        if session_id:
            permit(app, "ai.session")
            prompt = request.get("prompt", request.get("question", request.get("input", "")))
            prompt = prompt if isinstance(prompt, str) and prompt else encode(prompt)
            checkpoint["session_messages"] = self.core.sessions.prepare(app, session_id, prompt)
            initial_refs += [ref for message in checkpoint["session_messages"] for ref in message.get("refs", [])]
        profile = request.get("profile", "background" if app["state"] == "background" else "foreground")
        require(profile in ("interactive", "foreground", "background", "idle"), "INVALID_ARGUMENT", "invalid run profile")
        require(app["state"] != "background" or profile in ("background", "idle"), "STATE_RESTRICTED", "background priority escalation denied")
        authority = {"credential_hash": app["token_hash"], "grants": app["grants"],
                     "services": app["manifest"]["resources"].get("network", {}).get("services", [])}
        for name in ("_team_id", "_role"):
            if name in app:
                authority[name] = app[name]
        if app.get("_requester_id"):
            authority["requester"] = app["_requester_id"]
        if parent:
            self.consume(parent, "child_runs", 1)
        state_budget(self.store, app, len(encode(request).encode()) + len(encode(checkpoint).encode()))
        # The insert re-checks the key under the lock, so the check above and the insert
        # that depends on it are one step. Whoever loses the race is handed the run the
        # winner created, rather than a bare constraint violation.
        with self.store.lock:
            clash = self.store.db.execute(
                "SELECT * FROM runs WHERE owner=? AND user_id=? AND request_key=?",
                (app["id"], app["user_id"], key)).fetchone()
            if clash is not None:
                require(clash["fingerprint"] == fingerprint, "CONFLICT",
                        "run idempotency key changed")
                return self.view(app, clash)
            self.store.db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                run_id, app["id"], app["user_id"], session_id, parent["id"] if parent else None, root_id,
                kind, key, fingerprint, encode(request), encode(authority), "queued", encode(checkpoint), None, None,
                encode(initial_refs), encode(budget), encode({k: 0 for k in DEFAULTS}), profile, now, now, deadline, 0))
        if session_id:
            self.core.sessions.reserve(app, session_id, run_id)
        self.event(run_id, "run.queued", {"kind": kind, "parent_id": parent["id"] if parent else None, "label": label})
        # A new run is work the scheduler should pick up now, not at the next interval.
        # The caller is usually waiting for this run, and the interval was the whole of
        # the latency it had to wait through.
        self.core.wake()
        return self.get(app, run_id)

    @staticmethod
    def _orchestrator_shape(request, parent):
        """The structural part of an orchestration check that needs no validator import.

        `agent.definitions` imports `runs.split`, which imports this package, so importing
        the full validator here would be a cycle. The full definition check runs in the
        router and in the bus; this is what a generic `run.submit(kind="orchestrator")`
        must satisfy before a durable run row exists.
        """
        require(parent is None, "INVALID_ARGUMENT", "an orchestrator run cannot be nested")
        require("session_id" not in request, "NOT_SUPPORTED",
                "orchestration does not accept a session")
        require("orchestrator_id" not in request, "NOT_SUPPORTED",
                "orchestration definitions are inline")
        definition = request.get("definition")
        require(isinstance(definition, dict), "INVALID_ARGUMENT",
                "an orchestrator run requires an inline definition")
        require("input" in request, "INVALID_ARGUMENT",
                "an orchestrator run requires an input")
        text(definition.get("planner_agent_id"), "planner_agent_id", 128)
        text(definition.get("reviewer_agent_id"), "reviewer_agent_id", 128)
        workers = definition.get("worker_agent_ids")
        require(isinstance(workers, list) and 1 <= len(workers) <= 8, "INVALID_ARGUMENT",
                "worker_agent_ids must list 1..8 agents")
        for worker in workers:
            text(worker, "worker_agent_id", 128)
        integer(definition.get("max_steps", ORCHESTRATOR_DEFAULTS["max_steps"]),
                "max_steps", 1, 16)
        integer(definition.get("max_replans", ORCHESTRATOR_DEFAULTS["max_replans"]),
                "max_replans", 0, 4)
        integer(definition.get("max_step_attempts", ORCHESTRATOR_DEFAULTS["max_step_attempts"]),
                "max_step_attempts", 1, 3)
        points = definition.get("approval_points", [])
        require(isinstance(points, list) and all(isinstance(point, str) for point in points)
                and len(points) <= 3 and set(points) <= {"plan", "step", "final"},
                "INVALID_ARGUMENT", "approval_points must be a subset of plan/step/final")
        chain = definition.get("chain")
        if chain is not None:
            require(isinstance(chain, dict)
                    and set(chain) <= {"enabled", "max_runs", "deadline_ms"},
                    "INVALID_ARGUMENT", "unknown chain field")
            require(isinstance(chain.get("enabled"), bool), "INVALID_ARGUMENT",
                    "chain.enabled must be boolean")
            if chain["enabled"]:
                require({"max_runs", "deadline_ms"} <= set(chain), "INVALID_ARGUMENT",
                        "an enabled chain requires max_runs and deadline_ms")
                integer(chain["max_runs"], "chain.max_runs", 1, 8)
                integer(chain["deadline_ms"], "chain.deadline_ms", 60000, 86400000)
            else:
                require(set(chain) == {"enabled"}, "INVALID_ARGUMENT",
                        "a disabled chain must not carry limits")

    @staticmethod
    def _orchestrator_worst_case(definition):
        steps = integer(definition.get("max_steps", ORCHESTRATOR_DEFAULTS["max_steps"]),
                        "max_steps", 1, 16)
        replans = integer(definition.get("max_replans", ORCHESTRATOR_DEFAULTS["max_replans"]),
                          "max_replans", 0, 4)
        attempts = integer(
            definition.get("max_step_attempts", ORCHESTRATOR_DEFAULTS["max_step_attempts"]),
            "max_step_attempts", 1, 3)
        return steps * attempts * 2 + replans * steps + 4

    @staticmethod
    def _orchestrator_chain_bootstrap(definition, budget, now):
        chain = definition.get("chain")
        if not isinstance(chain, dict) or not chain.get("enabled"):
            return None
        max_runs = integer(chain["max_runs"], "chain.max_runs", 1, 8)
        deadline_ms = integer(chain["deadline_ms"], "chain.deadline_ms", 60000, 86400000)
        return {"chain_id": "chain." + uid(), "index": 0, "max_runs": max_runs,
                "deadline_at": now + deadline_ms / 1000,
                "budget_cap": {key: budget[key] for key in CHAIN_BUDGET_KEYS},
                "spent": {key: 0 for key in CHAIN_BUDGET_KEYS},
                "replans": 0, "steps_done": 0, "history": [],
                "definition_digest": digest(definition)}

    @staticmethod
    def _orchestrator_chain_check(chain, definition, budget, policy, now):
        """Validate a successor request. The chain is state, not an authority source.

        Every link is still admitted by the same manifest clamp as a fresh run, so a
        forged `budget_cap` cannot buy more than the installation grants. What is checked
        here is internal consistency: a chain that claims to continue another must agree
        on the definition and the chain ceiling, and its remaining budget must not exceed
        what it says it has left.
        """
        require(isinstance(chain, dict) and set(chain) <= ORCHESTRATOR_CHAIN_FIELDS,
                "INVALID_ARGUMENT", "invalid chain state")
        require(ORCHESTRATOR_CHAIN_FIELDS <= set(chain), "INVALID_ARGUMENT",
                "incomplete chain state")
        chain_def = definition.get("chain") or {}
        require(chain_def.get("enabled") is True, "INVALID_ARGUMENT",
                "a chain was supplied but chaining is disabled")
        chain_id = text(chain.get("chain_id"), "chain_id", 128)
        require(chain_id.startswith("chain."), "INVALID_ARGUMENT",
                "chain_id must be platform-generated")
        max_runs = integer(chain_def.get("max_runs"), "chain.max_runs", 1, 8)
        require(type(chain.get("max_runs")) is int and chain["max_runs"] == max_runs,
                "CONFLICT", "chain max_runs disagrees with the definition")
        index = integer(chain.get("index"), "chain.index", 1, 7)
        require(index < max_runs, "CONFLICT", "chain index exceeds max_runs")
        require(chain.get("definition_digest") == digest(definition), "CONFLICT",
                "a successor must carry the same orchestration definition")
        deadline_ms = integer(chain_def.get("deadline_ms"), "chain.deadline_ms", 60000, 86400000)
        deadline_at = chain.get("deadline_at")
        require(isinstance(deadline_at, (int, float)) and not isinstance(deadline_at, bool)
                and now < deadline_at <= now + deadline_ms / 1000, "INVALID_ARGUMENT",
                "invalid chain deadline")
        cap, spent = chain.get("budget_cap"), chain.get("spent")
        require(isinstance(cap, dict) and set(cap) == set(CHAIN_BUDGET_KEYS),
                "INVALID_ARGUMENT", "chain.budget_cap must name every budget dimension")
        require(isinstance(spent, dict) and set(spent) == set(CHAIN_BUDGET_KEYS),
                "INVALID_ARGUMENT", "chain.spent must name every budget dimension")
        for key in CHAIN_BUDGET_KEYS:
            ceiling = max(1, policy.get(key, DEFAULTS[key]))
            value = integer(cap[key], "chain.budget_cap." + key, 1, ceiling)
            used = integer(spent[key], "chain.spent." + key, 0, value)
            require(budget[key] <= max(1, value - used), "INVALID_ARGUMENT",
                    "a successor budget exceeds the chain's remaining %s" % key)
        integer(chain.get("replans"), "chain.replans", 0,
                definition.get("max_replans", ORCHESTRATOR_DEFAULTS["max_replans"]))
        integer(chain.get("steps_done"), "chain.steps_done", 0,
                definition.get("max_steps", ORCHESTRATOR_DEFAULTS["max_steps"]))
        history = chain.get("history")
        require(isinstance(history, list) and len(history) <= 16, "INVALID_ARGUMENT",
                "chain.history must be a list of at most 16 steps")
        for step in history:
            require(isinstance(step, dict) and set(step) == {"id", "agent_id", "summary"},
                    "INVALID_ARGUMENT", "invalid chain.history item")
            text(step["id"], "chain.history.id", 64)
            text(step["agent_id"], "chain.history.agent_id", 128)
            require(isinstance(step["summary"], str) and len(step["summary"]) <= 2048,
                    "INVALID_ARGUMENT", "chain.history.summary must be at most 2048 characters")
        require(len(encode(history).encode()) <= 16384, "INVALID_ARGUMENT",
                "chain.history exceeds 16 KiB")

    def view(self, app, row):
        # The requester already proved the capability permission to start this run; asking
        # them to also hold the run kind's permission just to read the answer adds nothing.
        is_requester = json.loads(row["authority"]).get("requester") == app["id"]
        if is_requester:
            # The result was produced under the owner's authority, so its provenance is
            # the owner's to satisfy. Re-checking it against the requester's grants would
            # redact the answer the capability just computed for them.
            owner = self.core._resolve_app(row["owner"], row["user_id"])
        else:
            owner = app
            if PERMISSIONS[row["kind"]]:
                permit(app, PERMISSIONS[row["kind"]])
        refs = json.loads(row["refs"])
        valid = self.platform.refs_valid(owner, refs)
        return {"id": row["id"], "installation_id": row["owner"], "session_id": row["session_id"],
                "parent_id": row["parent_id"], "root_id": row["root_id"], "kind": row["kind"], "state": row["state"],
                "result": json.loads(row["result"]) if row["result"] and valid else None,
                "error": json.loads(row["error"]) if row["error"] else None, "redacted": not valid,
                "usage": json.loads(row["usage"]), "budget": json.loads(row["budget"]),
                "created": row["created"], "updated": row["updated"], "deadline": row["deadline"]}

    def get(self, app, run_id):
        return self.view(app, self.row(app, run_id))

    def tree(self, app, run_id):
        """One read-only call that answers "what ran, and where".

        Nothing outside the engine could answer that before. `list` returns roots only and
        excludes children; `view` deliberately omits the checkpoint; and the events a DAG
        emits cannot tell a node skipped because its `when` was false from one that has not
        been reached yet - the skip writes a checkpoint entry and emits nothing
        (executors/workflow.py:134-137). So a console had to infer, and inferring that
        distinction wrong is worse than not showing it.

        This reads the same rows the engine reads and reports them: every run in the tree,
        the label it was dispatched with, and - for a workflow - each node's exact state.
        Read-only: it starts nothing and mutates nothing.
        """
        root = self.row(app, run_id)
        if PERMISSIONS[root["kind"]]:
            permit(app, PERMISSIONS[root["kind"]])
        root_id = root["root_id"] or root["id"]
        rows = self.store.db.execute(
            "SELECT * FROM runs WHERE root_id=? AND owner=? AND user_id=? ORDER BY created",
            (root_id, root["owner"], root["user_id"])).fetchall()

        # The label a child was dispatched with only exists on its `run.queued` event
        # ("node-read-1", "call-2-0", "compensate-write"); the runs table has no such
        # column. Without it a tree shows bare ids and is unreadable.
        labels = {}
        for event in self.store.db.execute(
                "SELECT run_id,data FROM run_events WHERE root_id=? AND type='run.queued'"
                " AND owner=? AND user_id=?", (root_id, root["owner"], root["user_id"])):
            data = json.loads(event["data"])
            if data.get("label"):
                labels[event["run_id"]] = data["label"]

        nodes = []
        completion_order, failure = [], None
        if root["kind"] == "workflow":
            checkpoint = json.loads(root["checkpoint"] or "{}")
            completion_order = list(checkpoint.get("completion_order", []))
            failure = checkpoint.get("failure")
            # The DAG shape comes from the registered asset, not from the run's request
            # (which holds only `input`), so a node that never ran is still listed.
            definition = self._workflow_definition(app, root)
            states = checkpoint.get("nodes") or {}
            for node in definition.get("nodes", []):
                name = node["id"]
                item = states.get(name) or {}
                nodes.append({
                    "name": name, "kind": node.get("kind"),
                    # Absent from `states` means the engine has not reached it yet, which is
                    # NOT the same as skipped. Reporting "pending" for both would be the lie
                    # this method exists to avoid, so an absent node says so.
                    "state": item.get("state", "pending"),
                    "run_id": item.get("run_id"),
                    "attempt": item.get("attempt", 0),
                    "depends_on": list(node.get("depends_on", [])),
                    "conditional": "when" in node,
                    "compensates": "compensation" in node,
                    "max_attempts": node.get("max_attempts", 1),
                })
            # Failed first, then whatever else, so the eye lands on the break.
            nodes.sort(key=lambda n: (n["state"] != "failed", n["name"]))

        runs = []
        for r in rows:
            if PERMISSIONS[r["kind"]] and PERMISSIONS[r["kind"]] not in app["grants"]:
                continue  # a run of a kind this app may no longer read is not listed
            runs.append({"id": r["id"], "parent_id": r["parent_id"], "kind": r["kind"],
                         "state": r["state"], "label": labels.get(r["id"]),
                         "usage": json.loads(r["usage"]),
                         "error": json.loads(r["error"]) if r["error"] else None,
                         "created": r["created"], "updated": r["updated"]})
        return {"root": self.view(app, root), "runs": runs, "nodes": nodes,
                "completion_order": completion_order, "failure": failure}

    def _workflow_definition(self, app, row):
        """The registered DAG a workflow run is executing, or an empty shape."""
        try:
            asset = self.platform.resolve_workflow(app, json.loads(row["request"]).get("workflow_id"))
            return asset["definition"]
        except (AiosError, KeyError, ValueError, TypeError):
            # A missing, unreadable or malformed asset must not fail the whole tree read;
            # an empty node list is honest, a guess is not.
            return {"nodes": []}

    def list(self, app, params):
        limit = integer(params.get("limit", 50), "limit", 1, 100)
        rows = self.store.db.execute("SELECT * FROM runs WHERE owner=? AND user_id=? AND parent_id IS NULL ORDER BY created DESC LIMIT ?", (app["id"], app["user_id"], limit)).fetchall()
        return [self.view(app, row) for row in rows if PERMISSIONS[row["kind"]] is None or PERMISSIONS[row["kind"]] in app["grants"]]

    def event(self, run_id, kind, data):
        row = self.store.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row:
            self.store.db.execute("INSERT INTO run_events(run_id,root_id,owner,user_id,type,data,created) VALUES(?,?,?,?,?,?,?)",
                                  (run_id, row["root_id"], row["owner"], row["user_id"], kind, encode(data), time.time()))
            self._trim_events(row["root_id"])

    def _trim_events(self, root_id):
        """Keep the newest `RUN_EVENT_CAP` events of a run tree.

        The trim is scoped to the tree rather than the installation, so one noisy run
        cannot evict another run's history.

        The count comes first, and the delete only happens when the tree is over the
        cap. That order matters: a delete that names the rows to keep is one statement,
        but it is a *write* - and the database runs in `synchronous=FULL`, so every
        write is an fsync. Running the delete unconditionally made recording an event
        cost an fsync per event, which is exactly the cost the count avoided.
        """
        count = self.store.db.execute(
            "SELECT COUNT(*) FROM run_events WHERE root_id=?", (root_id,)).fetchone()[0]
        if count <= RUN_EVENT_CAP:
            return
        # The oldest rows go first: a trace is read forwards from a cursor, so the
        # events that explain how a run ended are the ones worth keeping.
        self.store.db.execute(
            "DELETE FROM run_events WHERE root_id=? AND seq <= ("
            "  SELECT MAX(seq)-? FROM run_events WHERE root_id=?)",
            (root_id, RUN_EVENT_CAP, root_id))

    def events(self, app, params):
        row = self.row(app, params.get("run_id"))
        self.view(app, row)
        cursor = integer(params.get("cursor", 0), "cursor", 0, 2**63 - 1)
        rows = self.store.db.execute("SELECT * FROM run_events WHERE root_id=? AND owner=? AND user_id=? AND seq>? ORDER BY seq LIMIT 100", (row["root_id"], app["id"], app["user_id"], cursor)).fetchall()
        events = []
        for r in rows:
            child = self.store.db.execute("SELECT refs FROM runs WHERE id=?", (r["run_id"],)).fetchone()
            valid = child is not None and self.platform.refs_valid(app, json.loads(child[0]))
            events.append({"cursor": r["seq"], "run_id": r["run_id"], "type": r["type"], "data": json.loads(r["data"]) if valid else {"redacted": True}, "timestamp": r["created"]})
        # `first`/`last` describe the retained trace, not this page: a streaming caller
        # uses them to notice that the 200-event retention cap has dropped events it
        # asked for, rather than presenting a gap as a complete history.
        span = self.store.db.execute(
            "SELECT MIN(seq),MAX(seq) FROM run_events WHERE root_id=? AND owner=? AND user_id=?",
            (row["root_id"], app["id"], app["user_id"])).fetchone()
        return {"events": events, "cursor": rows[-1]["seq"] if rows else cursor,
                "first": span[0] or 0, "last": span[1] or 0}

    def consume(self, row, kind, amount):
        self.charge(row, {kind: amount})

    def charge(self, row, amounts, check_only=False):
        """Charge a run's root budget, refusing what does not fit.

        The check and the write are one step. They were not: the usage was read, the
        budget was compared against the copy that had just been read, and the new total
        was written back. Two runs sharing a root - which is the normal shape, since a
        child run charges its root - could both read the same usage, both decide there
        was room, and both write. The second write discarded the first, so the run was
        charged for one call and had paid for two, and a root could spend past its
        budget by exactly the amount two threads raced on.
        """
        with self.store.lock:
            root = self.store.db.execute("SELECT * FROM runs WHERE id=?", (row["root_id"],)).fetchone()
            require(root is not None and root["state"] not in TERMINAL, "INVALID_STATE", "root run ended")
            budget, usage = json.loads(root["budget"]), json.loads(root["usage"])
            for kind, amount in amounts.items():
                require(usage[kind] + amount <= budget[kind], "BUDGET_EXCEEDED", "root budget exhausted: " + kind)
                usage[kind] += amount
            if not check_only:
                self.store.db.execute("UPDATE runs SET usage=? WHERE id=?", (encode(usage), root["id"]))

    def settle(self, row, kind, reserved, actual):
        """Give back the difference between a reservation and what was actually spent.

        The reservation has to exist - a run that charges nothing up front and discovers
        the cost afterwards will happily fan out past its budget. But leaving the
        reservation standing makes `usage` a ceiling rather than a measurement, and for a
        reasoning model the gap is not small: a call reserving 100000 and answering in 3000
        reports 100000 forever.

        Clamped at zero because a provider reporting *more* than the ceiling it was given is
        a fact about the provider, not a licence to hand the run negative usage. Charging
        the excess would fail a run that the budget actually covered.
        """
        with self.store.lock:
            root = self.store.db.execute("SELECT * FROM runs WHERE id=?", (row["root_id"],)).fetchone()
            if root is None or root["state"] in TERMINAL:
                return 0
            usage = json.loads(root["usage"])
            refund = max(0, int(reserved) - int(actual))
            if refund <= 0:
                return 0
            usage[kind] = max(0, usage[kind] - refund)
            self.store.db.execute("UPDATE runs SET usage=? WHERE id=?", (encode(usage), root["id"]))
            return refund

    def save(self, row, checkpoint, state="running", refs=None):
        require(len(encode(checkpoint).encode()) <= 524288, "QUOTA_EXCEEDED", "run checkpoint too large")
        # A step is re-entered on every tick while it is still waiting for its model
        # call, so `save` is called with the same checkpoint over and over. Writing it
        # again anyway costs an fsync per call - and the database is in `synchronous=FULL`
        # mode - so a queue of twenty runs spent half the scheduler's time writing rows
        # that were already correct.
        #
        # The row is read once, and the write is issued only when something actually
        # changed. `updated` is deliberately not touched in that case: it means "this run
        # made progress", and a step that re-entered without progress did not.
        current = self.store.db.execute(
            "SELECT checkpoint,state,refs FROM runs WHERE id=?", (row["id"],)).fetchone()
        if current is None:
            return
        encoded = encode(checkpoint)
        checkpoint_changed = current["checkpoint"] != encoded
        state_changed = current["state"] != state
        refs_changed = False
        merged_refs = None
        if refs is not None:
            existing = json.loads(current["refs"])
            merged_refs = list({digest(r): r for r in existing + refs}.values())
            refs_changed = merged_refs != existing
        if not (checkpoint_changed or state_changed or refs_changed):
            return
        if checkpoint_changed:
            app_row = self.store.db.execute("SELECT manifest FROM apps WHERE id=?", (row["owner"],)).fetchone()
            if app_row:
                state_budget(self.store, {"id": row["owner"], "manifest": json.loads(app_row[0])},
                             len(encoded.encode()) - len(current["checkpoint"].encode()))
        if refs_changed:
            self.store.db.execute("UPDATE runs SET refs=? WHERE id=?", (encode(merged_refs), row["id"]))
        self.store.db.execute("UPDATE runs SET checkpoint=?,state=?,updated=? WHERE id=?", (encoded, state, time.time(), row["id"]))
        if state_changed and state == "queued":
            # A run put back into `queued` is runnable *now*, and the step that put it
            # there is the step that was about to return.
            #
            # Without this the scheduler went back to sleep for its whole interval with a
            # run waiting to be stepped, and the caller polling for the result saw nothing
            # until the interval expired. It is the same latency the wake-up mechanism was
            # introduced to remove, arriving from the other direction: a completion has to
            # wake the scheduler, and so does a step that *creates* work.
            #
            # A continuation round and an answerless retry both end this way, so this is
            # the path a run takes on every extra round it needs.
            self.core.wake()

    def finish(self, row, state, result=None, error=None):
        trace("run", "run.finished", run_id=row["id"], kind=row["kind"], state=state,
              error_code=error.get("code") if error else None,
              usage=json.loads(row["usage"]) if row["usage"] else None)
        if state != "succeeded":
            for child in self.store.db.execute("SELECT id FROM runs WHERE parent_id=? AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted')", (row["id"],)).fetchall():
                self.cancel({"id": row["owner"], "user_id": row["user_id"]}, child[0])
        result_json = encode(result) if result is not None else None
        require(result_json is None or len(result_json.encode()) <= 524288, "QUOTA_EXCEEDED", "run result too large")
        if state == "succeeded" and result_json:
            app_row = self.store.db.execute("SELECT manifest FROM apps WHERE id=?", (row["owner"],)).fetchone()
            if app_row:
                state_budget(self.store, {"id": row["owner"], "manifest": json.loads(app_row[0])}, 2 * len(result_json.encode()))
        if row["session_id"]:
            checkpoint = json.loads(row["checkpoint"])
            messages = checkpoint.get("session_messages", [])
            response = {"text": result.get("text", result.get("answer", encode(result)))} if isinstance(result, dict) else {"text": str(result)}
            self.core.sessions.finish(row["session_id"], row["id"], messages, response if state == "succeeded" else None, json.loads(row["refs"]))
        self.store.db.execute("UPDATE runs SET state=?,result=?,error=?,updated=? WHERE id=?", (state, result_json, encode(error) if error else None, time.time(), row["id"]))
        if result is not None:
            self.store.db.execute("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?)", (uid(), row["id"], row["owner"], row["user_id"], "result", result_json, row["refs"], time.time()))
        self.event(row["id"], "run." + state, {"error_code": error.get("code") if error else None})
        # Learning reads the finished trace. It is advisory: observe() cannot raise, so a
        # terminal state already persisted here is never rolled back by a learning problem.
        self.platform.learning.observe({"id": row["owner"], "user_id": row["user_id"]},
                                        {**row, "state": state})
        # Automatic memory capture is advisory in exactly the same sense as learning: the
        # terminal row is already persisted, and a capture problem may not roll it back.
        # The owner's manifest decides whether anything happens; capture_run enforces the
        # grants and swallows its own submission errors.
        if state == "succeeded" and row["parent_id"] is None:
            owner_row = self.store.db.execute(
                "SELECT * FROM apps WHERE id=? AND user_id=?",
                (row["owner"], row["user_id"])).fetchone()
            if owner_row:
                try:
                    self.platform.memory.capture_run(
                        self.core._app(owner_row), row, state, result)
                except Exception as error:  # noqa: BLE001 - advisory, like learning
                    trace("run", "memory.capture_failed", run_id=row["id"],
                          error=type(error).__name__)
        # A parent run may be waiting on this one - a workflow node that failed, a child
        # that has to be compensated. The scheduler has to look at it now, or the parent
        # waits for the next interval, and a caller polling for the parent's result holds
        # the store lock the scheduler needs to make that pass.
        self.core.wake()

    def _cancel_work(self, row):
        checkpoint = json.loads(row["checkpoint"])
        pending = checkpoint.get("pending")
        if pending and pending.get("source") == "model":
            try:
                self.core.runtime.cancel({"id": row["owner"], "user_id": row["user_id"]}, pending["id"])
            except AiosError:
                pass
        if pending and pending.get("source") == "network":
            try:
                self.core.network.cancel({"id": row["owner"], "user_id": row["user_id"]}, pending["id"])
            except AiosError:
                pass
        return checkpoint

    def cancel(self, app, run_id, state="cancelled", error=None):
        row = self.row(app, run_id)
        for child in self.store.db.execute("SELECT * FROM runs WHERE parent_id=?", (run_id,)).fetchall():
            self.cancel(app, child["id"], state, error)
        if row["state"] not in TERMINAL:
            self._cancel_work(row)
            self.finish(row, state, error=error)
        return self.view(app, self.row(app, run_id)) if "grants" in app else {"id": run_id, "state": state}

    def _carries_text(self, row):
        """Whether this run already produced text it could still hand back.

        Read from the stored checkpoint rather than the caller's copy: by the time the
        budget is refused the row this tick started with is the one on disk that matters.
        """
        checkpoint = json.loads(row["checkpoint"] or "{}")
        return bool((checkpoint.get("carried_text") or "").strip())

    def pause(self, app, run_id):
        row = self.row(app, run_id)
        require(row["state"] not in TERMINAL, "INVALID_STATE", "run is terminal")
        # Parking an approval-gated run as a plain pause would launder the gate: resume
        # accepts `paused`, and the checkpoint's gate marker would be the only thing left
        # saying a human had not decided. The gate may only be released by a decision.
        require(row["state"] != "waiting_approval", "INVALID_STATE",
                "a run waiting for approval cannot be paused")
        for child in self.store.db.execute("SELECT * FROM runs WHERE parent_id=? AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted')", (run_id,)).fetchall():
            self.pause(app, child["id"])
        checkpoint = self._cancel_work(row)
        pending = checkpoint.pop("pending", None)
        # A pause that lands after a model call finished drops a marker whose task is
        # already terminal: `_cancel_work` is a no-op on it, so nothing is cancelled, and
        # the marker is simply gone. This is one of the two paths that can leave a run
        # pointing at nothing for a call it already made - the other is a replay after a
        # recovery, which `_model_task` traces separately. Tracing here means the next
        # occurrence names which of the two it was instead of surfacing as a bare CONFLICT.
        if pending and pending.get("source") == "model":
            task = self.store.db.execute("SELECT state FROM tasks WHERE id=?", (pending["id"],)).fetchone()
            trace("run", "run.pending_dropped", run_id=run_id, source=pending.get("source"),
                  label=pending.get("label"), cancelled_task=pending["id"],
                  task_state=task[0] if task else "gone")
        if pending and pending.get("source") == "external" and pending.get("side_effect") not in ("none", "read"):
            checkpoint["indeterminate"] = True
        self.save(row, checkpoint, "paused")
        self.event(run_id, "run.paused", {})
        return {"id": run_id, "state": "paused"}

    def resume(self, app, run_id):
        row = self.row(app, run_id)
        # An approval gate parks the run in `waiting_approval`; an operator pause uses
        # `paused`. Both are resumable, but only with the run's own authority re-checked.
        require(row["state"] in ("paused", "waiting_approval"), "INVALID_STATE", "run is not resumable")
        self.context(row)
        if row["session_id"]:
            session = self.core.sessions.row(app, row["session_id"])
            if session["pending"] != run_id:
                self.core.sessions.reserve(app, row["session_id"], run_id)
        checkpoint = json.loads(row["checkpoint"])
        # An approval gate parks the run; the only release path is the administrator's
        # decision. The marker is kept until the gate is approved, so an application
        # calling run.resume itself cannot skip the human. Checking before the pop also
        # covers a run that was paused while gated: the marker survives that too.
        gate_id = checkpoint.get("approval")
        if gate_id:
            gate = self.store.db.execute("SELECT state FROM approvals WHERE id=?",
                                         (gate_id,)).fetchone()
            require(gate is not None and gate[0] == "approved", "INVALID_STATE",
                    "the approval gate must be approved before the run can resume")
        pending = checkpoint.pop("pending", None)
        checkpoint.pop("approval", None)
        # The resume counterpart of `run.pending_dropped`: a resume always drops the
        # marker and bumps `generation`, which is why a run that has been resumed cannot
        # collide with its own earlier model calls. Traced so a replay investigation can
        # tell "this run was resumed" from "this run never paused".
        if pending and pending.get("source") == "model":
            trace("run", "run.resumed_marker_dropped", run_id=run_id,
                  label=pending.get("label"), generation=row["generation"] + 1,
                  cancelled_task=pending["id"])
        require(not checkpoint.get("indeterminate") and not checkpoint.get("write_intent") and not (pending and pending.get("source") == "external" and pending.get("side_effect") not in ("none", "read")),
                "INDETERMINATE_SIDE_EFFECT", "external write outcome must be reconciled; not replaying it")
        for child in self.store.db.execute("SELECT * FROM runs WHERE parent_id=? AND state='paused'", (run_id,)).fetchall():
            self.resume(app, child["id"])
        now = time.time()
        self.store.db.execute("UPDATE runs SET state='queued',checkpoint=?,generation=generation+1,deadline=deadline+?,updated=? WHERE id=?", (encode(checkpoint), max(0, now - row["updated"]), now, run_id))
        self.event(run_id, "run.resumed", {})
        return self.get(app, run_id)

    def suspend_owner(self, owner, checkpoint=True):
        for row in self.store.db.execute("SELECT * FROM runs WHERE owner=? AND parent_id IS NULL AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted')", (owner,)).fetchall():
            # A gated run is already parked and cannot be paused (see `pause`); leaving it
            # waiting_approval is both legal and correct - it must not become `paused`,
            # because then the application could resume it without a decision.
            if row["state"] == "waiting_approval":
                continue
            app = {"id": owner, "user_id": row["user_id"]}
            if checkpoint:
                self.pause(app, row["id"])
            else:
                self.cancel(app, row["id"])

    def forget(self, app, run_id):
        row = self.row(app, run_id)
        require(row["parent_id"] is None and row["state"] in TERMINAL, "INVALID_STATE", "forget a terminal root")
        ids = [r[0] for r in self.store.db.execute("SELECT id FROM runs WHERE root_id=?", (run_id,))]
        require(not any(i in self.jobs for i in ids), "RESOURCE_BUSY", "external worker still finishing")
        for child_id in ids:
            self.store.db.execute("DELETE FROM artifacts WHERE run_id=?", (child_id,))
            self.store.db.execute("DELETE FROM team_messages WHERE run_id=?", (child_id,))
        self.store.db.execute("DELETE FROM run_events WHERE root_id=?", (run_id,))
        self.store.db.execute("DELETE FROM runs WHERE root_id=?", (run_id,))
        return {"forgotten": True}

    def signal(self, app, params):
        row = self.row(app, params.get("run_id"))
        require(row["kind"] == "wait" and row["state"] == "waiting_event", "INVALID_STATE", "run is not waiting for an event")
        self.context(row)
        request = json.loads(row["request"])
        require(params.get("topic") == request.get("topic"), "INVALID_ARGUMENT", "event topic mismatch")
        from ...policy import schema_validate
        value = params.get("value")
        schema_validate(value, request.get("schema", {}))
        self.finish(row, "succeeded", value)
        return self.get(app, row["id"])

    def start_external(self, row, checkpoint, function, side_effect="read", kind=None):
        require(row["id"] not in self.jobs and len(self.jobs) < 4, "RESOURCE_BUSY", "external workers occupied")
        checkpoint["pending"] = {"source": "external", "side_effect": side_effect}
        if kind:
            # The consumer needs to know *which* external job it is collecting: MCP tool
            # errors are exceptions, while a code-sandbox failure is ordinary tool data.
            checkpoint["pending"]["kind"] = kind
        self.save(row, checkpoint, "waiting")
        self.jobs[row["id"]] = self.pool.submit(function)

    def external_result(self, row):
        future = self.jobs.get(row["id"])
        require(future is not None, "INTERRUPTED", "external invocation lost across restart")
        if not future.done():
            return WAIT
        self.jobs.pop(row["id"], None)
        return future.result()

    def cancelled(self, run_id):
        with self.store.lock:
            row = self.store.db.execute("SELECT state,deadline FROM runs WHERE id=?", (run_id,)).fetchone()
            return row is None or row["state"] in TERMINAL | {"paused"} or time.time() >= row["deadline"]

    def _outstanding(self, row):
        """True while the run still owes progress it cannot observe itself: child runs or
        external I/O. Used by the M3 stall detector so waiting is never counted as spinning."""
        children = self.store.db.execute(
            "SELECT COUNT(*) FROM runs WHERE parent_id=? AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted')",
            (row["id"],)).fetchone()[0]
        if children:
            return True
        checkpoint = json.loads(row["checkpoint"])
        return bool(checkpoint.get("pending"))

    def tick(self):
        """One pass over the run engine.

        A run blocked on a model call is not advanced by the tick that started the
        call: the call has to finish first, and it finishes on a worker thread. The
        tick that started it therefore returns before there is anything to consume,
        and the run stays `waiting` until a *later* pass picks the result up.

        That later pass is not a matter of timing - it is signalled. The model layer
        tells the kernel when a call reaches a terminal state, the kernel wakes the
        scheduler, and the scheduler takes the next pass. A caller that wants to wait
        for a run waits for the *run*, which is the thing whose completion it cares
        about; it does not have to guess how many passes a run needs.
        """
        # Completed cancelled I/O still occupies its physical slot until it really exits.
        for run_id, future in list(self.jobs.items()):
            row = self.store.db.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()
            if future.done() and (row is None or row[0] in TERMINAL | {"paused"}):
                self.jobs.pop(run_id, None)
        # The candidates, by the four columns the pass needs to *choose* between them.
        #
        # It used to select the whole row, which meant every tick materialised the
        # `request` and `checkpoint` JSON of every runnable run - and a checkpoint is
        # allowed to be 512 KB. Sixty-four of those is thirty megabytes of JSON
        # allocated and thrown away on every pass, to read five small columns. The full
        # row is read below, inside the lock, for the runs the pass actually steps.
        rows = self.store.db.execute(
            "SELECT id,priority,owner,created,updated FROM runs "
            "WHERE state IN ('queued','running','waiting','waiting_event','compensating') "
            "ORDER BY created").fetchall()
        now = time.time()
        levels = {"interactive": 0, "foreground": 1, "background": 2, "idle": 3}
        rows.sort(key=lambda r: (max(-1, levels[r["priority"]] - int((now - r["created"]) / 2)), r["owner"] == self.last_owner, r["updated"]))
        visited = {}
        for row in rows[:64]:
            # The store lock is taken for this run's step, and released before the
            # next run's.
            #
            # The step is a read-decide-write: it reads the run, decides what to do,
            # and writes the result back, and the three have to be atomic against
            # anything else touching the same rows. That is what the lock is for.
            #
            # Holding it across the *whole pass* instead - which is what the kernel
            # used to do - starved the model workers, which need the same lock to
            # record that a call finished. A worker then waited for the pass to end
            # before the run waiting on its call could be advanced, so the run was
            # reported as still waiting for work that had already been done. Per run,
            # the wait is a single step rather than a whole pass, and a worker that
            # finishes mid-pass is recorded while the pass continues.
            #
            # The row is read *inside* the lock, not before it. A run that was cancelled
            # between the read and the lock was still stepped, and the step wrote its
            # state back over the cancellation - so a cancelled run came back to life.
            try:
                with self.store.lock:
                    row = self.store.db.execute("SELECT * FROM runs WHERE id=?", (row["id"],)).fetchone()
                    if row is None or row["state"] in TERMINAL | {"paused"}:
                        continue
                    # A plain dict, not the sqlite3.Row that came out of the query.
                    #
                    # The row is a snapshot of the row *as it was when the tick read it*,
                    # and the tick goes on to change that row's state. A `sqlite3.Row`
                    # cannot be updated in place, so the state change was made in the
                    # database and then thrown away - and the stale copy was passed on to
                    # the executor, which wrote it straight back with
                    # `save(row, checkpoint, row["state"])`. A run promoted to `running`
                    # was therefore demoted to `queued` again on the same tick, and
                    # stayed `queued` for its whole life. That is not only a wrong state:
                    # the admission gate counts `running` and `waiting` rows to decide
                    # how many slots are taken, so a run that never reached either was
                    # invisible to it, the `max_active_runs` limit was never enforced,
                    # and the promotion UPDATE was re-issued on every tick forever.
                    row = dict(row)
                    app = self.context(row)
                    # The deadline is checked *before* the admission gates, not after.
                    #
                    # A run that cannot be given a slot - because `max_active_runs` is already
                    # taken, or because its root is paused - is exactly the run that still has
                    # to be allowed to die. Checking the deadline below those gates left a
                    # saturated queue permanently stuck: the queued runs were skipped before
                    # their deadline was ever read, the runs holding the slots never released
                    # them in time, and 114 of 242 runs sat in `queued` indefinitely - past
                    # their own 120s deadline - with the model pool idle.
                    if now >= row["deadline"]:
                        # The error code is recorded here, not just the state. A run that ran
                        # out of time is otherwise indistinguishable from one that was
                        # cancelled, and "timed out" with no reason is an answer an operator
                        # cannot act on - it is also the same event the task layer reports as
                        # DEADLINE_EXCEEDED, and the two records have to agree.
                        self.cancel({"id": row["owner"], "user_id": row["user_id"]}, row["id"],
                                    "timed_out",
                                    error={"code": "DEADLINE_EXCEEDED",
                                           "message": "run exceeded its deadline"})
                        continue
                    if row["parent_id"]:
                        root_state = self.store.db.execute("SELECT state FROM runs WHERE id=?", (row["root_id"],)).fetchone()
                        if root_state is None or root_state[0] in {"queued", "paused"}:
                            continue
                    elif row["state"] == "queued":
                        occupied = self.store.db.execute("SELECT COUNT(*) FROM runs WHERE owner=? AND parent_id IS NULL AND state IN ('running','waiting','waiting_event','compensating')", (row["owner"],)).fetchone()[0]
                        if occupied >= app["manifest"]["resources"].get("ai", {}).get("max_active_runs", MAX_ACTIVE_RUNS):
                            continue
                        self.store.db.execute("UPDATE runs SET state='running' WHERE id=?", (row["id"],))
                        # The promotion has to be visible to the rest of this tick. Without
                        # it the row still said `queued` here, the executor was handed that
                        # stale state, and `save(row, checkpoint, row["state"])` wrote
                        # `queued` back over the `running` the tick had just persisted.
                        row["state"] = "running"
                    if not self.platform.refs_valid(app, json.loads(row["refs"])):
                        raise AiosError("SOURCE_REVOKED", "context source changed or authorization revoked")
                    limit = app["manifest"]["resources"].get("ai", {}).get("max_active_runs", MAX_ACTIVE_RUNS)
                    coordinator = row["kind"] in ("workflow", "team", "evaluation", "skill",
                                                  "agent", "orchestrator")
                    if not coordinator and visited.get(row["owner"], 0) >= limit:
                        continue
                    if not coordinator:
                        visited[row["owner"]] = visited.get(row["owner"], 0) + 1
                    self.last_owner = row["owner"]
                    if row["state"] == "waiting_event":
                        continue
                    request, checkpoint = json.loads(row["request"]), json.loads(row["checkpoint"])
                    trace("run", "step.enter", run_id=row["id"], kind=row["kind"],
                          state=row["state"], generation=row["generation"],
                          iteration=checkpoint.get("iteration"))
                    result = self.platform.step(app, row, request, checkpoint)
                    # No `UPDATE runs SET updated=?` here.
                    #
                    # `save` stamps `updated` every time it writes, and `save` is how a step
                    # persists everything it changed. A step that wrote nothing made no
                    # progress, so bumping `updated` for it was a lie - and the lie cost an
                    # fsync per run per tick, because the database runs `synchronous=FULL`.
                    # With a queue of runs waiting on their model calls, that write was the
                    # single most expensive thing the scheduler did: it was more than half
                    # the tick's time, spent recording that nothing had happened.
                    # `outstanding` is read *after* the step, from what the step persisted. A
                    # step that starts a model call marks one outstanding in the same tick it
                    # runs, so the pre-step value is stale by then - and a stale `False` paired
                    # with a token the run has visited before is indistinguishable from an
                    # A->B->A cycle, which is how a replayed model step was failed as
                    # `LOOP_OSCILLATING` on the tick it should have recovered on.
                    fresh = self.store.db.execute("SELECT * FROM runs WHERE id=?", (row["id"],)).fetchone()
                    if result is not WAIT:
                        self.stalls.release(row["id"])
                        self.finish(fresh, "succeeded", result)
                        continue
                    # M3/M9: two ways a run can spin without finishing. A stall is an
                    # unchanged checkpoint with nothing outstanding; an oscillation is a
                    # cycle that keeps revisiting states it has already seen. Fail both with
                    # a specific code instead of letting the run burn its whole budget.
                    stall, oscillating = self.stalls.observe(row["id"], progress_token(checkpoint), self._outstanding(fresh), awaiting_retry(checkpoint))
                    trace("run", "step.wait", run_id=row["id"], stall=stall, oscillating=oscillating,
                          outstanding=self._outstanding(fresh))
                    if stall >= STALL_LIMIT:
                        self._cancel_work(row)
                        self.finish(row, "failed", error={"code": "LOOP_NO_PROGRESS",
                                                          "message": "executor made no observable progress"})
                    elif oscillating:
                        self._cancel_work(row)
                        self.finish(row, "failed", error={"code": "LOOP_OSCILLATING",
                                                          "message": "executor revisited an earlier state without converging"})
            except AiosError as error:
                if error.code == "RESOURCE_BUSY":
                    # The run is legal and simply waiting for a slot. It has not made
                    # progress, so `updated` is deliberately left alone: stamping it would
                    # make a waiting run look like an advancing one, and it cost an fsync
                    # per waiting run per tick - which, with a queue of runs waiting for
                    # one busy application, was most of the scheduler's time.
                    continue
                if error.code == "DEADLINE_EXCEEDED":
                    # One code, one state. The run's own deadline and the model call's lease
                    # TTL are derived from the same remaining time (`tasks.py:190`) but are
                    # not bit-identical floats, so whichever tick noticed first used to
                    # decide the recorded outcome - `timed_out` with no reason, or `failed`
                    # with a code - and the split was near 50/50 over identical runs.
                    #
                    # Guarding on `time.time() >= row["deadline"]` instead was tried and is
                    # wrong: it makes the outcome depend on microseconds between two clocks
                    # that mean the same thing. The code already says "time ran out", so the
                    # state agrees with it unconditionally.
                    self._cancel_work(row)
                    self.finish(row, "timed_out", error=error.as_dict())
                    continue
                if error.code == "INVALID_STATE":
                    # Pausing a run that has already finished is not an error here: the
                    # run may have reached a terminal state between the step that raised
                    # and this handler, and there is nothing left to pause. Raising it
                    # would turn a finished run into an exception escaping the scheduler.
                    current = self.store.db.execute(
                        "SELECT state FROM runs WHERE id=?", (row["id"],)).fetchone()
                    if current is not None and current[0] not in TERMINAL:
                        self.pause({"id": row["owner"], "user_id": row["user_id"]}, row["id"])
                elif error.code == "BUDGET_EXCEEDED" and self._carries_text(row):
                    # The run already produced text and then ran out of budget to finish
                    # it. Handing back nothing makes the caller pay for an answer it never
                    # receives, so the partial answer is returned and marked degraded -
                    # the same choice `should_degrade` makes one step earlier.
                    text = json.loads(row["checkpoint"] or "{}").get("carried_text") or ""
                    # `record_degraded` is the loop module's helper and speaks the runs
                    # service's own vocabulary; this class *is* that service, so it emits
                    # the event directly rather than through a `runs` handle it lacks.
                    self.event(row["id"], "loop.degraded",
                               {"reason": "budget exhausted after partial output",
                                "partial": None})
                    self.finish(row, "succeeded", result={
                        "text": text, "degraded": True,
                        "reason": "budget exhausted after a partial answer was produced"})
                else:
                    self._cancel_work(row)
                    self.finish(row, "failed", error=error.as_dict())
            except Exception as error:
                # A bare exception means a bug, and reporting only "run execution failed"
                # made it untraceable: the cause reached neither the log, the run, nor the
                # caller - and the log is lost on the next restart anyway. Keep the class
                # and message on the run itself, so `run.get` and the console can show what
                # threw without anyone having to catch a live traceback in a terminal.
                self._cancel_work(row)
                formatted = traceback.format_exc()
                print(formatted, file=sys.stderr)
                frames = [line.strip() for line in formatted.splitlines()
                          if line.strip().startswith("File ")]
                self.finish(row, "failed", error={
                    "code": "INTERNAL",
                    "message": "run execution failed: %s" % row["id"],
                    "details": {"exception": type(error).__name__,
                                "message": str(error)[:500],
                                "frames": frames[-4:]}})

    def close(self):
        with self.store.lock:
            for row in self.store.db.execute("SELECT * FROM runs WHERE parent_id IS NULL AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted','paused')").fetchall():
                # The query excludes terminal runs, but a worker finishing one between the
                # query and here would make `pause` raise and stop the shutdown.
                current = self.store.db.execute(
                    "SELECT state FROM runs WHERE id=?", (row["id"],)).fetchone()
                # A gated run is already parked for a human and `pause` refuses it. It
                # survives shutdown as waiting_approval, which recovery leaves alone.
                if current is not None and current[0] not in TERMINAL \
                        and current[0] != "waiting_approval":
                    self.pause({"id": row["owner"], "user_id": row["user_id"]}, row["id"])
        self.pool.shutdown(wait=True)
