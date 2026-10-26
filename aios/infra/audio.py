"""The audio-device protocol, re-exported from the perception seam.

The definition moved to `perception.py` so audio, vision and the fallback device share
one registry. The import path stays here because integrations and tests already name it.
"""
from .perception import AudioAdapter

__all__ = ["AudioAdapter"]
