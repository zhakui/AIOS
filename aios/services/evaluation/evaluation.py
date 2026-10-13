"""Evaluation datasets, recorded metrics, trends and regression comparison.

`evaluation.run` already produced a pass count. What was missing for prompt engineering to
scale was remembering it: this module records one metric row per evaluation run, attributes
it to both the dataset version and the *agent digest*, and turns a pile of rows into a
trend or a baseline/candidate diff.

Two design points carry the weight:

* **The agent digest is recorded, not just the agent id.** A prompt edit changes the
  digest. Comparing two runs of the same agent id without the digest would silently mix a
  prompt change into a model-change comparison.
* **Comparison requires a shared dataset version.** Diffing pass/fail across different
  datasets is meaningless, so `compare` refuses it instead of reporting a plausible number.
"""
import json
import time

from ...agent import definitions
from ...agent.runs.engine import PERMISSIONS
from ...infra.errors import AiosError, integer, require, text
from ...policy import permit
from ...infra.database.store import encode
from ..recording import row_view

# A trend is a series of recorded evaluations; cap it so a long-lived installation cannot
# make the RPC arbitrarily expensive.
MAX_TREND_POINTS = 100


class Evaluations:
    def __init__(self, platform):
        self.platform = platform
        self.core = platform.core
        self.store = platform.core.store

    # ---- datasets --------------------------------------------------------------
    def dataset_cases(self, app, params):
        """Resolve the cases for an evaluation: inline, or from a pinned dataset version."""
        dataset_id = params.get("dataset_id")
        if dataset_id is None:
            return params.get("cases"), None
        asset = self.platform.assets.get(app, "dataset", dataset_id)
        require(not asset["revoked"], "NOT_FOUND", "dataset revoked")
        return asset["definition"]["cases"], asset

    def record(self, app, row, results, dataset):
        """Persist this run's metrics. The write itself belongs to services/recording/;
        it is a side effect of the run, not something an application may ask for."""
        return self.platform.recorder.record(app, row, results, dataset)


    # ---- reading ---------------------------------------------------------------

    def _owned(self, app, params, *, latest=False):
        """Load one recorded evaluation owned by this installation."""
        permit(app, "evaluation.run")
        run_id = params.get("run_id")
        require(run_id, "INVALID_ARGUMENT", "run_id required")
        row = self.store.db.execute("SELECT * FROM eval_results WHERE run_id=?", (run_id,)).fetchone()
        require(row is not None and row["owner"] == app["id"] and row["user_id"] == app["user_id"],
                "NOT_FOUND", "no recorded evaluation for this run")
        return row

    def result(self, app, params):
        return row_view(self._owned(app, params))

    def trend(self, app, params):
        """Recorded evaluations for one agent over time, oldest first."""
        permit(app, "evaluation.run")
        agent_id = text(params.get("agent_id"), "agent_id", 128)
        limit = integer(params.get("limit", 20), "limit", 1, MAX_TREND_POINTS)
        dataset_id = params.get("dataset_id")
        if dataset_id:
            rows = self.store.db.execute(
                "SELECT * FROM eval_results WHERE owner=? AND user_id=? AND agent_id=? AND dataset_id=? "
                "ORDER BY created ASC LIMIT ?",
                (app["id"], app["user_id"], agent_id, dataset_id, limit)).fetchall()
        else:
            rows = self.store.db.execute(
                "SELECT * FROM eval_results WHERE owner=? AND user_id=? AND agent_id=? "
                "ORDER BY created ASC LIMIT ?",
                (app["id"], app["user_id"], agent_id, limit)).fetchall()
        points = [row_view(r) for r in rows]
        rates = [p["pass_rate"] for p in points]
        return {"agent_id": agent_id, "evaluations": len(points), "points": points,
                "pass_rate": {"first": rates[0], "last": rates[-1],
                              "min": min(rates), "max": max(rates),
                              "mean": round(sum(rates) / len(rates), 6),
                              "trend": round(rates[-1] - rates[0], 6)} if rates else None,
                "distinct_agent_digests": sorted({p["agent_digest"] for p in points if p["agent_digest"]})}

    def compare(self, app, params):
        """Diff two recorded evaluations. Both must share a dataset version."""
        permit(app, "evaluation.run")
        baseline = self._owned(app, {"run_id": params.get("baseline_run_id")})
        candidate = self._owned(app, {"run_id": params.get("candidate_run_id")})
        require(baseline["run_id"] != candidate["run_id"], "INVALID_ARGUMENT",
                "baseline and candidate must differ")
        require(baseline["dataset_id"] == candidate["dataset_id"]
                and baseline["dataset_version"] == candidate["dataset_version"],
                "CONFLICT", "comparison requires the same dataset version")
        before = set(json.loads(baseline["failed_cases"]))
        after = set(json.loads(candidate["failed_cases"]))
        # A case is only identifiable across runs if the dataset named it; positional
        # "case-3" labels would silently compare different questions.
        require(all(not c.startswith("case-") for c in before | after),
                "CONFLICT", "comparison needs a dataset whose cases all carry names")
        # failed in baseline but not now -> the change fixed it
        fixed = sorted(before - after)
        # passing in baseline but failing now -> the change broke it
        regressed = sorted(after - before)
        return {"baseline": row_view(baseline), "candidate": row_view(candidate),
                "same_agent_digest": baseline["agent_digest"] == candidate["agent_digest"],
                "prompt_changed": baseline["agent_digest"] != candidate["agent_digest"],
                "pass_rate": {"baseline": baseline["pass_rate"], "candidate": candidate["pass_rate"],
                              "delta": round(candidate["pass_rate"] - baseline["pass_rate"], 6)},
                "fixed_cases": fixed, "regressed_cases": regressed,
                "unresolved_failures": sorted(before & after),
                "verdict": "regressed" if candidate["pass_rate"] < baseline["pass_rate"]
                           else "improved" if candidate["pass_rate"] > baseline["pass_rate"]
                           else "unchanged"}