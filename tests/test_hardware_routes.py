"""P3: bounded hardware routes, and the Agent/Workflow projection over them.

The capability table is the authority for what exists; these tests pin the parts an
application can actually reach. Every route re-checks grants, every provider answer is a
reading, and capture/playback still sit behind the lease and vehicle-admission gates the
older perception routes already used.
"""
import json
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.control.router.hardware import HardwareRouter
from aios.hal import HardwareManager
from aios.infra.catalog import METHOD_INDEX
from aios.infra.errors import AiosError
from aios.infra.hardware import OPERATIONS, reading
from aios.simulator.providers import SimulatedVehicleBus
from tests.test_core import ADMIN, manifest

P3_METHODS = (
    "hardware.capabilities", "vehicle.write", "camera.capture", "audio.capture",
    "audio.play_media", "gnss.get", "map.route", "map.search", "map.geocode",
    "map.reverse_geocode", "motion.snapshot", "network.link",
)
HARDWARE = ["tool.read", "tool.invoke", "gnss.read", "map.read", "map.route",
            "motion.read", "network.link.read", "camera.frame.read", "audio.record",
            "audio.play", "media.read", "vehicle.climate.write"]


class RouteCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_hardware=True)
        self.addCleanup(self.core.close)
        self.tokens = {}

    def install(self, name, permissions, state="foreground"):
        m = manifest("com.example." + name, permissions)
        token = self.core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": m,
                                    "grants": m["permissions"]})["token"]
        if state != "installed":
            self.core.dispatch(token, "app.transition", {"state": state})
        self.tokens[name] = token
        return token

    def call(self, app, method, params=None, **fields):
        self.assertFalse(params is not None and fields,
                         "pass either a params object or keyword fields")
        return self.core.dispatch(self.tokens[app], method,
                                  params if params is not None else fields)

    def error(self, code, callback):
        with self.assertRaises(AiosError) as caught:
            callback()
        self.assertEqual(caught.exception.code, code, caught.exception.message)
        return caught.exception

    @staticmethod
    def operations(capabilities):
        return {operation["method"] for component in capabilities["components"].values()
                for operation in component["operations"]}


class CatalogTests(RouteCase):
    def test_every_new_route_is_catalogued_and_backed_by_the_capability_table(self):
        for method in P3_METHODS:
            self.assertIn(method, METHOD_INDEX, method)
        for method in P3_METHODS:
            if method == "hardware.capabilities":
                continue
            self.assertIn(method, OPERATIONS, method)
            self.assertTrue(OPERATIONS[method]["bounded"], method)

    def test_p4_stream_and_player_operations_are_routed(self):
        # The legacy vehicle subscription predates the data plane and keeps its route.
        routed = [method for method, spec in OPERATIONS.items()
                  if (spec["stream"] or method.startswith(("audio.player.",
                                                          "audio.recorder.")))
                  and method not in ("vehicle.subscribe", "vehicle.unsubscribe")]
        self.assertTrue(routed)
        for method in routed:
            self.assertIn(method, METHOD_INDEX, method)
            self.assertFalse(OPERATIONS[method]["agent"], method)
            self.assertFalse(OPERATIONS[method]["workflow"], method)
        self.assertIn("stream.stats", METHOD_INDEX)


class CapabilityTests(RouteCase):
    def test_capabilities_are_filtered_by_grants_and_hide_health(self):
        self.install("full", HARDWARE)
        capabilities = self.call("full", "hardware.capabilities")
        self.assertEqual(set(capabilities),
                         {"protocol", "profile", "os", "components"})
        for component in capabilities["components"].values():
            self.assertEqual(set(component),
                             {"provider", "status", "simulated", "operations"})
            for operation in component["operations"]:
                self.assertNotEqual(operation["method"], "hardware.health")
        advertised = self.operations(capabilities)
        self.assertTrue({"gnss.get", "map.route", "motion.snapshot",
                         "network.link", "vehicle.write", "camera.capture",
                         "audio.capture", "audio.play_media",
                         "camera.stream.start", "camera.stream.stop",
                         "audio.recorder.start", "audio.recorder.stop",
                         "audio.player.open", "audio.player.close",
                         "gnss.subscribe", "motion.subscribe",
                         "network.link.subscribe"} <= advertised)
        # Streaming stays app-only; the table encodes that and discovery repeats it.
        for method in advertised:
            if OPERATIONS.get(method, {}).get("stream"):
                self.assertFalse(OPERATIONS[method]["agent"], method)

    def test_a_narrow_installation_sees_only_what_it_may_call(self):
        self.install("microphone", ["audio.record"])
        capabilities = self.call("microphone", "hardware.capabilities")
        self.assertEqual(self.operations(capabilities),
                         {"audio.capture", "audio.recorder.start",
                          "audio.recorder.stop"})
        audio = capabilities["components"]["audio"]
        self.assertEqual([operation["method"] for operation in audio["operations"]],
                         ["audio.capture", "audio.recorder.start",
                          "audio.recorder.stop"])
        self.assertTrue(audio["simulated"])
        self.assertFalse(capabilities["components"]["gnss"]["operations"])

    def test_system_support_reports_availability_without_health_counters(self):
        self.install("support", [])
        support = self.call("support", "system.support")["hardware"]
        for component in support["components"].values():
            self.assertEqual(set(component), {"provider", "status", "simulated"})

    def test_health_requires_the_administrator_credential(self):
        self.install("diagnostics", [])
        self.error("PERMISSION_DENIED",
                   lambda: self.call("diagnostics", "hardware.health"))
        health = self.core.dispatch(ADMIN, "hardware.health", {})
        self.assertIn("health", health["components"]["gnss"])


class ReadingRouteTests(RouteCase):
    def test_gnss_map_motion_and_network_link_return_readings(self):
        self.install("navigator", HARDWARE)
        fix = self.call("navigator", "gnss.get")
        self.assertEqual((fix["component"], fix["quality"]), ("gnss", "simulated"))
        self.assertEqual(fix["data"]["fix"], "3d")

        destination = {"lat": 31.2304, "lon": 121.4737}
        route = self.call("navigator", "map.route", destination=destination)
        self.assertEqual(route["component"], "map")
        self.assertEqual(route["data"]["destination"],
                         {"latitude": 31.2304, "longitude": 121.4737})

        search = self.call("navigator", "map.search", query="coffee",
                           near={"latitude": 31.0, "longitude": 121.0})
        self.assertEqual(search["data"]["query"], "coffee")
        geocode = self.call("navigator", "map.geocode", address="People's Square")
        self.assertEqual(geocode["data"]["address"], "People's Square")
        reverse = self.call("navigator", "map.reverse_geocode",
                            latitude=31.0, longitude=121.0)
        self.assertEqual(reverse["data"]["latitude"], 31.0)

        motion = self.call("navigator", "motion.snapshot",
                           window_ms=250, max_samples=2, events=["brake"])
        self.assertEqual(motion["component"], "motion")
        self.assertEqual(len(motion["data"]["samples"]), 2)
        self.assertEqual(motion["data"]["window_ms"], 250)

        link = self.call("navigator", "network.link", interface="can0")
        self.assertEqual(link["component"], "network")
        self.assertEqual(link["data"]["interface"], "can0")
        self.assertTrue(link["data"]["online"])

    def test_map_and_motion_inputs_are_bounded(self):
        self.install("bounded", HARDWARE)
        cases = [
            ("map.route", {"destination": {}}),
            ("map.route", {"destination": {"latitude": 0, "lat": 0, "longitude": 0}}),
            ("map.route", {"destination": {"latitude": 91, "longitude": 0}}),
            ("map.route", {"destination": {"latitude": 0, "longitude": 0},
                           "waypoints": [{"latitude": 0, "longitude": 0}] * 9}),
            ("map.route", {"destination": {"latitude": 0, "longitude": 0},
                           "mode": "flying"}),
            ("map.search", {"query": ""}),
            ("map.geocode", {"address": "a" * 513}),
            ("map.reverse_geocode", {"latitude": "north", "longitude": 0}),
            ("motion.snapshot", {"max_samples": 101}),
            ("motion.snapshot", {"events": ["x"] * 33}),
            ("network.link", {"interface": "x" * 65}),
        ]
        for method, params in cases:
            with self.subTest(method=method, params=params):
                self.error("INVALID_ARGUMENT",
                           lambda: self.call("bounded", method, **params))


class CaptureTests(RouteCase):
    def test_camera_capture_needs_the_frame_lease_and_a_foreground_app(self):
        self.install("camera", ["camera.frame.read", "camera.semantic.read"])
        semantic = self.call("camera", "resource.acquire", resource="camera.semantic")
        self.error("LEASE_INVALID",
                   lambda: self.call("camera", "camera.capture",
                                     lease_id=semantic["id"]))
        frame = self.call("camera", "resource.acquire", resource="camera.frame")
        captured = self.call("camera", "camera.capture", lease_id=frame["id"],
                             format="png", width=320, height=240)
        self.assertEqual(captured["component"], "camera")
        self.assertTrue(captured["simulated"])
        self.assertEqual(captured["data"]["format"], "png")
        media = captured["data"]["media"]
        self.assertEqual(media["mime"], "image/png")
        self.assertEqual((media["width"], media["height"]), (320, 240))

        self.core.dispatch(self.tokens["camera"], "app.transition",
                           {"state": "background"})
        self.error("INVALID_STATE",
                   lambda: self.call("camera", "camera.capture", lease_id=frame["id"]))

    def test_recording_and_playback_share_the_audio_tenancies(self):
        self.install("record-only", ["audio.record"])
        microphone = self.call("record-only", "resource.acquire", resource="audio.input")
        captured = self.call("record-only", "audio.capture", lease_id=microphone["id"],
                             duration_ms=200)
        self.assertEqual(captured["component"], "audio")
        self.assertEqual(captured["data"]["media"]["mime"], "audio/pcm")
        self.assertEqual(captured["data"]["media"]["duration_ms"], 200)
        self.error("PERMISSION_DENIED",
                   lambda: self.call("record-only", "resource.acquire",
                                     resource="audio.output"))

    def test_recognition_reads_an_owned_audio_blob(self):
        self.install("asr", ["audio.speech.input", "media.read", "media.write"])
        microphone = self.call("asr", "resource.acquire", resource="audio.input")
        clip = self.call("asr", "media.put", name="clip.mp3", mime="audio/mpeg",
                         content_base64="aGVsbG8=")
        recognized = self.call("asr", "audio.recognize",
                               lease_id=microphone["id"],
                               media_id=clip["media_id"])
        self.assertEqual(recognized["component"], "audio")
        self.assertEqual(recognized["data"]["mime"], "audio/mpeg")
        self.assertEqual(recognized["data"]["bytes"], 5)

    def test_playback_resolves_an_owned_media_blob(self):
        self.install("playback", ["audio.play", "media.read", "media.write"])
        speaker = self.call("playback", "resource.acquire", resource="audio.output")
        blob = self.call("playback", "media.put", name="tone.mp3", mime="audio/mpeg",
                         content_base64="aGVsbG8=")
        played = self.call("playback", "audio.play_media", lease_id=speaker["id"],
                           media_id=blob["media_id"])
        self.assertEqual(played["component"], "audio")
        self.assertEqual(played["data"], {"media_id": blob["media_id"],
                                          "state": "played",
                                          "audio_emitted": False})

    def test_playback_refuses_another_installation_blob(self):
        self.install("owner", ["audio.play", "media.read", "media.write"])
        self.install("stranger", ["audio.play", "media.read"])
        speaker = self.call("stranger", "resource.acquire", resource="audio.output")
        blob = self.call("owner", "media.put", name="tone.mp3", mime="audio/mpeg",
                         content_base64="aGVsbG8=")
        self.error("NOT_FOUND",
                   lambda: self.call("stranger", "audio.play_media",
                                     lease_id=speaker["id"],
                                     media_id=blob["media_id"]))


class VehicleWriteTests(RouteCase):
    def test_a_write_is_whitelisted_foreground_rate_limited_and_confirmed(self):
        self.install("driver", ["vehicle.climate.write", "vehicle.state.read"])
        result = self.call("driver", "vehicle.write",
                           signal="vehicle.climate.target_celsius", value=24)
        self.assertEqual(result["component"], "vehicle")
        self.assertEqual(result["data"]["value"], 24)
        self.assertEqual(result["quality"], "simulated")
        self.error("RATE_LIMITED",
                   lambda: self.call("driver", "vehicle.write",
                                     signal="vehicle.climate.target_celsius",
                                     value=25))
        self.error("INVALID_ARGUMENT",
                   lambda: self.call("driver", "vehicle.write",
                                     signal="vehicle.climate.target_celsius",
                                     value=40))
        self.error("NOT_FOUND",
                   lambda: self.call("driver", "vehicle.write",
                                     signal="vehicle.state.speed_kph", value=1))

    def test_a_write_needs_the_climate_grant_and_a_foreground_app(self):
        self.install("reader", ["vehicle.state.read"])
        self.error("PERMISSION_DENIED",
                   lambda: self.call("reader", "vehicle.write",
                                     signal="vehicle.climate.target_celsius",
                                     value=24))
        self.install("parked", ["vehicle.climate.write"])
        self.core.dispatch(self.tokens["parked"], "app.transition",
                           {"state": "background"})
        self.error("INVALID_STATE",
                   lambda: self.call("parked", "vehicle.write",
                                     signal="vehicle.climate.target_celsius",
                                     value=24))

    def test_a_provider_answer_must_confirm_the_written_value(self):
        class MismatchVehicle(SimulatedVehicleBus):
            def write(self, signal, value):
                confirmed = super().write(signal, value)
                confirmed["value"] = value + 1
                return confirmed

        manager = HardwareManager(allow_simulator=True)
        manager.register("vehicle", MismatchVehicle(), name="simulator",
                         simulated=True)
        with tempfile.TemporaryDirectory() as directory:
            core = Core(Path(directory) / "mismatch.db", ADMIN, hardware=manager,
                        simulate_vehicle=False, simulate_hardware=False)
            try:
                m = manifest("com.example.mismatch", ["vehicle.climate.write"])
                token = core.dispatch(ADMIN, "admin.apps.install",
                                      {"manifest": m,
                                       "grants": m["permissions"]})["token"]
                core.dispatch(token, "app.transition", {"state": "foreground"})
                with self.assertRaises(AiosError) as caught:
                    core.dispatch(token, "vehicle.write", {
                        "signal": "vehicle.climate.target_celsius", "value": 24})
                self.assertEqual(caught.exception.code, "PROVIDER_FAILED")
            finally:
                core.close()


class ProviderAnswerTests(unittest.TestCase):
    class Provider:
        name = "test"
        simulated = True

    def test_a_valid_envelope_is_passed_through(self):
        value = reading("gnss", "test", {"fix": "3d"}, 0, quality="simulated",
                        simulated=True)
        self.assertEqual(HardwareRouter.checked("gnss", self.Provider(), value), value)

    def test_wrong_component_invalid_shape_and_false_markers_are_provider_faults(self):
        wrong = reading("map", "test", {}, 0, quality="simulated", simulated=True)
        with self.assertRaises(AiosError) as caught:
            HardwareRouter.checked("gnss", self.Provider(), wrong)
        self.assertEqual(caught.exception.code, "PROVIDER_FAILED")
        with self.assertRaises(AiosError) as caught:
            HardwareRouter.checked("gnss", self.Provider(), {"data": {}})
        self.assertEqual(caught.exception.code, "PROVIDER_FAILED")

        class Real:
            name = "real"
            simulated = False

        marked = reading("gnss", "real", {}, 0, quality="simulated", simulated=True)
        with self.assertRaises(AiosError) as caught:
            HardwareRouter.checked("gnss", Real(), marked)
        self.assertEqual(caught.exception.code, "PROVIDER_FAILED")


class ProjectionTests(RouteCase):
    def app(self, name):
        core = self.core
        return core._resolve_app(
            core.dispatch(self.tokens[name], "app.self", {})["id"],
            core.dispatch(self.tokens[name], "app.self", {})["user_id"])

    def tool_ids(self, name):
        return {tool["id"] for tool in self.call(name, "tool.list")}

    def test_new_builtins_are_visible_and_streaming_tools_are_not(self):
        self.install("projected", HARDWARE)
        shown = self.tool_ids("projected")
        self.assertTrue({"builtin.gnss.get", "builtin.map.route",
                         "builtin.motion.snapshot", "builtin.network.link",
                         "builtin.vehicle.write", "builtin.camera.capture",
                         "builtin.audio.capture", "builtin.audio.play_media"} <= shown)
        self.assertFalse(any(name.endswith(".subscribe") or ".stream." in name or
                             ".player." in name or ".recorder." in name
                             for name in shown))

        self.install("unprivileged", ["tool.read"])
        withheld = self.tool_ids("unprivileged")
        for name in ("builtin.gnss.get", "builtin.map.route",
                     "builtin.vehicle.write", "builtin.camera.capture"):
            self.assertNotIn(name, withheld)

    def test_vehicle_write_narrows_to_the_whitelisted_signal(self):
        self.install("writer", ["tool.read", "tool.invoke", "vehicle.climate.write"])
        tools = self.core.platform.tools
        app = self.app("writer")
        tool, effect, arguments = tools.prepare(
            app, "builtin.vehicle.write",
            {"signal": "vehicle.climate.target_celsius", "value": 24})
        self.assertEqual(effect, "write")
        self.assertEqual(arguments["value"], 24)
        self.assertEqual(tool["definition"]["implementation"]["method"], "vehicle.write")
        with self.assertRaises(AiosError) as caught:
            tools.prepare(app, "builtin.vehicle.write",
                          {"signal": "vehicle.state.speed_kph", "value": 1})
        self.assertEqual(caught.exception.code, "SCHEMA_MISMATCH")

        self.install("no-write", ["tool.read", "tool.invoke"])
        with self.assertRaises(AiosError) as caught:
            self.core.platform.tools.prepare(
                self.app("no-write"), "builtin.vehicle.write",
                {"signal": "vehicle.climate.target_celsius", "value": 24})
        self.assertEqual(caught.exception.code, "PERMISSION_DENIED")

    def test_workflow_registration_checks_builtin_references_now(self):
        self.install("flows", ["workflow.read", "workflow.register",
                               "workflow.execute", "tool.read"])
        good = {"nodes": [
            {"id": "fix", "kind": "tool",
             "params": {"tool_id": "builtin.gnss.get", "arguments": {}}},
            {"id": "route", "kind": "tool", "depends_on": ["fix"],
             "params": {"tool_id": "builtin.map.route", "arguments": {
                 "destination": {"latitude": 31.2304, "longitude": 121.4737}}}},
        ]}
        registered = self.call("flows", "workflow.register", {
            "name": "navigate", "version": "1.0.0", "definition": good})
        self.assertTrue(registered["id"])

        self.error("NOT_FOUND", lambda: self.call("flows", "workflow.register", {
            "name": "unknown", "version": "1.0.0",
            "definition": {"nodes": [{"id": "x", "kind": "tool",
                                      "params": {"tool_id": "builtin.nope"}}]}}))
        self.error("NOT_FOUND", lambda: self.call("flows", "workflow.register", {
            "name": "stream", "version": "1.0.0",
            "definition": {"nodes": [{"id": "x", "kind": "tool",
                                      "params": {"tool_id": "builtin.gnss.subscribe"}}]}}))
        self.error("NOT_FOUND", lambda: self.call("flows", "workflow.register", {
            "name": "compensation", "version": "1.0.0",
            "definition": {"nodes": [{
                "id": "x", "kind": "tool",
                "params": {"tool_id": "builtin.gnss.get"},
                "compensation": {"tool_id": "builtin.missing"}}]}}))


if __name__ == "__main__":
    unittest.main()
