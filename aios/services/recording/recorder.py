"""The write sink for evaluation metrics, and the decoder for the table it writes.

`services/evaluation/` answers questions about recorded evaluations - a result, a trend, a
baseline/candidate diff - and is reached through the `evaluation.*` namespace. This module
is the other half: the one place a finished run's metrics become a row, plus the single
decoder for that row.

The split exists because the two halves have opposite exposure. Reading a trend is an RPC
with a permission and a cost bound; recording is a side effect of a run that already passed
its own gates, so no application may write a metric. An evaluation writes its own history by
running.

`row_view` lives here rather than in the query module so the decoder for a column cannot
drift from the encoder for it: the writer and the reader are the only two places that know
what `failed_cases` is.
"""
import json
import time

from ...infra.database.store import encode
from ...infra.errors import AiosError

__all__ = ["Recorder", "row_view"]


def row_view(row):
    """Decode one `eval_results` row into the shape the query side reports."""
    return {"run_id": row["run_id"], "agent_id": row["agent_id"],
            "agent_digest": row["agent_digest"], "dataset_id": row["dataset_id"],
            "dataset_version": row["dataset_version"], "dataset_digest": row["dataset_digest"],
            "total": row["total"], "passed": row["passed"], "assertions": row["assertions"],
            "failed_cases": json.loads(row["failed_cases"]), "pass_rate": row["pass_rate"],
            "model_calls": row["model_calls"], "tool_calls": row["tool_calls"],
            "elapsed_ms": row["elapsed_ms"], "created": row["created"]}


class Recorder:
    """Persists one evaluation's metrics, attributed to agent digest and dataset version.

    Constructed by the platform and reached from the evaluation executor, not over RPC.
    """

    def __init__(self, platform):
        self.platform = platform
        self.core = platform.core
        self.store = platform.core.store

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
            view = row_view(existing)
            return {"total": view["total"], "passed": view["passed"], "pass_rate": view["pass_rate"],
                    "assertions": view["assertions"], "failed_cases": view["failed_cases"],
                    "agent_digest": view["agent_digest"], "dataset_id": view["dataset_id"],
                    "dataset_version": view["dataset_version"]}
        # `row` is the raw sqlite Row: `request`/`usage` are JSON-encoded TEXT, not dicts.
        request = json.loads(row["request"])
        usage = json.loads(row["usage"])
        # Resolve agent safely: if it's unavailable at record time (e.g., just revoked),
        # treat the digest as empty rather than failing the record.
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