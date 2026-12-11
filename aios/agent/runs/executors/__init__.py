"""Run executors: one focused module per step kind.

The run router decides which kind a run is and hands it to one of these; each function
takes the platform explicitly (``platform.runs``, ``platform.tools``, ...) and returns
either a final result or ``WAIT`` to be resumed on the next scheduler tick.

This lives under ``agent/runs`` rather than under ``services`` because an executor is
part of executing a run, not a service an application may call: none of these names is an
RPC namespace, and putting them next to the services suggested they were.
"""
from .agent import step_agent
from .evaluation import step_evaluation
from .index import step_index, step_rag
from .mcp import step_mcp
from .orchestrator import step_orchestrator
from .team import step_team
from .tool import step_tool
from .workflow import step_workflow

__all__ = ["step_agent", "step_evaluation", "step_index", "step_rag", "step_mcp",
           "step_orchestrator", "step_team", "step_tool", "step_workflow"]
