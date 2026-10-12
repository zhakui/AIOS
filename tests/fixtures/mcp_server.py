"""Actual stdio JSON-RPC test server, launched as a child process by MCP tests."""
import json
import sys


for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}, "resources": {}, "prompts": {}}, "serverInfo": {"name": "test", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "echo", "description": "Echo a message", "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"], "additionalProperties": False}},
                            {"name": "forbidden", "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": request["params"]["arguments"]["message"]}], "isError": False}
    elif method == "resources/list":
        result = {"resources": [{"uri": "manual://allowed/page", "name": "page"}, {"uri": "manual://private/secret", "name": "secret"}]}
    elif method == "resources/read":
        result = {"contents": [{"uri": request["params"]["uri"], "text": "manual data"}]}
    elif method == "prompts/list":
        result = {"prompts": [{"name": "explain"}, {"name": "private"}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
