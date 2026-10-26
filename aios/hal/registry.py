"""Which provider answers a component on this platform.

Registration is explicit and selection is deterministic. Two rules matter more than the
ordering:

* a simulated provider is never chosen unless the caller allowed simulation, so a missing
  real provider degrades to `unavailable` instead of to plausible fake data;
* an exact OS/architecture match wins over a generic one, so a profile can ship both a
  board-specific provider and a portable development fallback without editing the config.

Selection returns a registration; it does not open anything. Opening, deadlines and
health belong to the manager.
"""
from dataclasses import dataclass

from ..infra.errors import require, text
from ..infra.hardware import COMPONENTS
from .config import ARCHES, OSES


@dataclass(frozen=True)
class ProviderRegistration:
    component: str
    provider: object
    name: str
    os: str = None
    arch: str = None
    simulated: bool = False
    priority: int = 0


class ProviderRegistry:
    def __init__(self):
        self._entries = {component: [] for component in COMPONENTS}

    def register(self, component, provider, name=None, os=None, arch=None,
                 simulated=None, priority=0):
        require(component in COMPONENTS, "INVALID_ARGUMENT",
                "unknown hardware component: " + str(component))
        require(provider is not None, "INVALID_ARGUMENT", "provider is required")
        provider_name = text(name if name is not None else getattr(provider, "name", None),
                             "provider name", 128)
        require(os is None or os in OSES, "INVALID_ARGUMENT", "unknown provider os")
        require(arch is None or arch in ARCHES, "INVALID_ARGUMENT", "unknown provider arch")
        if simulated is None:
            simulated = bool(getattr(provider, "simulated", False)) or \
                provider_name == "simulator"
        require(type(simulated) is bool, "INVALID_ARGUMENT",
                "provider simulated must be boolean")
        require(type(priority) is int and 0 <= priority <= 100, "INVALID_ARGUMENT",
                "provider priority must be 0..100")
        for entry in self._entries[component]:
            if (entry.name, entry.os, entry.arch) == (provider_name, os, arch):
                require(False, "INVALID_ARGUMENT",
                        "duplicate provider registration: %s/%s" % (component, provider_name))
        entry = ProviderRegistration(component=component, provider=provider,
                                     name=provider_name, os=os, arch=arch,
                                     simulated=simulated, priority=priority)
        self._entries[component].append(entry)
        return entry

    def providers(self, component):
        require(component in COMPONENTS, "INVALID_ARGUMENT",
                "unknown hardware component: " + str(component))
        return tuple(self._entries[component])

    def select(self, component, name=None, os=None, arch=None, allow_simulator=False):
        """The best matching registration, or None when nothing may answer."""
        candidates = [entry for entry in self.providers(component)
                      if (name is None or entry.name == name)
                      and (os is None or entry.os is None or entry.os == os)
                      and (arch is None or entry.arch is None or entry.arch == arch)]
        if not allow_simulator:
            candidates = [entry for entry in candidates if not entry.simulated]
        if not candidates:
            return None
        # Real beats simulated; an exact platform match beats a portable one; operator
        # priority breaks the remaining ties before the name makes it stable.
        return max(candidates, key=lambda entry: (
            not entry.simulated,
            os is not None and entry.os == os,
            arch is not None and entry.arch == arch,
            entry.priority,
            entry.name,
        ))


__all__ = ["ProviderRegistration", "ProviderRegistry"]
