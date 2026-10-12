"""MCP server calls: revision pinning, allowlist and error mapping."""
import re
import time
from ...agent.runs.engine import WAIT
from ...policy import digest
from ...infra.errors import require, text


def step_mcp(platform, app, row, request, checkpoint):
    config = platform.mcp.config(app, request.get("server_id"))
    revision = checkpoint.setdefault("server_revision", config["revision"])
    require(revision == config["revision"], "REVOKED", "MCP server configuration changed")
    method, params = request.get("method", "tools/list"), request.get("params", {})
    require(method in ("tools/list", "resources/list", "resources/read", "prompts/list", "prompts/get", "ping"), "PERMISSION_DENIED", "invoke MCP tools through Tool Registry")
    if method == "resources/read":
        require(platform.mcp.uri_allowed(text(params.get("uri"), "uri", 2048), config), "PERMISSION_DENIED", "MCP resource URI not allowed")
    if method == "prompts/get":
        require(params.get("name") in config.get("allowed_prompts", []), "PERMISSION_DENIED", "MCP prompt not allowed")
    if not checkpoint.get("pending"):
        timeout = min(30, max(0.1, row["deadline"] - time.time()))
        platform.runs.start_external(row, checkpoint, lambda: platform.mcp.call(app, config, method, params, timeout, lambda: platform.runs.cancelled(row["id"])))
        return WAIT
    result = platform.runs.external_result(row)
    if result is WAIT:
        return WAIT
    if request.get("import_tools"):
        imported = []
        for tool in result.get("tools", []):
            definition = {"description": tool.get("description", tool["name"]), "input_schema": tool.get("inputSchema", {"type": "object"}), "output_schema": {},
                "permissions": ["mcp.call"], "binding": {"type": "mcp", "server_id": config["id"], "tool_name": tool["name"], "server_revision": revision}}
            name = "mcp." + re.sub(r"[^a-zA-Z0-9_.-]", "_", config["id"] + "." + tool["name"])[:90]
            version = f"{revision}.0.{int(digest(definition)[:10], 16)}"
            imported.append(platform.assets.put(app, "tool", {"name": name, "version": version, "definition": definition}, platform.tools.validate))
        return {"tools": imported, "protocol_version": "negotiated", "server_revision": revision}
    return result
