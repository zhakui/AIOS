"""The simulator is opt-in: a platform with no vehicle says so.

`SimulatedVehicle` used to be the default adapter, which made a Core with nothing
attached indistinguishable from one wired to a car - `vehicle.read` returned a
plausible 65% battery and every downstream safety decision looked fine. Starting
without a vehicle now fails on purpose, and this file pins both halves of that:

* the default is unavailability, with a message that names the fix;
* the admission gate that depends on vehicle state refuses rather than assumes.
"""
import tempfile
import unittest
from pathlib import Path

from aios.simulator.vehicle import SimulatedVehicle, UnavailableVehicle
from aios.control.core import Core
from aios.infra.errors import AiosError
from tests.test_core import ADMIN, manifest


class VehicleIsOptionalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def core(self, **kwargs):
        return Core(Path(self.temp.name) / "core.db", ADMIN, **kwargs)

    def test_without_a_flag_no_vehicle_is_attached(self):
        core = self.core()
        try:
            self.assertIsInstance(core.vehicle, UnavailableVehicle)
            self.assertEqual(core.vehicle.name, "unavailable")
        finally:
            core.close()

    def test_reading_a_signal_fails_and_names_the_fix(self):
        core = self.core()
        try:
            with self.assertRaises(AiosError) as caught:
                core.vehicle.read("vehicle.energy.battery_percent")
            self.assertEqual(caught.exception.code, "VEHICLE_UNAVAILABLE")
            # The message is the remedy, not just "unavailable".
            self.assertIn("--simulate-vehicle", caught.exception.message)
        finally:
            core.close()

    def test_the_signal_vocabulary_is_still_reported(self):
        """Which signals exist is a contract; only reading them needs a car.

        `capabilities.list` enumerates the signal vocabulary so an operator can grant a
        permission domain before an adapter is attached.
        """
        self.assertEqual(UnavailableVehicle.SIGNAL_PERMISSIONS,
                         SimulatedVehicle.SIGNAL_PERMISSIONS)

    def test_admission_refuses_rather_than_assume_it_is_parked(self):
        """The camera-while-driving gate needs a real speed reading.

        Assuming "no vehicle means not driving" would silently remove a safety gate from
        a deployment that forgot its adapter - the exact failure this change exists for.
        """
        core = self.core()
        try:
            m = manifest()
            token = core.dispatch(ADMIN, "admin.apps.install",
                                  {"manifest": m, "grants": m["permissions"]})["token"]
            with self.assertRaises(AiosError) as caught:
                core.dispatch(token, "app.transition", {"state": "foreground"})
            self.assertEqual(caught.exception.code, "VEHICLE_UNAVAILABLE")
        finally:
            core.close()

    def test_opting_in_restores_the_simulator(self):
        core = self.core(simulate_vehicle=True)
        try:
            self.assertIsInstance(core.vehicle, SimulatedVehicle)
            signal = core.vehicle.read("vehicle.energy.battery_percent")
            self.assertEqual(signal["value"], 65.0)
            self.assertEqual(signal["quality"], "simulated")
        finally:
            core.close()


if __name__ == "__main__":
    unittest.main()