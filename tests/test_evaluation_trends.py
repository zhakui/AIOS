"""Evaluation datasets, recorded metrics, trends and regression comparison.

Contracts: 12-evaluation-trends.md.
"""
import json
import time
import unittest

from aios.infra.errors import AiosError
from aios.models import FixtureBackend
from tests.test_core import ADMIN, manifest
from tests.test_platform import PlatformCase

EVAL_PERMISSIONS = ["agent.register", "agent.read", "agent.run", "ai.generate", "tool.read",
                    "dataset.register", "dataset.read", "dataset.share", "evaluation.run"]


class EvalTrendCase(PlatformCase):
    def install_eval_app(self, application_id="com.example.eval"):
        m = manifest(application_id, list(EVAL_PERMISSIONS))
        m["resources"].update({"ai": {"model_calls": 1024, "tool_calls": 32, "child_runs": 64,
                                      "max_tokens": 134217728, "timeout_ms": 120000}})
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": m, "grants": m["permissions"]})
        token = installed["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        return token, installed["installation_id"]

    def register_agent_for(self, token, instructions="echo", name="greeter", version="1.0.0"):
        return self.core.dispatch(token, "agent.register", {
            "name": name, "version": version,
            "definition": {"instructions": instructions, "tools": [], "max_steps": 1}})["id"]

    def register_dataset(self, token, cases, name="cases", version="1.0.0"):
        return self.core.dispatch(token, "dataset.register",
                                  {"name": name, "version": version, "definition": {"cases": cases}})

    def run_eval(self, token, agent_id, key, **params):
        run = self.core.dispatch(token, "evaluation.run",
                                 {"agent_id": agent_id, "idempotency_key": key, **params})
        for _ in range(500):
            state = self.core.dispatch(token, "run.get", {"run_id": run["id"]})
            if state["state"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                self.assertEqual(state["state"], "succeeded", state.get("error"))
                return run["id"], state["result"]
            time.sleep(0.01)
        self.fail("evaluation run did not settle")

    def metric_rows(self, owner=None):
        sql = "SELECT * FROM eval_results" + (" WHERE owner=?" if owner else "")
        return self.core.store.db.execute(sql, (owner,) if owner else ()).fetchall()


TWO_CASES = [
    {"name": "hello", "input": "hello", "contains": ["hello"]},
    {"name": "zzz", "input": "bye", "contains": ["zzz"]},
]


class DatasetAssetTests(EvalTrendCase):
    def test_a_dataset_registers_as_a_versioned_asset(self):
        token, _ = self.install_eval_app()
        dataset = self.register_dataset(token, TWO_CASES)
        self.assertEqual(dataset["kind"], "dataset")
        self.assertEqual(dataset["version"], "1.0.0")
        self.assertTrue(dataset["digest"])
        listed = self.core.dispatch(token, "dataset.list", {})
        self.assertEqual(len(listed), 1)
        fetched = self.core.dispatch(token, "dataset.get", {"dataset_id": dataset["id"]})
        self.assertEqual(len(fetched["definition"]["cases"]), 2)

    def test_dataset_versions_are_immutable(self):
        token, _ = self.install_eval_app()
        self.register_dataset(token, TWO_CASES)
        with self.assertRaises(AiosError) as caught:
            self.register_dataset(token, [{"name": "x", "input": "x", "contains": ["x"]}])
        self.assertEqual(caught.exception.code, "VERSION_CONFLICT")
        # identical content under the same version is an idempotent re-publish
        again = self.register_dataset(token, TWO_CASES)
        self.assertTrue(again["id"])

    def test_a_malformed_dataset_is_rejected(self):
        token, _ = self.install_eval_app()
        with self.assertRaises(AiosError):
            self.register_dataset(token, [])
        with self.assertRaises(AiosError):
            self.register_dataset(token, [{"name": "x", "input": "x"}])  # no assertion
        with self.assertRaises(AiosError):
            self.register_dataset(token, [{"name": "x", "input": "x", "contains": ["x"],
                                           "surprise": "field"}])
        with self.assertRaises(AiosError):
            self.register_dataset(token, [{"name": "dup", "input": "a", "contains": ["a"]},
                                          {"name": "dup", "input": "b", "contains": ["b"]}])

    def test_registering_a_dataset_needs_the_dataset_grant(self):
        m = manifest("com.example.nodataset", ["agent.run", "agent.register", "agent.read",
                                               "ai.generate", "evaluation.run"])
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": m, "grants": m["permissions"]})
        token = installed["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        with self.assertRaises(AiosError) as caught:
            self.register_dataset(token, TWO_CASES)
        self.assertEqual(caught.exception.code, "PERMISSION_DENIED")


class RecordedMetricsTests(EvalTrendCase):
    def test_an_evaluation_records_metrics_attributed_to_agent_and_dataset(self):
        token, _ = self.install_eval_app()
        agent = self.register_agent_for(token)
        dataset = self.register_dataset(token, TWO_CASES)
        run_id, result = self.run_eval(token, agent, "e1", dataset_id=dataset["id"])
        recorded = self.core.dispatch(token, "evaluation.result", {"run_id": run_id})
        self.assertEqual(recorded["total"], 2)
        self.assertEqual(recorded["passed"], 1)
        self.assertEqual(recorded["failed_cases"], ["zzz"])
        self.assertEqual(recorded["dataset_version"], "1.0.0")
        self.assertTrue(recorded["agent_digest"])
        self.assertTrue(recorded["dataset_digest"])
        self.assertAlmostEqual(recorded["pass_rate"], 0.5)

    def test_inline_cases_still_work_and_record_without_a_dataset(self):
        token, _ = self.install_eval_app()
        agent = self.register_agent_for(token)
        run_id, result = self.run_eval(token, agent, "e1",
                                       cases=[{"input": "hi", "contains": ["hi"]}])
        recorded = self.core.dispatch(token, "evaluation.result", {"run_id": run_id})
        self.assertEqual(recorded["passed"], 1)
        self.assertIsNone(recorded["dataset_id"])
        self.assertIsNone(recorded["dataset_version"])

    def test_a_revoked_dataset_is_rejected_at_submission_not_mid_run(self):
        token, _ = self.install_eval_app()
        agent = self.register_agent_for(token)
        dataset = self.register_dataset(token, TWO_CASES)
        self.core.dispatch(token, "dataset.revoke", {"dataset_id": dataset["id"]})
        before = len(self.metric_rows())
        with self.assertRaises(AiosError):
            self.core.dispatch(token, "evaluation.run",
                               {"agent_id": agent, "dataset_id": dataset["id"],
                                "idempotency_key": "e-revoked"})
        self.assertEqual(len(self.metric_rows()), before,
                         "a rejected submission must not consume a run or record metrics")

    def test_recording_is_idempotent_per_run(self):
        token, _ = self.install_eval_app()
        agent = self.register_agent_for(token)
        dataset = self.register_dataset(token, TWO_CASES)
        run_id, result = self.run_eval(token, agent, "e1", dataset_id=dataset["id"])
        app = self.core._resolve_app(self.core.store.db.execute(
            "SELECT id FROM apps WHERE manifest LIKE ?", ("%com.example.eval%",)).fetchone()["id"],
            "driver")
        row = self.core.store.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        asset = self.core.dispatch(token, "dataset.get", {"dataset_id": dataset["id"]})
        again = self.core.platform.evaluations.record(app, row, result["cases"], asset)
        self.assertEqual(again["total"], 2)
        self.assertEqual(len([r for r in self.metric_rows() if r["run_id"] == run_id]), 1,
                         "re-recording a run must not double-count the trend")

    def test_another_installation_cannot_read_the_metrics(self):
        token, _ = self.install_eval_app()
        agent = self.register_agent_for(token)
        run_id, _ = self.run_eval(token, agent, "e1", cases=[{"input": "x", "contains": ["x"]}])
        other, _ = self.install_eval_app("com.example.other")
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(other, "evaluation.result", {"run_id": run_id})
        self.assertEqual(caught.exception.code, "NOT_FOUND")

    def test_uninstall_cascades_to_recorded_metrics(self):
        token, installation_id = self.install_eval_app()
        agent = self.register_agent_for(token)
        self.run_eval(token, agent, "e1", cases=[{"input": "x", "contains": ["x"]}])
        self.assertTrue(self.metric_rows(installation_id))
        self.core.dispatch(ADMIN, "admin.apps.uninstall", {"app_id": installation_id})
        self.assertEqual(self.metric_rows(installation_id), [])


class TrendTests(EvalTrendCase):
    def test_trend_aggregates_recorded_runs_oldest_first(self):
        token, _ = self.install_eval_app()
        agent = self.register_agent_for(token)
        dataset = self.register_dataset(token, TWO_CASES)
        for i in range(3):
            self.run_eval(token, agent, "e%d" % i, dataset_id=dataset["id"])
        trend = self.core.dispatch(token, "evaluation.trend", {"agent_id": agent})
        self.assertEqual(trend["evaluations"], 3)
        self.assertEqual(len(trend["points"]), 3)
        self.assertEqual(trend["pass_rate"]["first"], 0.5)
        self.assertEqual(trend["pass_rate"]["last"], 0.5)
        self.assertEqual(trend["pass_rate"]["trend"], 0.0)
        created = [p["created"] for p in trend["points"]]
        self.assertEqual(created, sorted(created))

    def test_trend_reports_distinct_agent_digests_so_prompt_edits_are_visible(self):
        token, _ = self.install_eval_app()
        dataset = self.register_dataset(token, TWO_CASES)
        v1 = self.register_agent_for(token, "echo version one")
        self.run_eval(token, v1, "e1", dataset_id=dataset["id"])
        v2 = self.register_agent_for(token, "echo version two, rewritten", version="1.1.0")
        self.run_eval(token, v2, "e2", dataset_id=dataset["id"])
        # trend is keyed by agent_id; the two versions have different ids, so filter by dataset
        trend = self.core.dispatch(token, "evaluation.trend",
                                   {"agent_id": v2, "dataset_id": dataset["id"]})
        self.assertEqual(trend["evaluations"], 1)
        self.assertEqual(len(trend["distinct_agent_digests"]), 1)
        both = self.core.store.db.execute(
            "SELECT DISTINCT agent_digest FROM eval_results").fetchall()
        self.assertEqual(len(both), 2, "a prompt edit must change the recorded digest")

    def test_trend_is_scoped_to_the_owner(self):
        token, _ = self.install_eval_app()
        agent = self.register_agent_for(token)
        self.run_eval(token, agent, "e1", cases=[{"input": "x", "contains": ["x"]}])
        other, _ = self.install_eval_app("com.example.other2")
        trend = self.core.dispatch(other, "evaluation.trend", {"agent_id": agent})
        self.assertEqual(trend["evaluations"], 0)


class CompareTests(EvalTrendCase):
    def test_compare_reports_fixed_cases(self):
        token, _ = self.install_eval_app()
        dataset = self.register_dataset(token, [{"name": "hello", "input": "hello",
                                                 "contains": ["hello"]}])
        agent = self.register_agent_for(token)

        class SilentBackend(FixtureBackend):
            def generate(self, prompt, max_tokens, timeout):
                return {"text": "nothing", "model": "silent", "backend": "silent",
                        "simulated": True, "usage": {"input_characters": len(prompt)}}

        self.core.runtime.backend = SilentBackend()
        baseline, _ = self.run_eval(token, agent, "base", dataset_id=dataset["id"])
        self.core.runtime.backend = FixtureBackend()
        candidate, _ = self.run_eval(token, agent, "cand", dataset_id=dataset["id"])
        report = self.core.dispatch(token, "evaluation.compare",
                                    {"baseline_run_id": baseline, "candidate_run_id": candidate})
        self.assertEqual(report["verdict"], "improved")
        self.assertEqual(report["fixed_cases"], ["hello"],
                         "the case that used to fail and now passes must be named")
        self.assertEqual(report["regressed_cases"], [])

    def test_compare_requires_the_same_dataset_version(self):
        token, _ = self.install_eval_app()
        agent = self.register_agent_for(token)
        v1 = self.register_dataset(token, TWO_CASES, name="s", version="1.0.0")
        v2 = self.register_dataset(token, TWO_CASES, name="s", version="1.1.0")
        # identical case content but different versions: still not comparable
        r1, _ = self.run_eval(token, agent, "r1", dataset_id=v1["id"])
        r2, _ = self.run_eval(token, agent, "r2", dataset_id=v2["id"])
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "evaluation.compare",
                               {"baseline_run_id": r1, "candidate_run_id": r2})
        self.assertEqual(caught.exception.code, "CONFLICT")

    def test_compare_same_dataset_reports_verdict_and_prompt_change(self):
        token, _ = self.install_eval_app()
        dataset = self.register_dataset(token, TWO_CASES)
        v1 = self.register_agent_for(token, "echo version one")
        baseline, _ = self.run_eval(token, v1, "base", dataset_id=dataset["id"])
        v2 = self.register_agent_for(token, "echo rewritten prompt", version="1.1.0")
        candidate, _ = self.run_eval(token, v2, "cand", dataset_id=dataset["id"])
        report = self.core.dispatch(token, "evaluation.compare",
                                    {"baseline_run_id": baseline, "candidate_run_id": candidate})
        self.assertEqual(report["verdict"], "unchanged")
        self.assertTrue(report["prompt_changed"],
                        "different agent digests must surface as prompt_changed")
        self.assertEqual(report["regressed_cases"], [])
        self.assertEqual(report["unresolved_failures"], ["zzz"])

    def test_compare_names_a_regression_explicitly(self):
        token, _ = self.install_eval_app()
        dataset = self.register_dataset(token, [{"name": "hello", "input": "hello",
                                                 "contains": ["hello"]}])
        v1 = self.register_agent_for(token, "echo")
        baseline, _ = self.run_eval(token, v1, "base", dataset_id=dataset["id"])
        # a backend change that now fails the same case: use an agent bound to a broken echo
        class SilentBackend(FixtureBackend):
            def generate(self, prompt, max_tokens, timeout):
                return {"text": "nothing", "model": "silent", "backend": "silent",
                        "simulated": True, "usage": {"input_characters": len(prompt)}}
        self.core.runtime.backend = SilentBackend()
        v2 = self.register_agent_for(token, "echo with new prompt", version="1.1.0")
        candidate, _ = self.run_eval(token, v2, "cand", dataset_id=dataset["id"])
        report = self.core.dispatch(token, "evaluation.compare",
                                    {"baseline_run_id": baseline, "candidate_run_id": candidate})
        self.assertEqual(report["verdict"], "regressed")
        self.assertEqual(report["regressed_cases"], ["hello"],
                         "the case that used to pass and now fails must be named")
        self.assertTrue(report["prompt_changed"])

    def test_compare_refuses_unnamed_positional_cases(self):
        token, _ = self.install_eval_app()
        agent = self.register_agent_for(token)
        r1, _ = self.run_eval(token, agent, "r1", cases=[{"input": "a", "contains": ["a"]}])
        r2, _ = self.run_eval(token, agent, "r2", cases=[{"input": "b", "contains": ["zzz"]}])
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "evaluation.compare",
                               {"baseline_run_id": r1, "candidate_run_id": r2})
        self.assertEqual(caught.exception.code, "CONFLICT")

    def test_compare_refuses_identical_runs(self):
        token, _ = self.install_eval_app()
        agent = self.register_agent_for(token)
        run_id, _ = self.run_eval(token, agent, "r1", cases=[{"input": "a", "contains": ["a"]}])
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "evaluation.compare",
                               {"baseline_run_id": run_id, "candidate_run_id": run_id})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")


class SdkSurfaceTests(EvalTrendCase):
    """The high-level SDK facade must reach the new RPCs with the right method names."""

    class Dispatcher:
        def __init__(self, core, token):
            self.core, self.token = core, token
        def call(self, method, params):
            return self.core.dispatch(self.token, method, params)

    def sdk(self, token):
        from aios.sdk.facades import Datasets, Evaluation
        return Datasets(self.Dispatcher(self.core, token)), Evaluation(self.Dispatcher(self.core, token))

    def test_sdk_evaluation_and_dataset_facades_reach_the_rpcs(self):
        token, _ = self.install_eval_app()
        datasets, evaluation = self.sdk(token)
        agent = self.register_agent_for(token)
        dataset = datasets.register("sdk-cases", {"cases": [
            {"name": "hello", "input": "hello", "contains": ["hello"]}]})
        self.assertEqual(dataset["kind"], "dataset")
        # dataset_id path through the SDK run()
        run = evaluation.run(agent, dataset_id=dataset["id"]).wait()
        self.assertEqual(run["result"]["metrics"]["passed"], 1)
        recorded = evaluation.result(run["id"])
        self.assertEqual(recorded["passed"], 1)
        trend = evaluation.trend(agent)
        self.assertEqual(trend["evaluations"], 1)
        # compare needs two runs; use a second evaluation with a fresh key
        run2 = evaluation.run(agent, dataset_id=dataset["id"]).wait()
        report = evaluation.compare(run["id"], run2["id"])
        self.assertEqual(report["verdict"], "unchanged")


if __name__ == "__main__":
    unittest.main()
