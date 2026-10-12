"""Vector index over an installation's own private objects."""
from .index import VectorIndex

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "api"

__all__ = ["VectorIndex", "EXPOSURE"]
