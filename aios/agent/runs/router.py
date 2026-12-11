"""The run-step router: which executor runs a run, and the two calls they share.

`Router` owns the part of executing a run that belongs to no single executor: choosing an
executor for the run's kind, resolving the asset a run should execute, and the model and
child-run calls that `agent`, `index`, `team`, `workflow` and `evaluation` all make. Each
executor keeps its own logic in `agent/runs/executors/`.

The router forwards attribute lookup to the platform it is given, so a body that says
`self.runs` or `self.store` resolves against the platform exactly as it did when these
methods sat on the bus. Nothing here decides policy: the bus still owns dispatch, and the
engine still owns the checkpoint and the budget.
"""
import json
import time

from ..definitions import dag, orchestrator as validate_orchestrator
from ...infra.database.store import encode
from ...infra.errors import AiosError, integer, require, text
from ...infra.trace import trace
from ...infra.truncation import classify
from ...policy import permit, schema_check, schema_validate
from .engine import TERMINAL, WAIT
from . import decompose
from . import executors

# How many continuations a run may buy for one truncated answer. A continuation is another
# billed model call, so the ceiling is what keeps a single request from turning into an
# unbounded loop - and it is per step, not per run.
MAX_RESUME = 8

# A call that declares no `max_tokens` gets the profile's own ceiling - the permission and
# the default are the same number. This is safe because the run's token budget is derived as
# `ceiling x model_calls`, so a reservation the size of the ceiling still leaves room for the
# other rounds. MAX_TOKENS_CEILING is defined here rather than imported from the model layer:
# the agent vertical must not reach across into it (tests/test_layering.py).
MAX_TOKENS_CEILING = 131072

# The only effort values a provider is expected to accept; mirrors the submit path's own
# list so a run and a direct RPC cannot disagree about what "high" means.
EFFORTS = ("low", "medium", "high")

# How many times a run may retry a call that spent its whole budget on reasoning and
# returned nothing. Each retry doubles the budget, so the cap bounds the multiplier at 2**3.
MAX_EMPTY_RETRIES = 3


def _task_failure(task):
    """The ``(code, message)`` a failed model task should be reported as.

    A failed task may carry an error with a code but no message - `DEADLINE_EXCEEDED` is
    raised from the clock, not from a check, and has nothing to say beyond its code. The
    caller used to substitute a generic fallback for the missing message, so a timeout
    surfaced as "model request did not succeed": true, but it names neither the timeout nor
    anything actionable, and it is indistinguishable from a 429 or a rejected schema. The
    code is the part that survives, so it is what the fallback is built from.
    """
    error = task.get("error") or {}
    code = error.get("code") or "MODEL_FAILED"
    message = error.get("message")
    if message:
        return code, message
    return code, "model request failed with %s and carried no further detail" % code


class Router:
    """Routes one step of a run to the executor that implements it."""

    def __init__(self, platform):
        self.platform = platform

    def __getattr__(self, name):
        # Forward on lookup: the platform wires its subsystems after it builds the router,
        # so a copy taken at construction time would be a snapshot of a half-built bus.
        return getattr(self.platform, name)


    def step(self, app, row, request, checkpoint):
        kind = row["kind"]
        if kind in ("model", "embedding"):
            value = text(request.get("input") if kind == "embedding" else request.get("prompt"), "model input", 32768)
            result = self._model(app, row, request, checkpoint, "model", value, "embed" if kind == "embedding" else "generate", checkpoint.get("session_messages"))
            if result is not WAIT and request.get("output_schema"):
                schema_check(request["output_schema"])
                result["structured"] = json.loads(result["text"])
                schema_validate(result["structured"], request["output_schema"])
            return result
        if kind == "value":
            return request.get("value")
        if kind == "wait":
            text(request.get("topic"), "topic", 128)
            schema_check(request.get("schema", {}))
            self.runs.save(row, checkpoint, "waiting_event")
            self.runs.event(row["id"], "run.waiting_event", {"topic": request["topic"]})
            return WAIT
        if kind == "ingest":
            self.documents.collection(app, request.get("collection_id"), True)
            if not checkpoint.get("pending"):
                self.runs.start_external(row, checkpoint, lambda: self.documents.parse(request))
                return WAIT
            chunks = self.runs.external_result(row)
            if chunks is WAIT:
                return WAIT
            checkpoint.pop("pending", None)
            return self.documents.commit(app, request, chunks)
        if kind == "index":
            return self.step_index(app, row, request, checkpoint)
        if kind in ("retrieve", "rag"):
            return self.step_rag(app, row, request, checkpoint)
        if kind == "tool":
            return self.step_tool(app, row, request, checkpoint)
        if kind == "mcp":
            return self.step_mcp(app, row, request, checkpoint)
        if kind == "memory_extract":
            permit(app, "ai.generate")
            value = text(request.get("content"), "content", 16384)
            prompt = 'Extract candidate facts/preferences. Return ONLY JSON {"candidates":[{"kind":"fact","content":"..."}]}. Do not invent information.\n' + value
            result = self._model(app, row, request, checkpoint, "extract", prompt)
            if result is WAIT:
                return WAIT
            candidates = json.loads(result["text"])
            schema_validate(candidates, {"type": "object", "required": ["candidates"], "properties": {"candidates": {"type": "array", "maxItems": 16, "items": {"type": "object", "required": ["kind", "content"], "properties": {"kind": {"enum": ["fact", "preference", "episode", "summary"]}, "content": {"type": "string", "maxLength": 16384}}, "additionalProperties": False}}}, "additionalProperties": False})
            # Extraction is useful only if it can become durable memory. `commit` is
            # explicit so an evaluation or a dry run can inspect candidates without
            # writing them; the platform's own capture submits with it set.
            if request.get("commit") is True:
                commit = self.memory.commit_candidates(app, request, candidates["candidates"])
                return {**candidates, "committed": True, "commit": commit}
            return {**candidates, "committed": False}
        if kind == "skill":
            skill, definition, payload = self.skills.prepare(app, request.get("skill_id"), request.get("input", {}))
            request = {**request, "input": payload}
            if skill["owner"] == "system":
                self.runs.save(row, checkpoint, refs=[{"kind": "builtin", "id": skill["id"], "digest": skill["digest"]}])
            else:
                self.runs.save(row, checkpoint, refs=[{"kind": "asset", "asset_kind": "skill",
                                                       "id": skill["id"], "digest": skill["digest"]}])
            if "workflow" in definition:
                result = self.step_workflow(app, row, request, checkpoint, definition["workflow"])
            else:
                result = self.step_agent(app, row, request, checkpoint, definition)
            if result is not WAIT and definition.get("output_schema"):
                schema_validate(result.get("structured", result) if isinstance(result, dict) else result, definition["output_schema"])
            return result
        if kind == "agent":
            return self.step_agent(app, row, request, checkpoint, self._asset_definition(app, row, request, checkpoint, "agent"))
        if kind == "workflow":
            return self.step_workflow(app, row, request, checkpoint, self._asset_definition(app, row, request, checkpoint, "workflow"))
        if kind == "team":
            return self.step_team(app, row, request, checkpoint, self._asset_definition(app, row, request, checkpoint, "team"))
        if kind == "evaluation":
            return self.step_evaluation(app, row, request, checkpoint)
        if kind == "orchestrator":
            definition = request.get("definition")
            validate_orchestrator(definition)
            return self.step_orchestrator(app, row, request, checkpoint, definition)
        raise AiosError("NOT_SUPPORTED", "run kind unavailable")


    def _asset_definition(self, app, row, request, checkpoint, kind):
        """Resolve the definition a run should execute and pin its digest as a source ref."""
        asset_id = request.get(kind + "_id")
        if asset_id:
            if kind == "workflow":
                # A Workflow is either a registered asset or a document in the external
                # root; the resolver returns one shape from both, so this stays uniform.
                workflow = self.resolve_workflow(app, asset_id)
                self.runs.save(row, checkpoint, refs=[workflow["ref"]])
                return workflow["definition"]
            asset = self.assets.get(app, kind, asset_id)
            definition = asset["definition"]
            ref = {"kind": "asset", "asset_kind": kind, "id": asset_id, "digest": asset["digest"]}
            self.runs.save(row, checkpoint, refs=[ref])
        else:
            definition = request.get("definition")
            require(kind == "workflow" and isinstance(definition, dict), "INVALID_ARGUMENT", "asset not registered")
            dag(definition)
        return definition


    def _model_request(self, request):
        """Validate the per-call knobs a run may carry, before any budget is charged.

        Validation happens here rather than inside `_retry_empty`, where the value is
        actually used, because by then the run has already been billed for the call that
        discovered the bad value. Refusing at the entry point also covers the fields the
        caller never exercised - an `empty_retries: 9` that never fails is still a
        declaration the operator got wrong.
        """
        if "empty_retries" in request:
            integer(request["empty_retries"], "empty_retries", 0, MAX_EMPTY_RETRIES)
        if "max_resume" in request:
            integer(request["max_resume"], "max_resume", 0, MAX_RESUME)
        return request

    def _refuse_empty(self, app, row, request, checkpoint, label, task):
        """An answerless model turn is a failure, not a success with empty text.

        `OpenAICompatibleBackend` refuses this itself. Every other backend does not, and the
        run layer used to accept whatever came back - so a simulated or third-party backend
        that returns `{"text": ""}` produced a run that reported success with nothing in it.
        That is worse than a failure: the caller cannot tell "the model had nothing to say"
        from "the platform never noticed".

        Deferred to the run layer rather than duplicated per backend because the run layer is
        the only place that knows how the answer will be used - an agent commit with an empty
        assistant turn, a DAG node with an empty output, a caller who gets an empty report.

        The agent loop is deliberately excluded. It has its own degradation path with its own
        failure code (`LOOP_DEGRADED_NO_ANSWER`), its own message naming the knobs to turn, and
        a guarantee that a pending tool call does not execute on the way out. Refusing first
        would pre-empt all of that with a worse answer.
        """
        if row["kind"] == "agent":
            return
        result = task.get("result") or {}
        text = result.get("text")
        if not isinstance(text, str) or text.strip():
            return
        usage = result.get("usage") or {}
        completion = usage.get("completion_tokens")
        spent = isinstance(completion, int) and completion > 0
        detail = usage.get("completion_tokens_details") or {}
        reasoning = isinstance(detail.get("reasoning_tokens"), int)
        trace("model", "model.empty_answer", run_id=row["id"], label=label,
              task_id=task["id"], completion_tokens=completion,
              reasoning=reasoning, finish_reason=result.get("finish_reason"))
        require(not spent, "MODEL_NO_CONTENT",
                "model returned no content below completion_tokens=%s; a reasoning model "
                "spends its output budget on thinking before it writes, so raise max_tokens, "
                "set reasoning_effort=low, or use a non-reasoning model"
                % completion)

    def _model(self, app, row, request, checkpoint, label, prompt, operation="generate", messages=None, tools=None):
        permit(app, "ai.embed" if operation == "embed" else "ai.generate")
        self.runs.save(row, checkpoint, row["state"], refs=[{"kind": "permission", "id": "ai.embed" if operation == "embed" else "ai.generate"}])
        self._model_request(request)
        task = self._model_task(app, row, request, checkpoint, label, prompt, operation, messages, tools)
        if task is WAIT:
            return WAIT
        require(task["state"] == "succeeded", *_task_failure(task))
        # Before the refusal, not after: both recoveries below are for this same failure,
        # and refusing first would make them unreachable.
        if self._looks_empty(task):
            if self._retry_empty(app, row, request, checkpoint, label, task):
                return WAIT
            carried = checkpoint.get("carried_text")
            if carried:
                # A continuation that returned nothing is a failed recovery, not a failed
                # run. The rounds before it produced real, paid-for text, and discarding them
                # to report an error would trade a partial answer for none at all - observed
                # against a live reasoning model, where the continuation of a mechanical list
                # spent its budget thinking about the prefix and came back empty.
                self.runs.event(row["id"], "model.resume_empty", {
                    "label": label, "kept_chars": len(carried),
                    "resume_round": checkpoint.get("resume_round", 0)})
                trace("model", "model.resume_empty", run_id=row["id"], label=label,
                      kept_chars=len(carried))
                return {"text": carried, "degraded": True,
                        "degraded_reason": "continuation returned no content; kept partial",
                        "finish_reason": "length",
                        "model": task["result"].get("model"),
                        "simulated": task["result"].get("simulated", False)}
        self._refuse_empty(app, row, request, checkpoint, label, task)
        result = task["result"]
        # Decomposition. Placed here, at the point every model call in the platform passes
        # through, rather than in the DAG executor where it began: an agent's turns come
        # through this method and have no DAG, so the measure was unreachable from the
        # platform's own chat demo. See aios/agent/runs/decompose.py.
        if decompose.truncated(result):
            policy = decompose.policy_of(request, checkpoint.get("definition"))
            if policy is not None:
                split_state = checkpoint.setdefault("split", {})
                verdict, value = decompose.recover(self, row, app, label, result,
                                                   {**request, "split": split_state},
                                                   policy, request)
                if verdict == "wait":
                    # Persist before yielding. The plan, the child ids and the results all
                    # live in this dict; not saving it means the next tick starts from
                    # nothing, submits the same children again, and the stall guard reads
                    # that as an executor which cannot converge.
                    self.runs.save(row, checkpoint, "waiting")
                    return WAIT
                if verdict == "done":
                    checkpoint.pop("split", None)
                    return value
        # A resumed step produces one more piece of the same answer, so the caller is given
        # the whole thing. Stitching here rather than in the executor keeps every executor -
        # agent, workflow, retrieval - from having to know that resuming exists.
        #
        # `resume_text` holds only what has been *carried into a continuation*, not this
        # round's own output. `_maybe_resume` moves this round's text in before asking for
        # another call; if it were added here as well, the first half would be counted
        # twice the moment the continuation returns.
        carried = checkpoint.get("carried_text") if self._carries(checkpoint, label) else None
        if carried:
            result = {**result, "text": carried + (result.get("text") or "")}
        return result

    def _maybe_resume(self, row, request, checkpoint, label, task):
        """Continue a truncated answer, if this run asked for that.

        A reasoning model spends its `max_tokens` on thinking as well as answering, so a long
        answer can stop mid-report with `finish_reason == "length"` and plenty of readable
        text in it. The alternative - returning that as a finished answer - is the failure
        this exists for: the caller cannot tell a complete report from 60% of one.

        Resuming is opt-in through `max_resume` because it costs another billed call, and a
        platform that starts billing automatically for every long answer is not something to
        turn on by default. With the default of 0 the truncated answer is returned unchanged -
        the behaviour before this existed - but it is now *recorded*, so the difference is
        visible rather than silent.

        Returns True when the step should be re-entered to continue.
        """
        result = task.get("result") or {}
        text = result.get("text") or ""
        usage = result.get("usage") or {}
        verdict = classify(text, result.get("finish_reason"),
                           completion_tokens=usage.get("completion_tokens"))
        round_no = checkpoint.get("resume_round", 0) if self._carries(checkpoint, label) else 0
        if not verdict["truncated"] or not text.strip():
            # An empty continuation is not a truncation to continue from. `finish_reason`
            # fires the same way for both, but there is nothing to append to - resuming here
            # would ask the model to continue from nothing, and burn the remaining rounds on
            # it. The partial answer is already in `carried_text`, and `_model` keeps it.
            return False

        # The event carries the shape of the truncation and never the text: this is the
        # user's data, and an event table that accumulated every answer would be a second
        # unbounded copy of it (NFR-010).
        self.runs.event(row["id"], "model.truncated", {
            "label": label, "resume_round": round_no,
            "output_chars": verdict["break_at"], "finish_reason": verdict["reason"]})
        trace("model", "model.truncated", run_id=row["id"], label=label,
              resume_round=round_no, output_chars=verdict["break_at"],
              finish_reason=verdict["reason"])

        max_resume = integer(request.get("max_resume", 0), "max_resume", 0, MAX_RESUME)
        if round_no >= max_resume:
            # Out of budget. `carried_text` is deliberately left alone: there is no
            # continuation to prefix, and `_model` uses this key to decide whether the
            # caller needs a stitched answer at all. Touching it here would double the
            # round's own text back into a result that is already complete.
            return False

        # This round's text becomes the prefix of the next one. `carried_text` is what the
        # next request is told to continue, and what the caller is handed once the
        # continuation finally comes back whole.
        checkpoint["carried_text"] = (checkpoint.get("carried_text") or "") + text
        checkpoint["carried_label"] = label
        checkpoint["resume_round"] = round_no + 1
        self.runs.event(row["id"], "model.resumed", {"label": label,
                                                     "resume_round": checkpoint["resume_round"]})
        trace("model", "model.resumed", run_id=row["id"], label=label,
              resume_round=checkpoint["resume_round"], max_resume=max_resume)
        # Back to `queued` with no marker, so the next tick re-enters the step and submits
        # the continuation. `_model_task` reads `carried_text` and carries it into the prompt.
        checkpoint.pop("pending", None)
        self.runs.save(row, checkpoint, "queued")
        return True

    @staticmethod
    def _carries(checkpoint, label):
        """Whether this step is the one that accumulated a partial answer.

        The resume state lives on the run's checkpoint, which every step shares, so it is
        bound to the label that created it. Without that binding a step that truncated
        earlier in the same run would hand its own caller the previous step's text.
        """
        return checkpoint.get("carried_label") == label and bool(checkpoint.get("carried_text"))

    @staticmethod
    def _continuation(messages, prompt, prior):
        """Carry what was already generated into the next call, and say what to do with it.

        Without the instruction the model restarts the section - which is worse than a
        truncation, because the caller now has two beginnings and neither is complete.
        """
        instruction = ("Continue exactly where the previous answer stopped. Do not repeat "
                       "any text you have already produced, do not restart the section, and "
                       "do not summarise what came before. Begin mid-sentence if that is "
                       "where it stopped.")
        if messages is not None:
            return messages + [{"role": "assistant", "content": prior},
                               {"role": "user", "content": instruction}], prompt
        return None, (prior + "\n\n" + instruction + "\n\n" if not prior.endswith("\n") else
                      prior + instruction + "\n\n")

    def _max_tokens(self, profile, request):
        """Check `max_tokens` against the profile, before the budget is charged.

        This used to be `integer(..., 1, 4096)`. That number was a platform-wide guess, and
        it was checked *here*, ahead of the submit path's own check against the profile's
        declared ceiling. So for any profile that accepts more, the run layer refused first
        and the declared ceiling never took effect - the feature worked only for profiles
        that had no reason to work.
        """
        ceiling = self.model_gateway.output_ceiling(profile)
        requested = request.get("max_tokens", ceiling)
        require(isinstance(requested, int) and not isinstance(requested, bool),
                "INVALID_ARGUMENT", "max_tokens must be an integer")
        require(1 <= requested <= ceiling, "INVALID_ARGUMENT",
                "max_tokens %s is outside this model profile's range 1..%s" % (requested, ceiling))
        return requested

    def _settle_reservation(self, row, checkpoint, task):
        """Return what this call reserved but did not spend. See `Runs.settle`.

        Applied to every model task, not only to a resumed one: a reservation standing
        forever makes `usage.max_tokens` a ceiling rather than a measurement. A failed task
        is left alone - there is no actual figure to settle against, and the reservation is
        the honest cost of a call that was made and went nowhere.
        """
        reservations = checkpoint.get("reservations")
        if not reservations:
            return
        reserved = reservations.pop(task["id"], None)
        if reserved is None:
            return
        usage = (task.get("result") or {}).get("usage") or {}
        actual = usage.get("completion_tokens")
        if not isinstance(actual, int):
            return
        refunded = self.runs.settle(row, "max_tokens", reserved, actual)
        if refunded:
            # A real event, not only a trace line: the refund is the difference between what
            # a run was told it would cost and what it did, and only the event stream
            # survives for someone auditing the bill afterwards.
            self.runs.event(row["id"], "model.settled",
                            {"task_id": task["id"], "reserved": reserved,
                             "actual": actual, "refunded": refunded})
            trace("model", "model.settled", run_id=row["id"], task_id=task["id"],
                  reserved=reserved, actual=actual, refunded=refunded)

    def _reasoning_effort(self, profile, request):
        """Accept a declared effort only if the profile says it has one (ADR-009).

        Two layers, deliberately different. A profile that never heard of the knob is a
        capability question, and it is refused: silently dropping an explicitly requested
        parameter means the caller's budget assumption is wrong and the extra thinking is
        already billed, with nothing in the response to say so. A profile that *does* declare
        the capability, reached through a backend object that has no such parameter, is a
        plumbing detail - the request goes out unchanged, as it did before this existed.
        """
        effort = request.get("reasoning_effort")
        if effort is None:
            return None
        require(isinstance(effort, str) and effort in EFFORTS, "INVALID_ARGUMENT",
                "reasoning_effort must be one of: " + ", ".join(EFFORTS))
        if not self.model_gateway.profile_capabilities(profile) & {"reasoning"}:
            require(False, "NOT_SUPPORTED",
                    "model profile %r does not declare the 'reasoning' capability, so "
                    "reasoning_effort=%r cannot be honoured; add capabilities:[%r] to the "
                    "profile or drop the setting" % (profile, effort, '"reasoning"'))
        return effort

    def _model_task(self, app, row, request, checkpoint, label, prompt, operation, messages, tools):
        """The model task for this step: started, reused, or WAIT while it runs.

        There are two ways to arrive at a step. Either the checkpoint still points at the
        call this step started, or it does not - the marker was lost, or the step is being
        replayed after a recovery. In the second case the call is re-submitted under the
        same idempotency key, and `runtime.submit` hands back the task that key already ran
        instead of starting a second one. This is what makes a replay recoverable rather
        than fatal, and it is why the fingerprint must not contain anything that changes
        between two attempts of the same step.

        A task that comes back already finished is consumed now. Parking it in pending and
        waiting another tick would revisit the same checkpoint, which is exactly the loop the
        oscillation guard refuses - so recovery that only stops the CONFLICT still killed
        the run, one step later.

        A reused task is not charged again: charging on the way out would bill one model call
        per replay rather than per call.
        """
        task = None
        charged = False
        if checkpoint.get("pending"):
            pending = checkpoint["pending"]
            require(pending.get("source") == "model" and pending.get("label") == label, "INVALID_STATE", "run pending step mismatch")
            task = self.model_gateway.get(app, pending["id"])
        else:
            category = request.get("model_category") or ("embedding" if operation == "embed" else "generation")
            profile = self.model_gateway.resolve_profile(app, category, request.get("model_profile"))
            identity = self.model_gateway.model_identity(profile)
            pins = checkpoint.setdefault("model_pins", {})
            require(profile not in pins or pins[profile] == identity, "VERSION_CONFLICT", "model profile changed during a run")
            pins[profile] = identity
            output_tokens = 0 if operation == "embed" else self._max_tokens(profile, request)
            # A retry of an answerless call is the one place the platform raises a budget on
            # the caller's behalf, because "raise max_tokens" is exactly what that failure
            # asks for. The raised value is carried in the checkpoint rather than in the
            # request, so a replay of the same step does not silently inherit it.
            if checkpoint.get("empty_round"):
                output_tokens = min(self.model_gateway.output_ceiling(profile),
                                    output_tokens * 2 ** checkpoint["empty_round"])
            charge = {"model_calls": 1, "max_tokens": output_tokens}
            self.runs.charge(row, charge, check_only=True)
            # A node may ask for a longer model call than the 60s default, but never past the run deadline.
            wanted_timeout = integer(request["timeout_ms"], "timeout_ms", 100, 300000) if "timeout_ms" in request else 60000
            remaining = max(100, int((row["deadline"] - time.time()) * 1000))
            # The resume round is part of the key on purpose. Without it a continuation would
            # carry the same key as the answer it is continuing, `runtime.submit` would
            # hand back the very task that was truncated, and the loop would spin on an
            # answer that cannot grow.
            round_no = checkpoint.get("resume_round", 0)
            key = f"{row['id']}:{label}:{row['generation']}" + (f":r{round_no}" if round_no else "")
            prior = checkpoint.get("carried_text") if self._carries(checkpoint, label) else None
            if prior:
                messages, prompt = self._continuation(messages, prompt, prior)
            # An empty-answer retry is a different call with a different budget, so it needs
            # its own key segment: without it the retry would carry the key of the call that
            # produced nothing and be handed that same empty result back.
            empty_no = checkpoint.get("empty_round", 0)
            if empty_no:
                key += f":e{empty_no}"
            # Whether this key has already run decides the accounting, not the submit:
            # runtime.submit answers with the reused task either way, so the question has
            # to be asked here, where the key is built.
            replayed = self.store.db.execute(
                "SELECT 1 FROM tasks WHERE app_id=? AND user_id=? AND request_key=?",
                (app["id"], app["user_id"], key)).fetchone() is not None
            if replayed:
                # The forensic point. A model call whose key has already run, reached from a
                # step with no pending marker, means the marker was lost: the run either
                # re-entered a step it had already started, or was replayed after a
                # recovery. This is the state that killed an agent run - the marker was
                # gone, the step was re-entered, and the replay was refused with
                # CONFLICT from runtime.submit, which named nothing about the run
                # having been here before.
                existing = self.store.db.execute(
                    "SELECT id, state FROM tasks WHERE app_id=? AND user_id=? AND request_key=?",
                    (app["id"], app["user_id"], key)).fetchone()
                trace("run", "model.marker_absent", run_id=row["id"], label=label,
                      generation=row["generation"], key=key,
                      previous_task=existing["id"], previous_state=existing["state"])
            params = {"input" if operation == "embed" else "prompt": prompt, "max_tokens": max(1, output_tokens),
                      "idempotency_key": key, "model_profile": profile,
                      "timeout_ms": min(wanted_timeout, remaining),
                      "stream": request.get("stream", False) if operation == "generate" else False}
            effort = self._reasoning_effort(profile, request)
            if effort is not None:
                params["reasoning_effort"] = effort
            self.core.router["vehicle"].admit("compute.inference", row["priority"])
            # messages stays None when there is none: AIRuntime uses is not None to decide
            # between the single-prompt path and the messages path, and coercing it here would
            # silently move every plain model call onto generate_messages.
            task = self.model_gateway.submit(app, params, operation, messages=messages, tools=tools)
            if not replayed:
                self.runs.charge(row, charge)
                charged = True
                # What was reserved for this specific task, so the difference can be given
                # back when it finishes. Keyed by task id on purpose: a replayed task was
                # never charged a second time, so it has no entry here and settling it would
                # refund money nobody paid in.
                if output_tokens:
                    checkpoint.setdefault("reservations", {})[task["id"]] = output_tokens
                context = self.store.db.execute("SELECT context FROM task_context WHERE task_id=?", (task["id"],)).fetchone()
                self.store.db.execute("UPDATE task_context SET context=? WHERE task_id=?", (encode({**json.loads(context[0]), "run_id": row["id"]}), task["id"]))
            trace("model", "model.submitted", run_id=row["id"], label=label,
                  operation=operation, replayed=replayed, task_id=task["id"],
                  state=task["state"], max_tokens=max(1, output_tokens),
                  timeout_ms=min(wanted_timeout, remaining))
        marker = {"source": "model", "id": task["id"], "label": label}
        if task["state"] in ("queued", "running"):
            # Still in flight. Only write when the marker is new: while a call is running this
            # step is re-entered every tick, and rewriting the same value advances updated
            # for nothing.
            if checkpoint.get("pending") != marker:
                checkpoint["pending"] = marker
                self.runs.save(row, checkpoint, "waiting")
                if charged:
                    self.runs.event(row["id"], "model.started",
                                    {"profile": profile, "model_identity": identity,
                                     "operation": operation,
                                     "output_token_reservation": output_tokens})
            return WAIT
        checkpoint.pop("pending", None)
        self._settle_reservation(row, checkpoint, task)
        self.runs.save(row, checkpoint)
        trace("model", "model.consumed", run_id=row["id"], label=label,
              task_id=task["id"], state=task["state"])
        if task["state"] == "succeeded" and self._maybe_resume(row, request, checkpoint, label, task):
            return WAIT
        return task

    @staticmethod
    def _looks_empty(task):
        """Whether a model result carries no answer at all.

        One definition, used by both the refusal and the retry. They have to agree: a retry
        keyed on the provider's error code while the refusal is keyed on the text would let a
        backend that reports success-with-empty-text be refused but never retried.
        """
        if task.get("state") != "succeeded":
            return False
        text = (task.get("result") or {}).get("text")
        return not (isinstance(text, str) and text.strip())

    def _retry_empty(self, app, row, request, checkpoint, label, task):
        """Give an answerless call more room, once per allowed retry.

        The failure this addresses is not a truncation. A reasoning model can spend the whole
        output budget on reasoning and return nothing at all - `finish_reason=length` with an
        empty body. There is no text to continue from, so the resume path cannot help, and the
        run used to die on the one failure the platform was best placed to fix itself: the
        message told the operator to "raise max_tokens", which the run can do.

        Opt-in because it is real money. The budget is doubled each time, capped by the
        profile's own ceiling, and a run that exhausts the ceiling keeps the failure the
        provider gave rather than retrying forever.
        """
        if not self._looks_empty(task):
            return False
        category = request.get("model_category") or "generation"
        profile = self.model_gateway.resolve_profile(app, category, request.get("model_profile"))
        ceiling = self.model_gateway.output_ceiling(profile)
        allowed = integer(request.get("empty_retries", 0), "empty_retries", 0, MAX_EMPTY_RETRIES)
        taken = checkpoint.get("empty_round", 0)
        if taken >= allowed:
            return False
        # Only the call that consumed a budget gets a bigger one. An embedding or a
        # contentless retry of an already-failed shape would be a retry with no new
        # information, and those are charged for nothing.
        result = task.get("result") or {}
        usage = result.get("usage") or {}
        reasoning_tokens = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
        # Measured against the budget the last attempt actually used, not against the one the
        # caller declared: each retry doubles it, so comparing the declaration would rerun the
        # same doubled budget repeatedly once the ceiling clamps it - paying for identical
        # calls that cannot grow the answer.
        current = integer(request.get("max_tokens", ceiling), "max_tokens", 1, MAX_TOKENS_CEILING)
        for _ in range(taken):
            current = min(ceiling, current * 2)
        nxt = min(ceiling, current * 2)
        if nxt <= current:
            # Already at the ceiling: more room does not exist, and lowering the effort is a
            # separate decision the caller has to make.
            return False
        checkpoint["empty_round"] = taken + 1
        checkpoint["empty_from"] = current
        checkpoint["empty_reasoning_tokens"] = reasoning_tokens
        self.runs.event(row["id"], "model.empty_retried", {
            "label": label, "empty_round": checkpoint["empty_round"], "max_takes": allowed,
            "from_max_tokens": current, "to_max_tokens": nxt,
            "reasoning_tokens": reasoning_tokens})
        trace("model", "model.empty_retried", run_id=row["id"], label=label,
              empty_round=checkpoint["empty_round"], from_max_tokens=current,
              to_max_tokens=nxt, reasoning_tokens=reasoning_tokens)
        self.runs.save(row, checkpoint, "queued")
        return True

    def _children(self, app, row, checkpoint, items, tolerate=False):
        """Submit/poll a batch of child runs and return ``(ok|error, value)`` in order.

        All labels are submitted before any is polled, which is what makes a read-only
        tool batch concurrent. A child that is still running parks the whole batch: the
        parent cannot answer until every call it planned has a result. ``tolerate`` turns
        a failed child into data instead of `CHILD_FAILED`, which Plan steps use so a
        failed tool can be replanned rather than ending the run.
        """
        children = checkpoint.setdefault("children", {})
        created = False
        for item in items:
            label = item["label"]
            if label not in children:
                child = self.runs.submit(app, item["kind"], item["params"],
                                         parent=row, label=label)
                children[label] = child["id"]
                created = True
        if created:
            self.runs.save(row, checkpoint, "waiting")
        values, refs = [], []
        for item in items:
            child = self.runs.row(app, children[item["label"]])
            if child["state"] not in TERMINAL:
                return WAIT
            child_refs = json.loads(child["refs"])
            refs += child_refs
            if child["state"] == "succeeded":
                require(self.refs_valid(app, child_refs), "SOURCE_REVOKED",
                        "child result invalidated")
                values.append(("ok", json.loads(child["result"]) if child["result"] else None))
                continue
            error = json.loads(child["error"]) if child["error"] else {"state": child["state"]}
            if tolerate:
                values.append(("error", {"error": error,
                                         "state": child["state"]}))
            else:
                raise AiosError("CHILD_FAILED",
                                encode(error)[:1024])
        self.runs.save(row, checkpoint, "running", refs)
        return values

    def _child(self, app, row, checkpoint, label, kind, params):
        values = self._children(app, row, checkpoint,
                                [{"label": label, "kind": kind, "params": params}])
        if values is WAIT:
            return WAIT
        _status, value = values[0]
        return value


    def step_index(self, app, row, request, checkpoint):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.index.step_index(self, app, row, request, checkpoint)


    def step_rag(self, app, row, request, checkpoint):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.index.step_rag(self, app, row, request, checkpoint)


    def step_tool(self, app, row, request, checkpoint):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.tool.step_tool(self, app, row, request, checkpoint)


    def step_mcp(self, app, row, request, checkpoint):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.mcp.step_mcp(self, app, row, request, checkpoint)


    def step_agent(self, app, row, request, checkpoint, definition):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.agent.step_agent(self, app, row, request, checkpoint, definition)


    def step_workflow(self, app, row, request, checkpoint, definition):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.workflow.step_workflow(self, app, row, request, checkpoint, definition)


    def step_team(self, app, row, request, checkpoint, definition):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.team.step_team(self, app, row, request, checkpoint, definition)


    def step_evaluation(self, app, row, request, checkpoint):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.evaluation.step_evaluation(self, app, row, request, checkpoint)


    def step_orchestrator(self, app, row, request, checkpoint, definition):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.orchestrator.step_orchestrator(self, app, row, request, checkpoint,
                                                        definition)