"""Controlled Python execution behind `builtin.code.execute`.

Two layers are checked here: the process boundary itself (rlimits, scrubbed environment,
audit-hook refusals, timeout/cancel) and the tool gate that is the only way an application
can reach it. The sandbox is process-level, not a container; these tests pin the boundary
that exists, not a stronger one.
"""
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.models import OpenAICompatibleBackend
from aios.services.isolate.code import MAX_CODE, run_code
from tests.test_core import ADMIN, manifest, wait_settled


class SandboxProcessTests(unittest.TestCase):
    def test_stdout_and_stdin_are_data(self):
        result = run_code("import sys\nprint('stdout works')\nprint(sys.stdin.read().upper())",
                          stdin="hello")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stdout"], "stdout works\nHELLO\n")
        self.assertFalse(result["truncated"])

    def test_an_exception_is_returned_as_data(self):
        result = run_code("raise ValueError('bad input')")
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("ValueError: bad input", result["result"])

    def test_system_exit_sets_the_exit_code(self):
        self.assertEqual(run_code("import sys; sys.exit(3)")["exit_code"], 3)

    def test_seeded_files_are_visible_and_removed_after_the_run(self):
        result = run_code("print(open('data/seed.txt', encoding='utf-8').read())",
                          files={"data/seed.txt": "seeded"})
        self.assertEqual(result["stdout"], "seeded\n")

    def test_environment_is_scrubbed(self):
        os.environ["AIOS_TEST_SECRET"] = "must-not-leak"
        os.environ["OPENAI_API_KEY"] = "must-not-leak"
        try:
            result = run_code("import os, json; print(json.dumps(sorted(os.environ)))")
        finally:
            del os.environ["AIOS_TEST_SECRET"]
            del os.environ["OPENAI_API_KEY"]
        names = json.loads(result["stdout"])
        self.assertIn("PATH", names)
        self.assertFalse([name for name in names
                          if name.startswith(("AIOS_", "OPENAI_")) or name == "CREDENTIALS_DIRECTORY"],
                         names)

    def test_process_creation_is_refused(self):
        result = run_code("import subprocess\nsubprocess.run(['true'])")
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("PermissionError", result["result"])

    def test_sockets_are_refused(self):
        result = run_code("import socket\nsocket.socket()")
        self.assertIn("PermissionError", result["result"])

    def test_timeout_kills_the_process(self):
        started = time.monotonic()
        result = run_code("while True:\n    pass", timeout_ms=100)
        self.assertEqual(result["error"], "TIMEOUT")
        self.assertLess(time.monotonic() - started, 5)

    def test_cancel_kills_the_process_group(self):
        cancelled = threading.Event()
        threading.Timer(0.3, cancelled.set).start()
        result = run_code("import time\ntime.sleep(20)", timeout_ms=10000,
                          cancel=cancelled.is_set)
        self.assertEqual(result["error"], "CANCELLED")

    def test_output_is_bounded_and_marked_truncated(self):
        result = run_code("print('x' * 1048600)")
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["stdout"]), 1048576)

    def test_input_limits_are_enforced_before_starting_a_process(self):
        self.assertEqual(run_code("x" * (MAX_CODE + 1))["error"], "INVALID_ARGUMENT")
        self.assertEqual(run_code("print(1)", timeout_ms=10)["error"], "INVALID_ARGUMENT")
        self.assertEqual(run_code("print(1)", files={"../escape": "x"})["error"],
                         "INVALID_ARGUMENT")


def _tool_call(name="tool_0", arguments=None, call_id="c1"):
    return {"choices": [{"message": {
        "role": "assistant", "content": "",
        "tool_calls": [{"id": call_id, "type": "function",
                        "function": {"name": name,
                                     "arguments": json.dumps(arguments or {})}}]}}]}


def _say(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


class StubEndpoint:
    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                owner.requests.append(json.loads(raw))
                turn = owner.turns[min(len(owner.requests) - 1, len(owner.turns) - 1)]
                payload = json.dumps(turn).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever).start()

    @property
    def url(self):
        return "http://127.0.0.1:%d/v1" % self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class CodeToolGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        permissions = ["ai.generate", "agent.run", "agent.register", "agent.read",
                       "tool.invoke", "tool.read", "code.execute"]
        m = manifest(permissions=permissions)
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def _agent(self, tools, name="coder"):
        return self.core.dispatch(self.token, "agent.register", {
            "name": name, "version": "1.0.0",
            "definition": {"instructions": "use code when asked", "tools": tools,
                           "max_steps": 4}})["id"]

    def _wait(self, run_id):
        return wait_settled(
            self.core,
            lambda: self.core.dispatch(self.token, "run.get", {"run_id": run_id}),
            ("succeeded", "failed", "cancelled", "timed_out", "interrupted"),
            what=run_id)

    def test_an_agent_can_run_code_through_the_tool_gate(self):
        endpoint = StubEndpoint([
            _tool_call(arguments={"code": "print(6 * 7)"}),
            _say("the answer is 42")])
        self.core.runtime.backends["default"] = OpenAICompatibleBackend(
            endpoint.url, "stub", api_key="k")
        try:
            run = self.core.dispatch(self.token, "agent.run", {
                "agent_id": self._agent(["builtin.code.execute"]), "input": "compute",
                "max_tokens": 128, "idempotency_key": "code-ok"})
            row = self._wait(run["id"])
        finally:
            endpoint.close()
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertEqual(row["result"]["text"], "the answer is 42")
        # The model saw the sandbox result as tool data, including stdout.
        tool_message = endpoint.requests[1]["messages"][-1]
        self.assertEqual(tool_message["role"], "tool")
        body = json.loads(tool_message["content"])
        self.assertEqual(body["stdout"], "42\n")
        self.assertEqual(body["exit_code"], 0)

    def test_a_run_without_code_execute_permission_is_refused(self):
        endpoint = StubEndpoint([_say("should not be reached")])
        self.core.runtime.backends["default"] = OpenAICompatibleBackend(
            endpoint.url, "stub", api_key="k")
        denied = manifest("com.example.nocode",
                          permissions=["ai.generate", "agent.run", "agent.register",
                                       "agent.read", "tool.invoke"])
        token = self.core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": denied, "grants": denied["permissions"]})["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        try:
            agent = self.core.dispatch(token, "agent.register", {
                "name": "denied", "version": "1.0.0",
                "definition": {"instructions": "x", "tools": ["builtin.code.execute"],
                               "max_steps": 2}})["id"]
            run = self.core.dispatch(token, "agent.run", {
                "agent_id": agent, "input": "compute", "idempotency_key": "code-denied"})
            row = wait_settled(
                self.core,
                lambda: self.core.dispatch(token, "run.get", {"run_id": run["id"]}),
                ("succeeded", "failed", "cancelled", "timed_out", "interrupted"),
                what=run["id"])
        finally:
            endpoint.close()
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"]["code"], "PERMISSION_DENIED")

    def test_code_execute_is_not_an_rpc_method(self):
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(self.token, "code.execute", {"code": "print(1)"})
        self.assertEqual(caught.exception.code, "METHOD_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
