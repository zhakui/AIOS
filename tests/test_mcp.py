import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from tests.test_platform import PlatformCase, ADMIN


class MCPTests(PlatformCase):
    def configure_stdio(self):
        return self.core.dispatch(ADMIN, "admin.mcp.configure", {"server_id": "test", "config": {
            "transport": "stdio", "command": [sys.executable, str(Path(__file__).parent / "fixtures/mcp_server.py")],
            "allowed_installations": [self.installation], "allowed_tools": ["echo"], "read_only_tools": ["echo"],
            "resource_prefixes": ["manual://allowed/"], "allowed_prompts": ["explain"]}})

    def test_stdio_handshake_discovery_import_invoke_and_resource_filtering(self):
        self.configure_stdio()
        discovery = self.success(self.submit("mcp.discover", server_id="test"))
        self.assertEqual([t["name"] for t in discovery["tools"]], ["echo"])
        imported = self.success(self.submit("tool.import_mcp", server_id="test"))["tools"][0]
        result = self.success(self.submit("tool.invoke", tool_id=imported["id"], arguments={"message": "real stdio roundtrip"}))
        self.assertEqual(result["content"][0]["text"], "real stdio roundtrip")
        resources = self.success(self.submit("mcp.request", server_id="test", method="resources/list"))
        self.assertEqual(len(resources["resources"]), 1)
        denied = self.wait(self.submit("mcp.request", server_id="test", method="resources/read", params={"uri": "manual://allowed/../private/secret"}))
        self.assertEqual(denied["error"]["code"], "PERMISSION_DENIED")
        self.call("mcp.close", server_id="test")

    def test_mcp_server_allowlist_is_not_reused_after_uninstall(self):
        self.configure_stdio()
        self.core.dispatch(ADMIN, "admin.apps.uninstall", {"app_id": self.installation})
        self.token, new_installation = self.install("com.example.platform")
        self.assertNotEqual(self.installation, new_installation)
        result = self.call("mcp.servers")
        self.assertEqual(result, [])

    def test_streamable_http_protocol_and_session_headers(self):
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((request, dict(self.headers)))
                if "id" not in request:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if request["method"] == "initialize":
                    result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "http-test", "version": "1"}}
                    body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
                    content_type = "application/json"
                else:
                    result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
                    body = b"event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode() + b"\n\n"
                    content_type = "text/event-stream"
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Mcp-Session-Id", "test-session")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *args):
                pass
        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            self.core.dispatch(ADMIN, "admin.mcp.configure", {"server_id": "http", "config": {"transport": "http", "url": f"http://127.0.0.1:{server.server_port}/mcp", "allowed_installations": [self.installation], "allowed_tools": ["echo"]}})
            result = self.success(self.submit("mcp.discover", server_id="http"))
            self.assertEqual(result["tools"][0]["name"], "echo")
            self.assertEqual([r[0]["method"] for r in requests], ["initialize", "notifications/initialized", "tools/list"])
            headers = {k.lower(): v for k, v in requests[-1][1].items()}
            self.assertEqual(headers["mcp-session-id"], "test-session")
            self.assertEqual(headers["mcp-protocol-version"], "2025-03-26")
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
