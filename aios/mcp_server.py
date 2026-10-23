"""Built-in stdio MCP server: AIOS services exposed to external agent hosts.

The MCP *client* gateway (`services/mcp/gateway.py`) reaches outward - the platform
configures external servers and calls their tools. This module is the reverse direction
(DDS-046): an external agent host (Claude, or any MCP client) launches this process over
stdio and reaches the platform's memory, knowledge, vehicle state and generation through
one credential. The two directions are independent on purpose: tightening one must not
require re-reading the other.

The tool set is fixed at four. Anything admin-shaped stays out: a stdio caller holds one
application credential, and an application credential must never be able to raise its own
grants.
"""
import json
import os
import sys
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError, require

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "aios", "version": "0.4.0"}

# The exposed surface. Fixed: new platform methods do not silently become MCP tools -
# they are added here deliberately, with their own permission story.
TOOLS = {
    "memory_query": {
        "description": "Query the caller's installation-scoped memory.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "method": "memory.query", "params": lambda args: {},
    },
    "knowledge_retrieve": {
        "description": "Retrieve from the caller's knowledge collections (bm25+vector).",
        "inputSchema": {"type": "object",
                        "properties": {"collection_ids": {"type": "array", "items": {"type": "string"}},
                                       "query": {"type": "string"}},
                        "required": ["collection_ids", "query"], "additionalProperties": False},
        "method": "knowledge.retrieve",
        "params": lambda args: {"collection_ids": args.get("collection_ids"),
                                "query": args.get("query"),
                                "idempotency_key": f"mcp-{os.urandom(8).hex()}"},
    },
    "vehicle_read": {
        "description": "Read one vehicle signal (grant vehicle.*.read required).",
        "inputSchema": {"type": "object",
                        "properties": {"signal": {"type": "string", "enum": [
                            "vehicle.state.speed_kph", "vehicle.state.ignition",
                            "vehicle.energy.battery_percent", "vehicle.energy.range_km",
                            "vehicle.location.latitude", "vehicle.location.longitude",
                            "vehicle.climate.target_celsius", "vehicle.thermal.soc_celsius"]}},
                        "required": ["signal"], "additionalProperties": False},
        "method": "vehicle.read",
        "params": lambda args: {"signal": args.get("signal")},
    },
    "ai_generate": {
        "description": "Start a generation task (task_id in the result), or poll one with task_id.",
        "inputSchema": {"type": "object",
                        "properties": {"prompt": {"type": "string"},
                                       "task_id": {"type": "string",
                                                   "description": "poll an existing task instead"}},
                        "additionalProperties": False},
        "method": "ai.generate",
        "params": lambda args: (
            {"task_id": args.get("task_id")} if args.get("task_id") else
            {"prompt": args.get("prompt"), "idempotency_key": f"mcp-{os.urandom(8).hex()}"}),
    },
}


class StdioSession:
    """One JSON-RPC session over stdin/stdout, holding one dispatch credential."""

    def __init__(self, core, token, input=None, output=None):
        self.core = core
        self.token = token
        self.input = input if input is not None else sys.stdin
        self.output = output if output is not None else sys.stdout

    def write(self, payload):
        self.output.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self.output.flush()

    def error(self, request_id, code, message, error_code=None):
        self.write({"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": code, "message": message,
                              "data": {"aios_code": error_code} if error_code else {}}})

    def handle(self, request):
        request_id = request.get("id")
        method = request.get("method")
        try:
            require(isinstance(request_id, (str, int)), "METHOD_NOT_FOUND", "request id required")
            if method == "initialize":
                # No credential, no handshake: a stdio caller that cannot prove who it is
                # never learns what this server is.
                require(isinstance(self.token, str) and self.token,
                        "UNAUTHENTICATED", "credential required")
                self.core.dispatch(self.token, "system.support", {})
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO}})
            elif method == "notifications/initialized":
                pass  # a notification: no id, no response
            elif method == "ping":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {}})
            elif method == "tools/list":
                self.core.dispatch(self.token, "system.support", {})
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {"tools": [
                    {"name": name, "description": spec["description"],
                     "inputSchema": spec["inputSchema"]} for name, spec in TOOLS.items()]}})
            elif method == "tools/call":
                params = request.get("params") or {}
                name = params.get("name")
                spec = TOOLS.get(name) if isinstance(name, str) else None
                require(spec is not None, "METHOD_NOT_FOUND", f"unknown tool: {name}")
                # ai_generate doubles as the task poll: task_id present means task.get,
                # because "start a task" and "read a task" are different platform methods.
                method_name = "task.get" if name == "ai_generate" and (params.get("arguments") or {}).get("task_id") \
                    else spec["method"]
                result = self.core.dispatch(self.token, method_name, spec["params"](params.get("arguments") or {}))
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "isError": False}})
            else:
                raise AiosError("METHOD_NOT_FOUND", f"unknown method: {method}")
        except AiosError as exc:
            # JSON-RPC codes: -32601 method not found, -32602 invalid params,
            # -32001 permission (implementation range). The platform code rides in data.
            rpc = {"METHOD_NOT_FOUND": -32601, "INVALID_ARGUMENT": -32602,
                   "UNAUTHENTICATED": -32001, "PERMISSION_DENIED": -32001}.get(exc.code, -32000)
            self.error(request_id, rpc, exc.message, exc.code)

    def run(self):
        for line in self.input:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except ValueError:
                self.error(None, -32700, "parse error")
                continue
            if isinstance(request, list):
                for item in request:
                    self.handle(item)
            else:
                self.handle(request)


def main(core=None, token=None, input=None, output=None):
    """Serve one stdio session. `core`/`token` are injectable for tests."""
    if token is None:
        path = os.environ.get("AIOS_TOKEN_FILE")
        if not path and os.environ.get("CREDENTIALS_DIRECTORY"):
            path = str(Path(os.environ["CREDENTIALS_DIRECTORY"]) / "app.token")
        if not path:
            print("AIOS_TOKEN_FILE (or CREDENTIALS_DIRECTORY/app.token) required", file=sys.stderr)
            return 2
        token = Path(path).read_text(encoding="utf-8").strip()
    if core is None:
        endpoint = os.environ.get("AIOS_ENDPOINT")
        if endpoint:
            # Same SDK path as any external caller: HTTP, one credential.
            from aios.sdk.client import Client
            client = Client(endpoint, token)
            core = _RemoteCore(client)
        else:
            core = Core("aios-mcp.db", token)
    StdioSession(core, token, input=input, output=output).run()
    return 0


class _RemoteCore:
    """Dispatch-shaped adapter over the HTTP SDK, so main() needs one code path."""

    def __init__(self, client):
        self.client = client
        self.closing = False
        self.store = _NullStore()

    def dispatch(self, token, method, params):
        return self.client.call(method, params)


class _NullStore:
    """The stream/session code paths touch `core.store.lock`; a remote core needs a no-op."""

    class _Lock:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    lock = _Lock()


if __name__ == "__main__":
    raise SystemExit(main())
