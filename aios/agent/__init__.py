"""The agent domain: assets, prompts, runs, workflow, skills, tools, sessions.

Everything that decides what an agent is and how it runs lives here. The domain used to be
scattered across seven top-level packages with no package of their own, which was the
single largest readability cost in the tree: to follow one agent you read `assets/`,
`skills/`, `tools/`, `workflows/`, `runs/`, `services/session/` and `prompt/documents.py`.

    definitions   validators for every registrable asset kind
    prompts       the system.md / workflow.md authoring format
    runs          the run engine, loop and executors
    workflow      the DAG expression language and the external document root
    skills        the skill catalogue and its Markdown compiler
    tools         the Callable registry and implementation resolution
    sessions      conversation state
"""
from .definitions import agent, dag, dataset, orchestrator, team
from .prompts import PromptDocuments
from .runs import Runs, TERMINAL
from .runs.loop import event, guard, record_progress, terminate
from .skills import Skills
from .tools import Tools
from .workflow import WorkflowRoot, resolve

__all__ = ["agent", "dag", "dataset", "orchestrator", "team", "PromptDocuments", "Runs", "TERMINAL",
           "event", "guard", "record_progress", "terminate", "Skills", "Tools",
           "WorkflowRoot", "resolve"]
