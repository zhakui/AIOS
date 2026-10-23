"""The vehicle signal vocabulary, and what an adapter must be able to do.

This is the contract half of the hardware boundary and it belongs here, below both sides.
`control/` reads it to decide whether a caller may read a signal, and `simulator/`
implements it; if the table lived in either of those, the two would import each other,
because the control plane has to construct the default adapter while the adapter has to know
which signals exist. Keeping it down here means both sides point the same way.

It is a table and a protocol - no behaviour, no state - which is the same kind of thing as
`states.py` next to it.
"""
from typing import Protocol

# Which grant each readable signal requires. A real adapter reports the same set: an
# operator grants a permission domain, not individual signals.
SIGNAL_PERMISSIONS = {
    "vehicle.state.speed_kph": "vehicle.state.read",
    "vehicle.state.ignition": "vehicle.state.read",
    "vehicle.energy.battery_percent": "vehicle.energy.read",
    "vehicle.energy.range_km": "vehicle.energy.read",
    "vehicle.location.latitude": "vehicle.location.read",
    "vehicle.location.longitude": "vehicle.location.read",
    "vehicle.climate.target_celsius": "vehicle.climate.read",
    # Thermal admission gate input (DDS-049). The SoC junction temperature is what
    # "too hot to start more inference safely" is measured with; admitting on it keeps
    # the gate on the same grant ("vehicle.state.read") as every other policy read.
    "vehicle.thermal.soc_celsius": "vehicle.state.read",
}

__all__ = ["SIGNAL_PERMISSIONS", "VehicleAdapter"]


class VehicleAdapter(Protocol):
    """What the control plane requires of anything it will read vehicle state from.

    `confirm` is here because a commanded change is only real once the vehicle has reported
    it back; a simulator that never confirms would leave every climate command pending.
    """
    name: str
    SIGNAL_PERMISSIONS: dict

    def read(self, signal: str): ...
    def submit_climate(self, temperature: float): ...
    def command(self, command_id: str): ...
    def confirm(self, command_id: str, success: bool): ...