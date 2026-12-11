"""Built-in stdio MCP server (DDS-046): four tools, one credential, no admin surface.

The server is the inward direction of the MCP boundary: an external agent host gets
memory/knowledge/vehicle/generation through a single dispatch credential. What is checked:
handshake needs a credential; the tool set is exactly four; a credential without the
underlying grant is refused; unknown tools are METHOD_NOT_FOUND; and admin methods are
not reachable as tools.
"""
import io
import json
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.mcp_server import TOOLS, StdioSession
from tests.test_core import ADMIN, manifest


class McpServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": manifest(), "grants": manifest()["permissions"]})
        self.token = installed["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def session(self, token=True):
        """A session over in-memory pipes; `out` keeps every response frame.

        `token=True` (the default) means the installed app's credential; `token=None`
        is passed through untouched - "unset" is a different caller than "the default
        token", which the handshake test relies on.
        """
        return StdioSession(self.core, self.token if token is True else token,
                            input=io.StringIO(""), output=io.StringIO())

    def rpc(self, session, request):
        # Only the frames this request produced: the output stream is shared across
        # calls, so reading from position 0 would return every earlier response too.
        before = len(session.output.getvalue().splitlines())
        session.handle(request)
        lines = session.output.getvalue().splitlines()[before:]
        return [json.loads(line) for line in lines if line]

    def test_handshake_requires_a_credential(self):
        session = self.session(None)
        responses = self.rpc(session, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        # No credential: the handshake fails, and the only thing the caller learns is
        # the failure itself - the error frame carries no server info.
        self.assertEqual(responses[0]["error"]["data"]["aios_code"], "UNAUTHENTICATED")
        self.assertNotIn("result", responses[0])

    def test_initialize_tools_list_and_call(self):
        session = self.session()
        responses = self.rpc(session, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-06-18")
        responses = self.rpc(session, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [tool["name"] for tool in responses[0]["result"]["tools"]]
        self.assertEqual(sorted(names), sorted(TOOLS))
        responses = self.rpc(session, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                       "params": {"name": "vehicle_read",
                                                  "arguments": {"signal": "vehicle.state.speed_kph"}}})
        content = json.loads(responses[0]["result"]["content"][0]["text"])
        self.assertEqual(content["value"], 0.0)
        responses = self.rpc(session, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                       "params": {"name": "ai_generate",
                                                  "arguments": {"messages": [
                                                      {"role": "user", "content": "hello"}]}}})
        content = json.loads(responses[0]["result"]["content"][0]["text"])
        self.assertEqual(content["object"], "chat.completion")
        self.assertTrue(content["choices"][0]["message"]["content"])
        self.assertTrue(content["aios_task_id"])

    def test_credential_without_grant_is_refused(self):
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": manifest("com.example.limited", ["vehicle.energy.read"]),
                                        "grants": ["vehicle.energy.read"]})
        self.core.dispatch(installed["token"], "app.transition", {"state": "foreground"})
        session = self.session(installed["token"])
        responses = self.rpc(session, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                       "params": {"name": "ai_generate", "arguments": {
                                           "messages": [{"role": "user", "content": "hi"}]}}})
        error = responses[0]["error"]
        self.assertEqual(error["data"]["aios_code"], "PERMISSION_DENIED")

    def test_unknown_tool_is_method_not_found(self):
        session = self.session()
        responses = self.rpc(session, {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                                       "params": {"name": "admin.apps.list", "arguments": {}}})
        self.assertEqual(responses[0]["error"]["code"], -32601)
        self.assertEqual(responses[0]["error"]["data"]["aios_code"], "METHOD_NOT_FOUND")

    def test_no_admin_method_is_reachable_as_a_tool(self):
        for name in TOOLS:
            self.assertNotIn("admin.", TOOLS[name]["method"])
        # Direct dispatch through the session's credential also refuses admin.
        session = self.session()
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(self.token, "admin.apps.list", {})
        self.assertEqual(caught.exception.code, "PERMISSION_DENIED")


if __name__ == "__main__":
    unittest.main()
