"""The hardware boundary: the signals a platform speaks and the grant each one needs.

This is the contract half of the boundary and nothing else. Which signals exist, which
permission reading one requires, and what an adapter must be able to do are all fixed by
the platform and are read by the vehicle router, so they live here rather than beside any
one implementation.

The adapters themselves are not here. `simulator/vehicle.py` has the one that invents
readings and the one that refuses; a real adapter speaks the same `VehicleAdapter`
protocol from whatever process the vehicle bus lives in.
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
}

__all__ = ["SIGNAL_PERMISSIONS", "VehicleAdapter"]


class VehicleAdapter(Protocol):
    name: str
    SIGNAL_PERMISSIONS: dict

    def read(self, signal: str): ...
    def submit_climate(self, temperature: float): ...
    def command(self, command_id: str): ...
    def confirm(self, command_id: str, success: bool): ...