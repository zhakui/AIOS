"""Model naming rules: what a category and a profile name may look like.

A leaf module on purpose. These three names used to live in `profiles.py`, which is
why `models.py` and `profiles.py` had to import each other; config.py and profiles.py
both import from here and the cycle is gone.
"""
import re

from ..infra.errors import require, text

CATEGORY = re.compile(r"[a-z][a-z0-9_]{0,31}")
PROFILE = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,127}")
DEFAULT_CATEGORY = "generation"

# Assets written against the old flat naming pass a category name where a profile is
# expected; these are the three that have always been accepted.
CATEGORY_ALIASES = {"default": DEFAULT_CATEGORY, "generation": "generation", "embedding": "embedding"}


def category_of(value, fallback=DEFAULT_CATEGORY):
    """Normalise and validate a model category name."""
    name = text(value or fallback, "category", 32)
    require(CATEGORY.match(name), "INVALID_ARGUMENT", "invalid model category")
    return name
