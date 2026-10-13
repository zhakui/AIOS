"""Simulated hardware: what a platform pretends to be when nothing is attached.

This is a boundary adapter package, not a service. Nothing in here is an RPC namespace and
nothing in here is a domain: a simulator answers questions about the world so development
and evaluation can run without a car, and every answer it gives says which adapter produced
it. `vehicle.py` holds the vehicle adapter; `media.py` holds the camera and microphone
samples.

The default for every adapter here is the one that refuses. A platform that boots with a
simulator attached is indistinguishable at runtime from one with real hardware, so
simulation is always something you ask for.
"""

from .media import SimulatedMedia

__all__ = ["SimulatedMedia"]