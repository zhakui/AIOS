"""Deterministic agent evaluation with recorded replay."""
from ...agent.runs.engine import WAIT
from ...policy import permit, schema_check, schema_validate
from ...infra.errors import AiosError, require, text
from ...infra.database.store import encode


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
        result = platform._child(app, row, checkpoint, "case-" + str(index), "agent", {"agent_id": agent_id, "input": case.get("input", "")})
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
    # Carry the case name into the result so a later comparison can name the case instead of
# pointing at a position.
    results.append({"index": index, "name": case.get("name"), "passed": all(checks),
                    "assertions": len(checks), "output": result})
    platform.runs.save(row, checkpoint)
    return WAIT
