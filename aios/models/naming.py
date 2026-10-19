"""Model naming rules: what a category and a profile name may look like.

A leaf module on purpose. These three names used to live in `profiles.py`, which is
why `models.py` and `profiles.py` had to import each other; config.py and profiles.py
both import from here and the cycle is gone.

`DEFAULT_MAX_TOKENS` lives here for the same reason: three call sites in three modules
must agree on one number, and a leaf is the only place all of them can import from.
"""
import re

from ..infra.errors import require, text

CATEGORY = re.compile(r"[a-z][a-z0-9_]{0,31}")
PROFILE = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,127}")
DEFAULT_CATEGORY = "generation"

# The output ceiling for a profile that declares none. Kept in one definition because three
# call sites in three modules must agree on it: the run layer's range check, the submit
# path's own check, and the profile view.
#
# 131072 (128K) rather than the old 4096: the platform-wide guess refused a request a
# reasoning model is built to answer, and it was enforced ahead of any profile's own
# declaration - so the feature worked only for profiles with no reason to have one. A
# ceiling is a *permission*, not a default; nothing is sent at 128K unless it is asked for.
DEFAULT_MAX_TOKENS = 131072

# Assets written against the old flat naming pass a category name where a profile is
# expected; these are the three that have always been accepted.
CATEGORY_ALIASES = {"default": DEFAULT_CATEGORY, "generation": "generation", "embedding": "embedding"}


def category_of(value, fallback=DEFAULT_CATEGORY):
    """Normalise and validate a model category name."""
    name = text(value or fallback, "category", 32)
    require(CATEGORY.match(name), "INVALID_ARGUMENT", "invalid model category")
    return name
