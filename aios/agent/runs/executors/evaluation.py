"""Deterministic agent evaluation with recorded replay.

A case may also declare a `judge` (DDS-053): after the deterministic assertions pass,
the executor calls the model once with judge_prompt + the case input + the output, and
records the score. The judge is never the only assertion (a case without any deterministic
check and a judge is allowed, but the deterministic ones are free and run first); a judge
model that fails records the case as an error rather than crashing the run.
"""
from ..engine import WAIT
from ....policy import permit, schema_check, schema_validate
from ....infra.errors import AiosError, require, text
from ....infra.database.store import encode


def step_evaluation(platform, app, row, request, checkpoint):
    permit(app, "agent.run")
    agent_id = text(request.get("agent_id"), "agent_id", 128)
    dataset = None
    if checkpoint.get("dataset_pinned"):
        dataset = platform.assets.get(app, "dataset", checkpoint["dataset_pinned"])
        cases = dataset["definition"]["cases"]
    else:
        cases, dataset = platform.evaluations.dataset_cases(app, request)
        if dataset is not None:
            # Pin the resolved dataset into the checkpoint so every case in this run is
            # scored against the same version, even if the asset changes mid-run.
            checkpoint["dataset_pinned"] = dataset["id"]
            checkpoint["dataset_version"] = dataset["version"]
    require(isinstance(cases, list) and 1 <= len(cases) <= 64
            and all(isinstance(case, dict) for case in cases),
            "INVALID_ARGUMENT", "evaluation requires 1..64 cases")
    results = checkpoint.setdefault("cases", [])
    index = len(results)
    if index == len(cases):
        summary = {"cases": results, "passed": sum(r["passed"] for r in results), "total": len(results),
                   "evaluator": "deterministic-contract-assertions"}
        # Record once, at the terminal step. Repeating this on a resumed run would append a
        # duplicate metric row and make the trend double-count.
        if not checkpoint.get("recorded"):
            summary["metrics"] = platform.evaluations.record(app, row, results, dataset)
            checkpoint["recorded"] = True
        if dataset is not None:
            summary["dataset"] = {"dataset_id": dataset["id"], "version": dataset["version"],
                                  "digest": dataset["digest"]}
        return summary
    case = cases[index]
    try:
        result = platform.router._child(app, row, checkpoint, "case-" + str(index), "agent", {"agent_id": agent_id, "input": case.get("input", "")})
    except AiosError as error:
        if error.code != "CHILD_FAILED":
            raise
        results.append({"index": index, "passed": False, "error": error.as_dict()})
        platform.runs.save(row, checkpoint)
        return WAIT
    if result is WAIT:
        return WAIT
    output = result.get("text", encode(result))
    checks = []
    for fragment in case.get("contains", []):
        checks.append(isinstance(fragment, str) and fragment in output)
    for fragment in case.get("not_contains", []):
        checks.append(isinstance(fragment, str) and fragment not in output)
    if case.get("output_schema"):
        try:
            schema_check(case["output_schema"])
            schema_validate(result.get("structured", result), case["output_schema"])
            checks.append(True)
        except AiosError:
            checks.append(False)
    judge_result = None
    if case.get("judge"):
        judge_result = _judge(platform, app, row, checkpoint, case, case.get("input", ""), output)
        if judge_result is WAIT:
            return WAIT
        if isinstance(judge_result, AiosError):
            # A judge model that cannot be reached (quota, backend down) is a case error,
            # not a run failure: the other cases' results must survive.
            results.append({"index": index, "name": case.get("name"), "passed": False,
                            "error": judge_result.as_dict(), "output": result})
            platform.runs.save(row, checkpoint)
            return WAIT
        checks.append(judge_result["score"] >= judge_result["min_score"])
    # Carry the case name into the result so a later comparison can name the case instead of
# pointing at a position.
    record = {"index": index, "name": case.get("name"), "passed": all(checks),
              "assertions": len(checks), "output": result}
    if judge_result is not None:
        record["judge"] = judge_result
    results.append(record)
    platform.runs.save(row, checkpoint)
    return WAIT


def _judge(platform, app, row, checkpoint, case, case_input, output):
    """One judge model call. Returns {score, min_score, rationale} or an AiosError."""
    judge = case["judge"]
    min_score = judge.get("min_score", 0.7)
    prompt = (judge["judge_prompt"] + "\n\n[input] " + case_input +
              "\n\n[output] " + (output or "") + "\n\nRespond with JSON "
              '{"score": <0..1 number>, "rationale": "<short reason>"} only.')
    try:
        task = platform.router._child(app, row, checkpoint, "judge", "model",
                                      {"prompt": prompt, "output_schema": {
                                          "type": "object",
                                          "properties": {"score": {"type": "number"},
                                                         "rationale": {"type": "string"}},
                                          "required": ["score"]}})
    except AiosError as error:
        return error
    if task is WAIT:
        return WAIT
    try:
        structured = task.get("structured") or {}
        score = float(structured.get("score", 0.0))
        require(0.0 <= score <= 1.0, "INVALID_ARGUMENT", "judge score outside 0..1")
    except (AiosError, TypeError, ValueError) as error:
        return AiosError("INVALID_ARGUMENT", f"judge returned an unusable score: {error}")
    return {"score": round(score, 4), "min_score": min_score,
            "rationale": str(structured.get("rationale", ""))[:512]}
