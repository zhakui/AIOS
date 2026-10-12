"""MCP protocol gateway: stdio and streamable HTTP, isolated per installation."""
from .gateway import MCP

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "external"

__all__ = ["MCP", "EXPOSURE"]
