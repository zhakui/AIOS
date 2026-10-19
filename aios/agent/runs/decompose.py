"""Decomposing one truncated answer into several subtasks, from the model step.

Why this lives where it does: the splitter used to be part of the DAG executor, which meant
only a `model` node inside a workflow could be decomposed. An agent has no DAG - its turns go
through `Router._model_task` - so a truncated agent turn could never be split at all, and the
measure was unreachable from the platform's own chat demo.

Two constraints follow from that move and are the reason this is a module rather than more
code in the router:

* It needs `Runs.submit` and the run's own checkpoint, so it is given them rather than
  importing them. A second execution engine is explicitly out (ADR-008); every subtask is an
  ordinary child `model` run, cancelled with its parent and charged to the same root budget.
* It must survive a crash between ticks, so all of its state lives in the checkpoint and is
  resumable. JSON object keys come back as strings, and a dict holding both key types is
  unorderable - which `loop.progress_token`'s `sort_keys=True` refuses.

The premise is unchanged from ADR-008: **how long an answer will be cannot be predicted before
it is written.** Splitting is triggered by `finish_reason == "length"` and by nothing else.
"""
import json

from ...infra.errors import require
from . import split

# A single subtask's output above this goes to an artifact instead of the checkpoint: the
# run's checkpoint is capped at 512 KiB and a fan-out of several long sections would cross it.
SUBTASK_INLINE_LIMIT = 65536

# A section a subtask failed to produce. Marked rather than skipped, so the reader can see
# the answer has a hole in it instead of mistaking the gap for the shape of the argument.
PLACEHOLDER = "[section %d could not be produced: the subtask failed]"

# The outline call is a list of short titles. Giving it a long budget would be asking for the
# thing that just failed to fit.
OUTLINE_MAX_TOKENS = 512


def truncated(output):
    """Whether a model result says, in as many words, that it did not fit.

    Only the supplier's own `finish_reason` counts. Inferring truncation from the shape of the
    text would flag good answers, and a false positive here costs several more billed calls.
    """
    return isinstance(output, dict) and output.get("finish_reason") == "length"


def _merge(parts):
    """Join subtask results.

    Concatenation by default, and deliberately so: a merge performed by a model is another
    model call with the same appetite for truncation as the one being recovered from, which
    would make the recovery reproduce the failure. An answer that needs to read as one piece
    is a different request, and the caller can still make one.
    """
    return {"text": "\n\n".join(part for part in parts if part), "merged": "concat"}


def policy_of(request, definition=None):
    """Resolve a split policy from the run request or a parent asset.

    The request wins because the caller paying the bill is the one who knows whether this
    particular call needs decomposing.
    """
    declared = request.get("split")
    if declared is None and definition:
        declared = definition.get("split")
    if declared is None:
        return None
    return split.validate(declared, field="split")


def plan(platform, row, app, name, state, output, params, policy, request):
    """Build the list of subtasks. Returns `(plan, waiting)`.

    `waiting` is True while an outline call is in flight, which is the one step of planning
    that needs the model. Everything else here is arithmetic on the source text.
    """
    source = str(params.get("prompt", ""))
    effective = policy
    outline = None
    if policy["strategy"] == "outline":
        outline = state.get("outline")
        if outline is None:
            child_id = state.get("outline_child")
            if child_id is None:
                child = platform.runs.submit(app, "model", {
                    "prompt": "List the section headings this material needs, one per line, "
                              "nothing else. At most %d headings.\n\n%s"
                              % (policy["max_items"], source[:24000]),
                    "max_tokens": OUTLINE_MAX_TOKENS,
                    "model_profile": params.get("model_profile")},
                    parent=row, label="outline-%s" % name)
                state["outline_child"] = child["id"]
                return None, True
            child = platform.runs.row(app, child_id)
            if child["state"] not in split.TERMINAL:
                return None, True
            titles = (split.titles_from_model(json.loads(child["result"]).get("text", ""))
                      if child["state"] == "succeeded" and child["result"] else [])
            state["outline"] = titles
            outline = titles
            if len(titles) < split.MIN_ITEMS:
                # The model did not return a usable list. A structural split is still a
                # recovery; refusing here would discard an answer one cheap call away.
                effective = dict(policy, strategy="sections")
    built = split.plan(effective, source, outline=outline,
                      evidence={"output_chars": len((output or {}).get("text", "")),
                                "finish_reason": (output or {}).get("finish_reason")})
    if built is None:
        return None, False
    state["strategy"] = built["strategy"]
    return built, False


def _child_params(state, index, params):
    """The request one subtask runs with.

    `max_tokens` is inherited from the call being recovered rather than invented: the budget
    the caller declared for the whole answer is the right ceiling for one section of it, and
    re-deciding it here would make the fan-out cost something nobody wrote down.
    """
    items = state.get("items") or []
    child = {"prompt": split.prompt_for(items[index], index + 1, len(items),
                                        str(params.get("prompt", "")))}
    for field in ("max_tokens", "model_profile", "model_category", "timeout_ms"):
        if params.get(field) is not None:
            child[field] = params[field]
    return child


def recover(platform, row, app, label, output, params, policy, request):
    """Drive the split. Returns `(verdict, value)`.

    `("wait", None)` while children are in flight, `("done", value)` once the subtasks are
    merged, `("skip", None)` when there is nothing to do - no policy, no levels left, or
    nothing worth cutting. Giving up returns the truncated text rather than failing.
    """
    state = params.setdefault("split", {})
    if "phase" not in state:
        state.update({"phase": "plan", "level": 0, "children": {}, "results": {}, "failed": []})

    if state["phase"] == "plan":
        if state["level"] >= policy["max_levels"]:
            return "skip", None
        built, waiting = plan(platform, row, app, label, state, output, params, policy, request)
        if waiting:
            return "wait", None
        if built is None:
            return "skip", None
        platform.runs.event(row["id"], "model.split", {
            "label": label, "level": state["level"], "strategy": built["strategy"],
            "items": len(built["items"]),
            # The probe that led here was paid for and produced this. Recording it is the
            # difference between a recovery that looks free and one that is honestly costed.
            "wasted_output_chars": len((output or {}).get("text", ""))})
        state["items"] = built["items"]
        state["next"] = 0
        state["phase"] = "run"
        return "wait", None

    # Subtasks are handed out a few at a time rather than all at once. An installation
    # declares how many inferences it will run for one application, and submitting the whole
    # plan in one go means the tail of it is refused outright - the concurrency ceiling is a
    # property of the installation, not of the run, so the splitter fits itself to it.
    items = state.get("items") or []
    width = max(1, int(app["manifest"].get("resources", {}).get("max_concurrent_tasks", 1)))
    in_flight = sum(1 for run_id in state["children"].values()
                    if platform.runs.row(app, run_id)["state"] not in split.TERMINAL)
    while state["next"] < len(items) and in_flight < width:
        index = int(state["next"])
        child = platform.runs.submit(app, "model", _child_params(state, index, params),
                                    parent=row,
                                    label="split-%s-%d-%d" % (label, state["level"], index))
        # String keys throughout: the checkpoint is JSON, and an int key written now comes
        # back as a string next tick. A dict holding both is unorderable.
        state["children"][str(index)] = child["id"]
        state["next"] += 1
        in_flight += 1

    settled = True
    for index, run_id in sorted((int(k), v) for k, v in state["children"].items()):
        child = platform.runs.row(app, run_id)
        if child["state"] not in split.TERMINAL:
            settled = False
            continue
        if child["state"] == "succeeded" and child["result"]:
            state["results"][str(index)] = json.loads(child["result"]).get("text", "")
        elif str(index) not in state["results"]:
            state["results"][str(index)] = PLACEHOLDER % (index + 1)
            state["failed"].append(index)
    if not settled or state["next"] < len(items):
        return "wait", None

    ordered = [state["results"].get(str(i), PLACEHOLDER % (i + 1)) for i in range(len(items))]
    merged = _merge(ordered)
    merged["degraded"] = bool(state["failed"])
    merged["split_strategy"] = state.get("strategy")
    merged["model"] = (output or {}).get("model")
    merged["simulated"] = (output or {}).get("simulated", False)
    merged["finish_reason"] = "stop"
    return "done", merged


__all__ = ["SUBTASK_INLINE_LIMIT", "PLACEHOLDER", "truncated", "policy_of", "recover", "plan"]
