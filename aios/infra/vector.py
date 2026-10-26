"""Bounded vector validation and cosine similarity.

Both the knowledge store and the private object index need the same three decisions:
what counts as a usable vector, whether two vectors are comparable, and how to score
them. They used to spell those decisions out separately, which is how one path ended up
checking dimension and norm while the other only checked norm. This module is the single
answer; callers keep their own scoring and ranking.
"""
import math

from .errors import require
from .schema import finite_number

MAX_DIMENSIONS = 4096


def validate(vector, field="vector", minimum=1, maximum=MAX_DIMENSIONS):
    """Refuse a vector no scorer can compare.

    `minimum=0` is for callers where an empty vector is the documented "no query vector"
    case rather than malformed input.
    """
    require(isinstance(vector, list) and minimum <= len(vector) <= maximum
            and all(finite_number(value) for value in vector),
            "INVALID_ARGUMENT", "invalid " + field)
    return vector


def norm(vector):
    """The Euclidean norm, or None when it is negative, infinite, or not a number."""
    value = math.hypot(*vector)
    return value if math.isfinite(value) else None


def cosine(left, right):
    """Cosine similarity, or None when the vectors cannot be compared.

    None covers every reason comparison is meaningless: different dimensions, a zero
    vector, or a non-finite component. Returning 0.0 for those would make "not a match"
    indistinguishable from "not computable".
    """
    if len(left) != len(right):
        return None
    left_norm, right_norm = norm(left), norm(right)
    if not left_norm or not right_norm:
        return None
    return sum((a / left_norm) * (b / right_norm)
               for a, b in zip(left, right))


__all__ = ["MAX_DIMENSIONS", "cosine", "norm", "validate"]
