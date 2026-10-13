"""Control plane: Core orchestration, the resource broker, releases, and hardware boundaries.

Nothing here is an RPC namespace of its own. A method reaches this layer through the
dispatch tables `Core` builds in `control/router/`, and each of those routers belongs to
the resource or protocol it guards rather than to the kernel.

The vehicle *adapters* are not here either, and neither is the signal vocabulary they
implement: those are `simulator/vehicle.py` and `infra/vehicle.py` respectively. Keeping
the table out of this package is what stops the control plane and the simulator importing
each other - the control plane constructs the default adapter, while the adapter has to
know which signals exist, so whichever side owned the table, the other would reach back
for it.
"""
from .android_host import AndroidHost
from .broker import ResourceBroker
from .core import Core
from .lifecycle import Lifecycle
from .releases import Releases
from .supervisor import Supervisor

__all__ = ["Core", "Lifecycle", "ResourceBroker", "Supervisor", "Releases", "AndroidHost"]