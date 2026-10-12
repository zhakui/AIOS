"""Isolated child-process execution.

One module hosts a process, the other parses a document inside one. Both exist so that
platform code which cannot be trusted with the process still cannot reach it: a
subprocess with rlimits, reaped when its parent goes away.
"""
from .parser_worker import parse_pdf_isolated
from .process_host import main

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "external"

__all__ = ["parse_pdf_isolated", "main", "EXPOSURE"]