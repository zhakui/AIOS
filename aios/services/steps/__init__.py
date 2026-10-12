"""Run executors: one focused module per step kind.

``Platform.step`` routes a run to one of these; each function takes the platform
explicitly (``platform.runs``, ``platform.tools``, ...) and returns either a final
result or ``WAIT`` to be resumed on the next scheduler tick.
"""
from .agent import step_agent
from .evaluation import step_evaluation
from .index import step_index, step_rag
from .mcp import step_mcp
from .team import step_team
from .tool import step_tool
from .workflow import step_workflow

__all__ = ["step_agent", "step_evaluation", "step_index", "step_rag", "step_mcp",
           "step_team", "step_tool", "step_workflow"]
