"""Tools package: the permission-gated Callable contracts.

The registry in `registry.py` holds *Callables* - contract + implementation reference,
not the implementation itself. See contracts/00-glossary.md.
"""
from .registry import (KIND_OF_METHOD, PLATFORM_SERVICE_METHODS, PLATFORM_TOOLS, Tools)

__all__ = ["Tools", "PLATFORM_TOOLS", "PLATFORM_SERVICE_METHODS", "KIND_OF_METHOD"]
