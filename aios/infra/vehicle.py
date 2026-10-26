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

# Platform signal -> COVESA VSS (Vehicle Signal Specification) semantics (DDS-051).
#
# The mapping is the OEM integration contract from contracts/04: an adapter vendor reads
# this table to wire their bus to the platform's vocabulary, and an application that needs
# to speak VSS to a downstream service asks `vehicle.vss_map` instead of hardcoding one.
# unit/min/max are the VSS-side physical meaning of the *platform* signal's value.
VSS_REGISTRY = {
    "vehicle.state.speed_kph": {"path": "Vehicle.Speed", "unit": "km/h", "min": 0, "max": 350},
    "vehicle.state.ignition": {"path": "Vehicle.Powertrain.CombustionEngine.IsRunning",
                               "unit": "boolean", "min": 0, "max": 1},
    "vehicle.energy.battery_percent": {"path": "Vehicle.Powertrain.TractionBattery.StateOfCharge.Current",
                                       "unit": "percent", "min": 0, "max": 100},
    "vehicle.energy.range_km": {"path": "Vehicle.Powertrain.TractionBattery.Range",
                                "unit": "km", "min": 0, "max": 2000},
    "vehicle.location.latitude": {"path": "Vehicle.CurrentLocation.Latitude",
                                  "unit": "degrees", "min": -90, "max": 90},
    "vehicle.location.longitude": {"path": "Vehicle.CurrentLocation.Longitude",
                                   "unit": "degrees", "min": -180, "max": 180},
    "vehicle.climate.target_celsius": {"path": "Vehicle.Cabin.HVAC.Standalone.Temp",
                                       "unit": "Celsius", "min": 16, "max": 30},
    "vehicle.thermal.soc_celsius": {"path": "Vehicle.Chassis.Axle.Thermal.SocTemperature",
                                    "unit": "Celsius", "min": 0, "max": 125},
}

# Writes are a separate, deliberately narrow contract. A readable signal is not writable
# just because the adapter knows how; the platform names the exact signals an application
# may actuate, the grant each one needs, and the range it accepts. Adding a row here is a
# safety review, not a schema change. No raw CAN/UDS identifier ever crosses this boundary.
WRITABLE_SIGNALS = {
    "vehicle.climate.target_celsius": {
        "permission": "vehicle.climate.write", "type": "number",
        "minimum": 16, "maximum": 30, "unit": "Celsius",
    },
}

__all__ = ["SIGNAL_PERMISSIONS", "VSS_REGISTRY", "WRITABLE_SIGNALS", "VehicleAdapter"]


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