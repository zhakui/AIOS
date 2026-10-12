"""Protocol adapters: CLI and HTTP transport.

The high-level service facades and the RPC client live in `aios.sdk` - they are
client-side, not adaptation. What is left here is only what adaptation means: turning a
request into a Core call, and a Core result into a response.
"""
from .cli import main, write_secret

__all__ = ["main", "write_secret"]
