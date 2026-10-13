"""Control plane: Core orchestration, the resource broker, releases, and hardware boundaries.

Nothing here is an RPC namespace of its own. A method reaches this layer through the
dispatch tables `Core` builds in `control/router/`, and each of those routers belongs to
the resource or protocol it guards rather than to the kernel.

The vehicle *adapters* are not here either. What stays is the contract - which signals
exist and which grant each one needs - in `adapters.py`; the adapters themselves are in
`simulator/vehicle.py`.
"""
from .adapters import SIGNAL_PERMISSIONS, VehicleAdapter
from .android_host import AndroidHost
from .broker import ResourceBroker
from .core import Core
from .lifecycle import Lifecycle
from .releases import Releases
from .supervisor import Supervisor

__all__ = ["Core", "Lifecycle", "ResourceBroker", "Supervisor", "Releases", "AndroidHost",
           "SIGNAL_PERMISSIONS", "VehicleAdapter"]