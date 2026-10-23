"""Vehicle routing and the safety policy that guards the hardware boundary.

Park BEFORE camera work; no background work below 20% charge. These are not routing
concerns, but they are the admission rules that decide whether a request may reach
the vehicle at all, so they live beside the dispatcher that applies them.
"""
from ...infra.database.store import encode
from ...infra.errors import AiosError, require, text
from ...infra.trace import trace
from ...infra.vehicle import VSS_REGISTRY


class VehicleRouter:
    def __init__(self, core):
        self.core = core

    def admit(self, resource, profile):
        require(self.vehicle_value("vehicle.state.ignition"), "STATE_RESTRICTED", "vehicle is sleeping")
        require(not (resource == "camera.semantic" and self.vehicle_value("vehicle.state.speed_kph") > 0),
                "STATE_RESTRICTED", "reference camera policy requires parked vehicle")
        require(not (profile in ("background", "idle") and self.vehicle_value("vehicle.energy.battery_percent") < 20),
                "STATE_RESTRICTED", "background work disabled at low battery")
        # Thermal gate (DDS-049): above the configured SoC temperature no new admission
        # takes on more heat. Only *new* leases are refused - running work is left alone,
        # because evicting in-flight inference to cool down a fraction of a degree trades
        # a user-visible stall for a negligible thermal margin. The threshold is admin
        # configuration, not code, so an OEM tune does not ship a new build.
        threshold = self.core.store.db.execute(
            "SELECT value FROM meta WHERE key='safety.thermal_max_celsius'").fetchone()
        require(self.vehicle_value("vehicle.thermal.soc_celsius") <
                (float(threshold[0]) if threshold else 70.0),
                "STATE_RESTRICTED", "thermal admission gate: SoC at or above configured maximum")

    def vehicle_value(self, signal):
        # Traced before the read because a read on an unattached vehicle raises, and the
        # refusal is what every inference, transition and lease acquisition surfaces as -
        # naming the adapter and the signal turns "VEHICLE_UNAVAILABLE" into a diagnosis.
        trace("vehicle", "signal.read", signal=signal, adapter=self.core.vehicle.name)
        reading = self.core.vehicle.read(signal)
        require(reading.get("quality") in ("valid", "simulated"), "STATE_UNAVAILABLE", "vehicle policy state unavailable")
        return reading["value"]

    def enforce(self):
        for lease in list(self.core.broker.leases.values()):
            try:
                self.admit(lease.resource, lease.profile)
            except AiosError:
                self.core.broker._remove(lease, "vehicle state changed")
        if self.vehicle_value("vehicle.energy.battery_percent") < 20:
            for row in self.core.store.db.execute("SELECT * FROM apps WHERE state='background'").fetchall():
                self.core._transition(self.core._app(row), "suspended")
        self.core.runtime.tick()

    def handle(self, app, method, params):
        if method in ("vehicle.subscribe", "vehicle.unsubscribe"):
            signal = text(params.get("signal"), "signal", 128)
            permission = self.core.vehicle.SIGNAL_PERMISSIONS.get(signal)
            require(permission is not None, "NOT_FOUND", "unknown signal")
            self.core._permit(app, permission)
            if method == "vehicle.unsubscribe":
                self.core.store.db.execute("DELETE FROM subscriptions WHERE app_id=? AND user_id=? AND signal=?", (app["id"], app["user_id"], signal))
                return {"unsubscribed": True}
            value = self.core.vehicle.read(signal)
            self.core.store.db.execute("INSERT OR REPLACE INTO subscriptions VALUES(?,?,?,?)", (app["id"], app["user_id"], signal, encode(value["value"])))
            return {"subscribed": True, "initial": value}
        if method == "vehicle.read":
            signal = text(params.get("signal"), "signal", 128)
            permission = self.core.vehicle.SIGNAL_PERMISSIONS.get(signal)
            require(permission is not None, "NOT_FOUND", "unknown signal")
            self.core._permit(app, permission)
            return self.core.vehicle.read(signal)
        if method == "vehicle.vss_map":
            # The COVESA VSS mapping (DDS-051). Same grant as vehicle.read: the table
            # describes signals an adapter could read, not a reading of this vehicle.
            # An adapter may override paths (contracts/04); this build returns the
            # registry itself - the override hook is declared but not wired.
            for permission in ("vehicle.state.read", "vehicle.energy.read"):
                self.core._permit(app, permission)
            return {"mapping": VSS_REGISTRY, "spec": "COVESA VSS", "adapter": self.core.vehicle.name}
        if method == "vehicle.climate.submit":
            self.core._permit(app, "vehicle.climate.write")
            require(self.vehicle_value("vehicle.state.ignition"), "STATE_RESTRICTED", "ignition is off")
            result = self.core.vehicle.submit_climate(params.get("temperature"))
            self.core.command_owners[result["id"]] = (app["id"], app["user_id"])
            self.core.store.event("vehicle.command.accepted", result, app["id"], app["user_id"])
            return result
        require(method == "vehicle.command.get", "METHOD_NOT_FOUND", "unknown vehicle method")
        self.core._permit(app, "vehicle.climate.write")
        command_id = text(params.get("command_id"), "command_id", 128)
        require(self.core.command_owners.get(command_id) == (app["id"], app["user_id"]),
                "NOT_FOUND", "command not found")
        return self.core.vehicle.command(command_id)

    def poll(self):
        rows = self.core.store.db.execute("SELECT * FROM subscriptions").fetchall()
        for row in rows:
            try:
                app = self.core._resolve_app(row["app_id"], row["user_id"])
                self.core._permit(app, self.core.vehicle.SIGNAL_PERMISSIONS[row["signal"]])
                value = self.core.vehicle.read(row["signal"])
                encoded = encode(value["value"])
                if encoded != row["last_value"]:
                    self.core.store.event("vehicle.signal", value, app["id"], app["user_id"])
                    self.core.store.db.execute("UPDATE subscriptions SET last_value=? WHERE app_id=? AND user_id=? AND signal=?",
                                          (encoded, app["id"], app["user_id"], row["signal"]))
            except AiosError:
                continue

