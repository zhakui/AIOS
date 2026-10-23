"""The vehicle hardware boundary, and the two adapters that implement it.

Which signals exist and which grant each one needs is a platform contract, not a
simulator detail, so `SIGNAL_PERMISSIONS` and the `VehicleAdapter` protocol stay in
`control/adapters.py` where the vehicle router reads them. What moves here is the part
that is genuinely optional: an adapter that invents readings, and the one that refuses.

The simulator is never the default. A platform that boots with it attached is
indistinguishable at runtime from one attached to a car, so `--simulate-vehicle` is the
only way to get one.
"""
import time
import uuid

from ..infra.errors import AiosError, require
from ..infra.vehicle import SIGNAL_PERMISSIONS, VehicleAdapter

__all__ = ["SimulatedVehicle", "UnavailableVehicle", "VehicleAdapter"]


class SimulatedVehicle:
    """A vehicle that answers with fixed values and says so on every read."""

    name = "simulator"
    SIGNAL_PERMISSIONS = SIGNAL_PERMISSIONS

    def __init__(self):
        self.values = {
            "vehicle.state.speed_kph": 0.0,
            "vehicle.state.ignition": True,
            "vehicle.energy.battery_percent": 65.0,
            "vehicle.energy.range_km": 280.0,
            "vehicle.location.latitude": 31.2304,
            "vehicle.location.longitude": 121.4737,
            "vehicle.climate.target_celsius": 22.0,
            # Below the default admission threshold (70 C) so a simulated vehicle
            # never blocks inference out of the box (NFR-030).
            "vehicle.thermal.soc_celsius": 40.0,
        }
        self.commands = {}
        self.updated = time.time()

    def read(self, signal):
        require(signal in self.values, "NOT_FOUND", "unknown vehicle signal")
        return {"signal": signal, "value": self.values[signal], "timestamp": self.updated,
                "quality": "simulated", "adapter": "simulator"}

    def submit_climate(self, temperature):
        require(type(temperature) in (int, float) and 16 <= temperature <= 30,
                "INVALID_ARGUMENT", "temperature must be 16..30 Celsius")
        require(len(self.commands) < 10000, "QUOTA_EXCEEDED", "simulator command history full")
        command = {"id": uuid.uuid4().hex, "state": "accepted", "temperature": temperature,
                   "adapter": "simulator", "created": time.time()}
        self.commands[command["id"]] = command
        return dict(command)

    def command(self, command_id):
        require(command_id in self.commands, "NOT_FOUND", "command not found")
        return dict(self.commands[command_id])

    def confirm(self, command_id, success):
        command = self.commands.get(command_id)
        require(command is not None, "NOT_FOUND", "command not found")
        require(command["state"] == "accepted", "INVALID_STATE", "command already terminal")
        command["state"] = "succeeded" if success else "failed"
        if success:
            self.values["vehicle.climate.target_celsius"] = command["temperature"]
            self.updated = time.time()
        return dict(command)

    def update(self, signal, value):
        require(signal in self.values, "NOT_FOUND", "unknown signal")
        if signal.endswith("ignition"):
            require(type(value) is bool, "INVALID_ARGUMENT", "ignition must be boolean")
        else:
            ranges = {
                "vehicle.state.speed_kph": (0, 350),
                "vehicle.energy.battery_percent": (0, 100),
                "vehicle.energy.range_km": (0, 2000),
                "vehicle.location.latitude": (-90, 90),
                "vehicle.location.longitude": (-180, 180),
                "vehicle.climate.target_celsius": (16, 30),
                "vehicle.thermal.soc_celsius": (0, 125),
            }
            low, high = ranges[signal]
            require(type(value) in (int, float) and low <= value <= high,
                    "INVALID_ARGUMENT", "signal value out of range")
        self.values[signal] = value
        self.updated = time.time()
        return self.read(signal)


class UnavailableVehicle:
    """The default adapter: no vehicle, and no pretending.

    A platform that boots with a simulator as its default adapter is indistinguishable at
    runtime from one attached to a car - a `vehicle.read` returns a plausible battery
    percentage and every downstream decision looks fine. Starting without a vehicle says so
    instead: the method fails with `VEHICLE_UNAVAILABLE` and the reason is the message,
    not a value an application had to notice was fictional.

    The signal vocabulary is still reported, because which signals *exist* is a contract;
    only reading them is refused.
    """

    name = "unavailable"
    SIGNAL_PERMISSIONS = SIGNAL_PERMISSIONS

    def read(self, signal):
        require(signal in SIGNAL_PERMISSIONS, "NOT_FOUND", "unknown vehicle signal")
        raise AiosError("VEHICLE_UNAVAILABLE",
                        "no vehicle adapter is configured for this platform; start it with a "
                        "vehicle adapter, or --simulate-vehicle for development")

    def submit_climate(self, temperature):
        raise AiosError("VEHICLE_UNAVAILABLE", "no vehicle adapter is configured for this platform")

    def command(self, command_id):
        raise AiosError("VEHICLE_UNAVAILABLE", "no vehicle adapter is configured for this platform")

    def confirm(self, command_id, success):
        raise AiosError("VEHICLE_UNAVAILABLE", "no vehicle adapter is configured for this platform")