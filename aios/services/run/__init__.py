"""The run.* namespace: submit, observe and control a durable run."""
from .run import Run

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "api"

__all__ = ["Run", "EXPOSURE"]
