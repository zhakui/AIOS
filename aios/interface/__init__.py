"""Protocol adapters: CLI, HTTP transport and the service facades.

``facades`` holds the high-level SDK-style facades; the remote RPC client lives in
``aios.sdk``. Both are adapters over the platform, not domain code.
"""
from .cli import main, write_secret
from .facades import attach_services

__all__ = ["main", "write_secret", "attach_services"]
