"""Advisory strategy preferences derived from finished run trajectories.

An application may read its own preferences, ask for a hint and forget them - those three
are the catalogued `learning.*` namespace - but nothing here lets it write a signal. A
signal comes from how a run turned out, never from the application asking for one, so the
exposure is `api` and the write side stays internal to the run harness.

It was declared `internal` while owning a catalogued namespace, which is exactly the
deception the exposure audit exists to catch; the audit had a hole that let it through, so
the hole is closed too.
"""
from .learning import Learning

# internal - only the platform reaches it; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "api"

__all__ = ["Learning", "EXPOSURE"]