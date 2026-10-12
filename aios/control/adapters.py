"""Hardware boundary. Simulator results always identify their origin."""
import time
import uuid
from typing import Protocol

from ..infra.errors import require


class VehicleAdapter(Protocol):
    name: str
    SIGNAL_PERMISSIONS: dict
    def read(self, signal: str): ...
    def submit_climate(self, temperature: float): ...
    def command(self, command_id: str): ...


class SimulatedVehicle:
    name = "simulator"
    SIGNAL_PERMISSIONS = {
        "vehicle.state.speed_kph": "vehicle.state.read",
        "vehicle.state.ignition": "vehicle.state.read",
        "vehicle.energy.battery_percent": "vehicle.energy.read",
        "vehicle.energy.range_km": "vehicle.energy.read",
        "vehicle.location.latitude": "vehicle.location.read",
        "vehicle.location.longitude": "vehicle.location.read",
        "vehicle.climate.target_celsius": "vehicle.climate.read",
    }

    def __init__(self):
        self.values = {
            "vehicle.state.speed_kph": 0.0,
            "vehicle.state.ignition": True,
            "vehicle.energy.battery_percent": 65.0,
            "vehicle.energy.range_km": 280.0,
            "vehicle.location.latitude": 31.2304,
            "vehicle.location.longitude": 121.4737,
            "vehicle.climate.target_celsius": 22.0,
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
            }
            low, high = ranges[signal]
            require(type(value) in (int, float) and low <= value <= high,
                    "INVALID_ARGUMENT", "signal value out of range")
        self.values[signal] = value
        self.updated = time.time()
        return self.read(signal)
