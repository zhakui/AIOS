"""Evaluation results, trend and baseline comparison."""
from .evaluation import Evaluations

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "api"

__all__ = ["Evaluations", "EXPOSURE"]
