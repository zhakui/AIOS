"""Learning service: strategy preferences derived from run outcomes.

Advisory only: it may reorder and annotate what the credential already permits, and it may
never widen authority. It sits at the domain layer because it reads run trajectories -
which is exactly what the cross-domain rule layer must not depend on.
"""
from .learning import Learning

__all__ = ["Learning"]
