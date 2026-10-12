"""Bounded still-image blobs with lease-generation staleness detection."""
from .media import Media

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "api"

__all__ = ["Media", "EXPOSURE"]
