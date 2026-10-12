"""Run execution: the mandatory loop, the durable scheduler, asset validators, legacy steps.

The scheduler serves *every* run kind (model, tool, rag, index, ingest, mcp, memory,
skill, agent, workflow, team, evaluation), not just agents; the executors that give those
runs their behaviour live in ``aios.services.steps``.

``loop`` is the mandatory execution loop (contracts/08-execution-loop.md): executors call
into it rather than implementing their own iteration discipline.
"""
from .loop import (EVENTS, STALL_LIMIT, StallDetector, event, guard,
                    progress_token, record_progress, terminate)
from .runs import TERMINAL, WAIT, Runs

__all__ = ["loop", "runs", "Runs", "WAIT", "TERMINAL", "EVENTS",
           "StallDetector", "STALL_LIMIT", "event", "guard", "progress_token",
           "record_progress", "terminate"]
