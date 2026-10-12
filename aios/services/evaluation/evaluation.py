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
from ...policy import permit, readable
from ...infra.database.store import encode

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

    # ---- recording -------------------------------------------------------------
    def record(self, app, row, results, dataset):
        """Persist one evaluation's metrics, attributed to agent digest and dataset version.

        Idempotent per run_id: if the process dies between this insert and the run's
        terminal state being persisted, the recovered run re-executes its final step -
        and without this check it would append a second metric row and double-count the
        trend. The checkpoint flag cannot cover that window because it is never saved
        after the terminal step returns.
        """
        existing = self.store.db.execute(
            "SELECT * FROM eval_results WHERE run_id=?", (row["id"],)).fetchone()
        if existing is not None:
            view = self._row_view(existing)
            return {"total": view["total"], "passed": view["passed"], "pass_rate": view["pass_rate"],
                    "assertions": view["assertions"], "failed_cases": view["failed_cases"],
                    "agent_digest": view["agent_digest"], "dataset_id": view["dataset_id"],
                    "dataset_version": view["dataset_version"]}
        # `row` is the raw sqlite Row: `request`/`usage` are JSON-encoded TEXT, not dicts.
        request = json.loads(row["request"])
        usage = json.loads(row["usage"])
        # Resolve agent safely: if it's unavailable at record time (e.g., just revoked), treat digest as empty.
        agent = None
        agent_id = request.get("agent_id")
        if agent_id:
            try:
                agent = self.platform.assets.get(app, "agent", agent_id)
            except AiosError:
                agent = None
        total = len(results)
        passed = sum(1 for r in results if r["passed"])
        assertions = sum(r.get("assertions", 0) for r in results)
        # Cases that failed, by name where the dataset gave one. This is the field a
        # regression report is read from, so it is stored rather than recomputed.
        failed = []
        for index, entry in enumerate(results):
            if not entry["passed"]:
                case = results[index].get("name") or (dataset["definition"]["cases"][index].get("name")
                                                        if dataset and index < len(dataset["definition"]["cases"]) else None)
                failed.append(case if case else "case-%d" % index)
        now = time.time()
        self.store.db.execute(
            "INSERT INTO eval_results(run_id,owner,user_id,agent_id,agent_digest,dataset_id,"
            "dataset_version,dataset_digest,total,passed,assertions,failed_cases,pass_rate,"
            "model_calls,tool_calls,elapsed_ms,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (             row["id"], app["id"], app["user_id"], agent_id if agent_id else "",
             agent["digest"] if agent else "", dataset["id"] if dataset else None,
             dataset["version"] if dataset else None, dataset["digest"] if dataset else None,
             total, passed, assertions, encode(failed),
             round(passed / total, 6) if total else 0.0,
             usage["model_calls"], usage["tool_calls"],
             int((now - row["created"]) * 1000), now))
        return {"total": total, "passed": passed, "pass_rate": round(passed / total, 6) if total else 0.0,
                "assertions": assertions, "failed_cases": failed,
                "agent_digest": agent["digest"] if agent else "",
                "dataset_id": dataset["id"] if dataset else None,
                "dataset_version": dataset["version"] if dataset else None}

    # ---- reading ---------------------------------------------------------------
    def _row_view(self, row):
        return {"run_id": row["run_id"], "agent_id": row["agent_id"], "agent_digest": row["agent_digest"],
                "dataset_id": row["dataset_id"], "dataset_version": row["dataset_version"],
                "dataset_digest": row["dataset_digest"], "total": row["total"], "passed": row["passed"],
                "assertions": row["assertions"], "failed_cases": json.loads(row["failed_cases"]),
                "pass_rate": row["pass_rate"], "model_calls": row["model_calls"],
                "tool_calls": row["tool_calls"], "elapsed_ms": row["elapsed_ms"],
                "created": row["created"]}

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
        return self._row_view(self._owned(app, params))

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
        points = [self._row_view(r) for r in rows]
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
        return {"baseline": self._row_view(baseline), "candidate": self._row_view(candidate),
                "same_agent_digest": baseline["agent_digest"] == candidate["agent_digest"],
                "prompt_changed": baseline["agent_digest"] != candidate["agent_digest"],
                "pass_rate": {"baseline": baseline["pass_rate"], "candidate": candidate["pass_rate"],
                              "delta": round(candidate["pass_rate"] - baseline["pass_rate"], 6)},
                "fixed_cases": fixed, "regressed_cases": regressed,
                "unresolved_failures": sorted(before & after),
                "verdict": "regressed" if candidate["pass_rate"] < baseline["pass_rate"]
                           else "improved" if candidate["pass_rate"] > baseline["pass_rate"]
                           else "unchanged"}