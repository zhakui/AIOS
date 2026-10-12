"""The air-quality Workflow works with no platform change at all.

It is a declarative DAG of two `builtin.network.request` nodes: the first resolves a
place name, and the second builds its path from the first node's result. Only existing
mechanisms are exercised - `workflow.register`, the tool gate, the network proxy and its
budgets - so this file is also the regression guard for that composition.

It is a **Workflow** (orchestration layer), not a Skill (method layer): a Skill carries
no DAG any more, and `skill.register` refuses one. See contracts/00-glossary.md.

Endpoints are local stubs; no external service is contacted and no provider contract is
assumed anywhere in the platform.
"""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from tests.test_core import ADMIN, manifest

WORKFLOW_FILE = (Path(__file__).resolve().parents[1]
                 / "examples" / "chat_demo" / "workflow-air-quality.json")


class AirQualityWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        self.hits = []
        self.air = {"current": {"pm2_5": 18.4, "european_aqi": 47, "us_aqi": 63},
                    "current_units": {"pm2_5": "ug/m3"}}
        self.geo = {"results": [{"name": "Chengdu", "admin1": "Sichuan", "country": "China",
                                 "latitude": 30.66667, "longitude": 104.06667}]}
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.hits.append(self.path)
                body = json.dumps(owner.geo if "/search" in self.path else owner.air).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.port = self.server.server_port
        self.core.dispatch(ADMIN, "admin.network.configure", {
            "service": "geocode", "config": {
                "base_url": f"http://127.0.0.1:{self.port}/v1/search"}})
        self.core.dispatch(ADMIN, "admin.network.configure", {
            "service": "air-quality", "config": {
                "base_url": f"http://127.0.0.1:{self.port}/v1/air-quality"}})

        m = manifest()
        m["resources"]["network"] = {"services": ["geocode", "air-quality"],
                                     "budget_bytes": 1048576, "max_response_bytes": 65536}
        grants = sorted(set(m["permissions"]) | {"network.request", "tool.invoke",
                                                 "tool.read", "workflow.execute",
                                                 "workflow.read", "workflow.register"})
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": grants})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.temp.cleanup()

    def register_workflow(self):
        document = json.loads(WORKFLOW_FILE.read_text(encoding="utf-8"))
        return self.core.dispatch(self.token, "workflow.register", document)["id"]

    def run_workflow(self, workflow_id, token=None, **params):
        run = self.core.dispatch(token or self.token, "workflow.run",
                                 {"workflow_id": workflow_id, "input": params,
                                  "idempotency_key": "aq-1"})
        # `workflow.run` executes through the shared run harness, so it is a Run.
        # `workflow.get` reads the legacy step-workflow table, not this one.
        for _ in range(200):
            row = self.core.dispatch(token or self.token, "run.get", {"run_id": run["id"]})
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                return row
        raise AssertionError("workflow run never finished")

    def test_city_resolves_and_returns_measurements(self):
        workflow_id = self.register_workflow()
        row = self.run_workflow(workflow_id, city="Chengdu")
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        result = row["result"]
        # The second request carried the coordinates the first one resolved.
        self.assertEqual(len(self.hits), 2)
        self.assertIn("name=Chengdu", self.hits[0])
        self.assertIn("latitude=30.66667", self.hits[1])
        self.assertIn("longitude=104.06667", self.hits[1])
        # The values come back under the names this provider uses, plus its units.
        self.assertEqual(result["pm2_5"], 18.4)
        self.assertEqual(result["european_aqi"], 47)
        self.assertEqual(result["us_aqi"], 63)
        self.assertEqual(result["units"]["pm2_5"], "ug/m3")
        self.assertEqual(result["city"], "Chengdu")

    def test_both_requests_are_metered(self):
        workflow_id = self.register_workflow()
        self.run_workflow(workflow_id, city="Chengdu")
        status = self.core.dispatch(self.token, "network.status", {})
        self.assertEqual(status["used_requests"], 2)
        self.assertGreater(status["used_or_reserved_bytes"], 0)
        self.assertEqual(status["failed_requests"], 0)

    def test_undeclared_service_blocks_the_run(self):
        # air-quality is configured but not declared by the installation.
        m = manifest("com.example.noair")
        m["resources"]["network"] = {"services": ["geocode"], "budget_bytes": 1048576,
                                     "max_response_bytes": 65536}
        grants = sorted(set(m["permissions"]) | {"network.request", "tool.invoke",
                                                 "tool.read", "workflow.execute",
                                                 "workflow.read", "workflow.register"})
        token = self.core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": m, "grants": grants})["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        document = json.loads(WORKFLOW_FILE.read_text(encoding="utf-8"))
        workflow_id = self.core.dispatch(token, "workflow.register", document)["id"]
        row = self.run_workflow(workflow_id, token, city="Chengdu")
        self.assertEqual(row["state"], "failed")
        self.assertIn("PERMISSION_DENIED", row["error"]["message"])

    def test_a_skill_may_no_longer_carry_a_dag(self):
        # The split under test: orchestration moved out of Skill, so the old shape is
        # refused with a message that says where it went.
        document = json.loads(WORKFLOW_FILE.read_text(encoding="utf-8"))
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(self.token, "skill.register", {
                "name": "air.quality", "version": "1.0.0",
                "definition": {"description": document.get("description", "x"),
                               "workflow": document["definition"]}})
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")
        self.assertIn("workflow.register", caught.exception.message)
        self.assertEqual(self.hits, [])

    def test_missing_place_name_fails_the_run_without_calling_out(self):
        workflow_id = self.register_workflow()
        # The DAG's input schema requires `city`; the run fails rather than firing a
        # request with a hole in it.
        row = self.run_workflow(workflow_id)
        self.assertEqual(row["state"], "failed")
        self.assertIn("city", row["error"]["message"])
        self.assertEqual(self.hits, [])


if __name__ == "__main__":
    unittest.main()
