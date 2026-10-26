"""HAL config, selection, deadlines, health and the simulator reference providers."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.hal import (HardwareManager, ProviderRegistry, validate_config,
                      config_from_environment, load_config)
from aios.hal.health import CircuitBreaker
from aios.infra.errors import AiosError
from aios.simulator.providers import simulated_providers

ADMIN = "a" * 32
PROFILE = {
    "protocol": 1, "profile": "linux-dev", "os": "linux",
    "components": {
        "vehicle": {"provider": "simulator", "simulated": True, "timeout_ms": 250},
        "gnss": {"provider": "simulator", "simulated": True},
    },
    "fallback": {"allow_simulator": True},
}


class ConfigTests(unittest.TestCase):
    def test_a_profile_is_normalized_with_defaults(self):
        value = validate_config(PROFILE)
        self.assertEqual(value["profile"], "linux-dev")
        self.assertEqual(value["os"], "linux")
        self.assertEqual(value["components"]["vehicle"]["timeout_ms"], 250)
        self.assertEqual(value["components"]["gnss"]["timeout_ms"], 5000)
        self.assertTrue(value["fallback"]["allow_simulator"])

    def test_a_simulator_needs_the_fallback_switch(self):
        value = json.loads(json.dumps(PROFILE))
        value["fallback"]["allow_simulator"] = False
        with self.assertRaises(AiosError) as caught:
            validate_config(value)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_a_provider_named_simulator_cannot_claim_to_be_real(self):
        value = json.loads(json.dumps(PROFILE))
        value["fallback"]["allow_simulator"] = False
        value["components"]["gnss"]["simulated"] = False
        with self.assertRaises(AiosError) as caught:
            validate_config(value)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_unknown_fields_components_and_protocol_are_refused(self):
        cases = [
            {**PROFILE, "protocol": 2},
            {**PROFILE, "os": "solaris"},
            {**PROFILE, "mystery": True},
            {**PROFILE, "components": {"radar": {"provider": "simulator"}}},
            {**PROFILE, "components": {"gnss": {"provider": "simulator", "nope": 1}}},
            {**PROFILE, "components": {"gnss": {"provider": "simulator", "timeout_ms": 99}}},
            {**PROFILE, "components": {"gnss": {"provider": "simulator",
                                                "options": {"x": float("nan")}}}},
        ]
        for value in cases:
            with self.subTest(value=value):
                with self.assertRaises(AiosError):
                    validate_config(value)

    def test_a_profile_loads_from_a_file_or_the_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hardware.json"
            path.write_text(json.dumps(PROFILE), encoding="utf-8")
            self.assertEqual(load_config(path)["profile"], "linux-dev")
            self.assertEqual(config_from_environment(
                {"AIOS_HARDWARE_CONFIG": str(path)})["profile"], "linux-dev")
            self.assertIsNone(config_from_environment({}))

    def test_an_oversized_config_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hardware.json"
            path.write_text("{" + " " * 70000 + "}", encoding="utf-8")
            with self.assertRaises(AiosError) as caught:
                load_config(path)
            self.assertEqual(caught.exception.code, "QUOTA_EXCEEDED")


class FakeProvider:
    name = "fake"

    def __init__(self, result="ok"):
        self.result = result
        self.calls = 0
        self.closed = 0

    def ping(self):
        self.calls += 1
        return self.result

    def close(self):
        self.closed += 1


class RegistryTests(unittest.TestCase):
    def test_a_real_provider_beats_a_simulator_by_default(self):
        registry = ProviderRegistry()
        registry.register("gnss", FakeProvider(), name="simulator", simulated=True)
        registry.register("gnss", FakeProvider(), name="real")
        self.assertEqual(registry.select("gnss").name, "real")
        self.assertEqual(registry.select("gnss", allow_simulator=True).name, "real")

    def test_a_simulator_is_never_selected_without_permission(self):
        registry = ProviderRegistry()
        registry.register("gnss", FakeProvider(), name="simulator", simulated=True)
        self.assertIsNone(registry.select("gnss"))
        self.assertEqual(registry.select("gnss", allow_simulator=True).name, "simulator")
        self.assertIsNone(registry.select("gnss", name="simulator"))

    def test_an_exact_platform_match_wins_over_a_portable_provider(self):
        registry = ProviderRegistry()
        registry.register("gnss", FakeProvider(), name="portable")
        registry.register("gnss", FakeProvider(), name="board", os="android", arch="aarch64")
        self.assertEqual(registry.select("gnss", os="android", arch="aarch64").name, "board")
        self.assertEqual(registry.select("gnss", os="linux").name, "portable")

    def test_duplicate_registrations_are_refused(self):
        registry = ProviderRegistry()
        registry.register("gnss", FakeProvider(), name="one")
        with self.assertRaises(AiosError):
            registry.register("gnss", FakeProvider(), name="one")

    def test_unknown_components_are_refused(self):
        registry = ProviderRegistry()
        with self.assertRaises(AiosError):
            registry.register("radar", FakeProvider())
        with self.assertRaises(AiosError):
            registry.select("radar")


class BreakerTests(unittest.TestCase):
    def test_the_breaker_opens_then_allows_one_probe_after_cooldown(self):
        now = [0.0]
        breaker = CircuitBreaker(failure_threshold=2, cooldown_s=10,
                                 clock=lambda: now[0])
        breaker.failure("PROVIDER_TIMEOUT", timeout=True)
        self.assertEqual(breaker.snapshot()["state"], "closed")
        breaker.failure("PROVIDER_FAILED")
        self.assertEqual(breaker.snapshot()["state"], "open")
        self.assertFalse(breaker.allow())
        now[0] = 10
        self.assertTrue(breaker.allow())
        self.assertEqual(breaker.snapshot()["state"], "half_open")
        self.assertFalse(breaker.allow(), "only one recovery probe may be in flight")
        breaker.failure("PROVIDER_FAILED")
        self.assertEqual(breaker.snapshot()["state"], "open")
        now[0] = 21
        self.assertTrue(breaker.allow())
        breaker.success()
        self.assertEqual(breaker.snapshot()["state"], "closed")
        self.assertEqual(breaker.snapshot()["failures"], 0)


class ManagerTests(unittest.TestCase):
    def manager(self, provider, **kwargs):
        return HardwareManager(**{"allow_simulator": False, **kwargs})

    def test_a_call_reaches_the_selected_provider(self):
        provider = FakeProvider("position")
        manager = self.manager(provider)
        manager.register("gnss", provider, name="gnss")
        self.assertEqual(manager.call("gnss", "ping"), "position")

    def test_an_absent_provider_is_unavailable(self):
        manager = self.manager(FakeProvider())
        with self.assertRaises(AiosError) as caught:
            manager.call("gnss", "ping")
        self.assertEqual(caught.exception.code, "COMPONENT_UNAVAILABLE")

    def test_a_missing_method_is_not_supported(self):
        manager = self.manager(FakeProvider())
        manager.register("gnss", FakeProvider(), name="gnss")
        with self.assertRaises(AiosError) as caught:
            manager.call("gnss", "nope")
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")

    def test_a_slow_provider_hits_the_deadline_then_opens_the_breaker(self):
        class Slow(FakeProvider):
            def ping(self):
                time.sleep(0.2)

        manager = self.manager(Slow(), failure_threshold=1)
        manager.register("gnss", Slow(), name="slow")
        with self.assertRaises(AiosError) as caught:
            manager.call("gnss", "ping", timeout_ms=100)
        self.assertEqual(caught.exception.code, "PROVIDER_TIMEOUT")
        self.assertEqual(manager.health()["components"]["gnss"]["health"]["state"], "open")
        with self.assertRaises(AiosError) as caught:
            manager.call("gnss", "ping", timeout_ms=100)
        self.assertEqual(caught.exception.code, "COMPONENT_UNAVAILABLE")

    def test_a_caller_error_does_not_open_the_breaker(self):
        class Rejecting(FakeProvider):
            def ping(self):
                self.calls += 1
                raise AiosError("INVALID_ARGUMENT", "bad request")

        provider = Rejecting()
        manager = self.manager(provider, failure_threshold=1)
        manager.register("gnss", provider, name="gnss")
        for _ in range(2):
            with self.assertRaises(AiosError) as caught:
                manager.call("gnss", "ping")
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(provider.calls, 2)
        self.assertEqual(manager.health()["components"]["gnss"]["health"]["state"], "closed")

    def test_a_provider_failure_is_sanitized_and_opens_the_breaker(self):
        class Exploding(FakeProvider):
            def ping(self):
                raise RuntimeError("secret device path")

        manager = self.manager(Exploding(), failure_threshold=1)
        manager.register("gnss", Exploding(), name="gnss")
        with self.assertRaises(AiosError) as caught:
            manager.call("gnss", "ping")
        self.assertEqual(caught.exception.code, "PROVIDER_FAILED")
        self.assertNotIn("secret", caught.exception.message)
        self.assertEqual(manager.health()["components"]["gnss"]["health"]["state"], "open")

    def test_describe_reports_operations_health_and_simulation(self):
        manager = HardwareManager(allow_simulator=True)
        manager.register("gnss", FakeProvider(), name="simulator", simulated=True)
        described = manager.describe()["components"]["gnss"]
        self.assertTrue(described["simulated"])
        self.assertEqual(described["provider"], "simulator")
        self.assertIn("get", described["operations"])
        self.assertEqual(described["health"]["state"], "closed")

    def test_close_closes_registered_providers(self):
        provider = FakeProvider()
        manager = self.manager(provider)
        manager.register("gnss", provider, name="gnss")
        manager.close()
        self.assertEqual(provider.closed, 1)
        with self.assertRaises(AiosError):
            manager.call("gnss", "ping")
        manager.close()
        self.assertEqual(provider.closed, 1)


class SimulatorProviderTests(unittest.TestCase):
    def providers(self):
        return {provider.component: provider for provider in simulated_providers()}

    def test_every_component_has_a_simulated_provider(self):
        self.assertEqual(set(self.providers()),
                         {"vehicle", "camera", "audio", "gnss", "map", "motion", "network"})
        for component, provider in self.providers().items():
            with self.subTest(component=component):
                self.assertTrue(provider.simulated)
                self.assertEqual(provider.capabilities()[0]["component"], component)

    def test_vehicle_writes_and_subscriptions_are_simulated(self):
        vehicle = self.providers()["vehicle"]
        value = vehicle.write("vehicle.climate.target_celsius", 24)
        self.assertEqual(value["value"], 24)
        subscription = vehicle.subscribe(["vehicle.energy.battery_percent"])
        self.assertEqual(subscription["initial"]["vehicle.energy.battery_percent"]["quality"],
                         "simulated")
        vehicle.unsubscribe(subscription["id"])
        with self.assertRaises(AiosError):
            vehicle.unsubscribe(subscription["id"])

    def test_camera_streams_real_containers_but_marks_them_simulated(self):
        camera = self.providers()["camera"]
        captured = camera.capture({"width": 320, "height": 240})
        self.assertEqual(captured["data"]["media"]["mime"], "image/jpeg")
        stream = camera.open_stream({"format": "png", "max_fps": 30})
        frame = camera.read_frame(stream, 10)
        self.assertEqual(frame["mime"], "image/png")
        self.assertTrue(frame["payload"].startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(frame["simulated"])
        camera.close_stream(stream)
        with self.assertRaises(AiosError):
            camera.read_frame(stream, 10)

    def test_audio_player_and_recorder_lifecycles(self):
        audio = self.providers()["audio"]
        player = audio.open_player({"source": "sim"})
        self.assertEqual(audio.play(player["id"])["state"], "playing")
        self.assertEqual(audio.set_volume(player["id"], 0.5)["volume"], 0.5)
        self.assertEqual(audio.write_player(player["id"], b"\x00\x00")["written"], 2)
        audio.close_player(player["id"])
        recorder = audio.open_recorder({"format": "pcm16"})
        chunk = audio.read_chunk(recorder["id"], 10)
        self.assertTrue(chunk["payload"])
        self.assertTrue(chunk["simulated"])
        audio.close_recorder(recorder["id"])

    def test_gnss_map_motion_and_network_are_marked_simulated(self):
        providers = self.providers()
        self.assertEqual(providers["gnss"].get_fix()["quality"], "simulated")
        self.assertTrue(providers["map"].route({})["simulated"])
        self.assertEqual(len(providers["motion"].snapshot({"max_samples": 2})["data"]["samples"]), 2)
        self.assertTrue(providers["network"].status()["data"]["online"])
        with self.assertRaises(AiosError):
            providers["motion"].snapshot({"max_samples": 101})


class CoreWiringTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def core(self, **kwargs):
        core = Core(Path(self.temp.name) / "core.db", ADMIN, **kwargs)
        self.addCleanup(core.close)
        return core

    def test_without_a_flag_the_vehicle_is_unavailable_and_no_provider_exists(self):
        core = self.core()
        self.assertEqual(type(core.vehicle).__name__, "UnavailableVehicle")
        self.assertIsNone(core.hal.provider("vehicle"))
        self.assertEqual(core.hal.describe()["components"]["gnss"]["status"], "unavailable")

    def test_vehicle_simulation_registers_only_the_vehicle(self):
        core = self.core(simulate_vehicle=True)
        self.assertEqual(core.hal.describe()["components"]["vehicle"]["provider"], "simulator")
        self.assertIsNone(core.hal.provider("gnss"))

    def test_hardware_simulation_registers_every_component(self):
        core = self.core(simulate_hardware=True)
        for component in ("vehicle", "camera", "audio", "gnss", "map", "motion", "network"):
            with self.subTest(component=component):
                self.assertIsNotNone(core.hal.provider(component))
        self.assertEqual(core.hal.describe()["components"]["gnss"]["status"], "ready")

    def test_a_configured_provider_that_is_not_registered_is_unavailable(self):
        config = validate_config({
            "protocol": 1, "profile": "test", "os": "linux",
            "components": {"gnss": {"provider": "android_gnss"}},
        })
        core = self.core(hardware=config)
        self.assertEqual(core.hal.describe()["components"]["gnss"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
