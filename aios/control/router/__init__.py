"""Control-plane routers: one module per concern Core used to inline.

Core composes, authenticates and dispatches. Each router below owns a concern
that is not one of those three, and is constructed with Core so it can delegate
back for identity or for a subsystem it does not own.
"""
from .objects import ObjectsRouter
from .vehicle import VehicleRouter

__all__ = ["ObjectsRouter", "VehicleRouter"]
