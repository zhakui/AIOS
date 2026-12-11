"""Control-plane routers: one module per concern Core used to inline.

Core composes, authenticates and dispatches. Each router below owns a concern that is not
one of those three, and is constructed with Core so it can delegate back for identity or
for a subsystem it does not own.

A router forwards attribute lookup to Core rather than copying it, so a body that says
`self.sessions` or `self.broker` reads exactly as it did when it sat on Core.
"""
from .ai import AIRouter, Deferred
from .artifacts import ArtifactsRouter
from .capabilities import CapabilitiesRouter
from .events import EventsRouter
from .hardware import HardwareRouter
from .network import NetworkRouter
from .objects import ObjectsRouter
from .resource import ResourceRouter
from .sensing import SensingRouter
from .session import SessionRouter
from .vehicle import VehicleRouter

__all__ = ["AIRouter", "Deferred", "ArtifactsRouter", "CapabilitiesRouter", "EventsRouter",
           "HardwareRouter", "NetworkRouter", "ObjectsRouter", "ResourceRouter",
           "SensingRouter", "SessionRouter", "VehicleRouter"]