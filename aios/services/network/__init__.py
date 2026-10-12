"""Managed HTTP proxy: allowlisted services, path confinement, byte and request quotas."""
from .network import Network

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "external"

__all__ = ["Network", "EXPOSURE"]
