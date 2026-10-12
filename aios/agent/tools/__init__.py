"""Callables: the registry and the rules for resolving a contract's implementation.

`registry.py` is the Callable catalogue; `implementation.py` is the pure function that says
which implementation a declaration reaches, which both the platform and the SDK need.
"""
from .implementation import implementation_of
from .registry import Tools

__all__ = ["implementation_of", "Tools"]
