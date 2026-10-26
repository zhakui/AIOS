"""The hardware contract table must be projectable onto every surface without drift."""
import unittest

from aios.infra.errors import AiosError
from aios.infra.hardware import (AudioIo, Camera, COMPONENTS, Gnss, MapProvider,
                                 MotionSensor, NetworkLink, OPERATIONS, QUALITIES,
                                 VehicleBus, describe, media_ref, reading,
                                 validate_media_ref, validate_operations, validate_reading)
from aios.infra.hardware.types import MAX_DATA_BYTES, MAX_DATA_DEPTH, MAX_MEDIA_BYTES
from aios.infra.manifest import PERMISSIONS, RESOURCES, permission_name

def _nested(depth):
    value = {}
    for _ in range(depth):
        value = {"child": value}
    return value


PROTOCOLS = {"vehicle": VehicleBus, "camera": Camera, "audio": AudioIo, "gnss": Gnss,
             "map": MapProvider, "motion": MotionSensor, "network": NetworkLink}
METHODS = {
    "vehicle": {"read", "write", "subscribe", "unsubscribe", "submit_climate", "command",
                "confirm"},
    "camera": {"capture", "analyze", "open_stream", "read_frame", "close_stream"},
    "audio": {"open_player", "play", "pause", "stop", "seek", "set_volume",
              "close_player", "open_recorder", "read_chunk", "close_recorder",
              "write_player", "capture", "play_media", "transcribe", "synthesize"},
    "gnss": {"get_fix", "subscribe", "unsubscribe", "read_subscription"},
    "map": {"route", "search", "geocode", "reverse_geocode"},
    "motion": {"snapshot", "subscribe", "unsubscribe", "read_subscription"},
    "network": {"status", "subscribe", "unsubscribe", "read_subscription"},
}


class CapabilityTableTests(unittest.TestCase):
    def test_the_whole_table_validates(self):
        self.assertIs(validate_operations(), OPERATIONS)

    def test_every_component_has_a_protocol_and_bounded_agent_operations(self):
        self.assertEqual(set(PROTOCOLS), set(COMPONENTS))
        for component, protocol in PROTOCOLS.items():
            with self.subTest(component=component):
                for method in METHODS[component]:
                    self.assertTrue(hasattr(protocol, method), method)
                usable = [spec for spec in OPERATIONS.values()
                          if spec["component"] == component and spec["bounded"]
                          and spec["agent"] and spec["workflow"]]
                self.assertTrue(usable, component)

    def test_streaming_is_app_only(self):
        streaming = {name: spec for name, spec in OPERATIONS.items() if spec["stream"]}
        self.assertTrue(streaming)
        for name, spec in streaming.items():
            with self.subTest(operation=name):
                self.assertFalse(spec["bounded"], name)
                self.assertFalse(spec["agent"], name)
                self.assertFalse(spec["workflow"], name)

    def test_every_nonempty_permission_is_grantable(self):
        for name, spec in OPERATIONS.items():
            for permission in spec["permission"]:
                with self.subTest(operation=name, permission=permission):
                    self.assertTrue(permission_name(permission))
                    self.assertIn(permission, PERMISSIONS)

    def test_every_lease_is_declared(self):
        for name, spec in OPERATIONS.items():
            if spec["lease"] is not None:
                with self.subTest(operation=name):
                    self.assertIn(spec["lease"], RESOURCES)

    def test_vehicle_permissions_are_signal_scoped(self):
        # The vehicle table resolves grants per signal; a static tuple would either be
        # too broad or duplicate `SIGNAL_PERMISSIONS` and drift from it.
        for name in ("vehicle.read", "vehicle.write", "vehicle.subscribe",
                     "vehicle.unsubscribe"):
            self.assertEqual(OPERATIONS[name]["permission"], ())

    def test_describe_can_narrow_to_one_component(self):
        table = describe("gnss")
        self.assertEqual({spec["component"] for spec in table.values()}, {"gnss"})
        self.assertIn("gnss.get", table)
        self.assertNotIn("motion.snapshot", table)


class ReadingTests(unittest.TestCase):
    def test_a_reading_round_trips_with_optional_fields(self):
        value = reading("gnss", "android_gnss", {"fix": "3d", "lat": 31.2},
                        timestamp_ms=1760000000000, quality="valid", simulated=False,
                        monotonic_ms=12, sequence=7, source="nmea")
        self.assertIs(validate_reading(value), value)
        self.assertEqual(value["component"], "gnss")
        self.assertEqual(value["sequence"], 7)
        self.assertEqual(value["source"], "nmea")

    def test_a_reading_rejects_shape_that_a_consumer_cannot_interpret(self):
        base = {"component": "gnss", "provider": "sink", "timestamp_ms": 1,
                "quality": "valid", "simulated": False, "data": {}}
        cases = [
            {**base, "component": "radar"},
            {**base, "quality": "perfect"},
            {**base, "simulated": 0},
            {**base, "timestamp_ms": "now"},
            {**base, "data": []},
            {**base, "extra": True},
            {k: v for k, v in base.items() if k != "provider"},
            {**base, "monotonic_ms": -1},
            {**base, "sequence": -1},
            {**base, "source": ""},
            {**base, "data": {"raw": b"bytes"}},
            {**base, "data": {"value": float("nan")}},
            {**base, "data": {"value": float("inf")}},
            {**base, "data": {1: "non-string key"}},
            {**base, "data": {"bad": "\ud800"}},
            {**base, "data": {"deep": _nested(MAX_DATA_DEPTH + 1)}},
        ]
        for value in cases:
            with self.subTest(value=value):
                with self.assertRaises(AiosError):
                    validate_reading(value)

    def test_large_inline_data_is_refused(self):
        with self.assertRaises(AiosError) as caught:
            reading("camera", "sink", {"frame": "x" * (MAX_DATA_BYTES + 1)}, 1)
        self.assertEqual(caught.exception.code, "QUOTA_EXCEEDED")

    def test_qualities_are_the_declared_vocabulary(self):
        for quality in QUALITIES:
            value = reading("motion", "sink", {}, 1, quality=quality)
            self.assertEqual(value["quality"], quality)


class MediaRefTests(unittest.TestCase):
    def test_a_media_reference_carries_metadata_not_content(self):
        value = media_ref("blob-1", "image/jpeg", 2048, width=640, height=480,
                          duration_ms=0, sha256="a" * 64)
        self.assertIs(validate_media_ref(value), value)

    def test_invalid_media_references_are_refused(self):
        cases = [
            {"blob_id": "", "mime": "image/jpeg", "bytes": 1},
            {"blob_id": "b", "mime": "", "bytes": 1},
            {"blob_id": "b", "mime": "image/jpeg", "bytes": -1},
            {"blob_id": "b", "mime": "image/jpeg", "bytes": MAX_MEDIA_BYTES + 1},
            {"blob_id": "b", "mime": "image/jpeg", "bytes": 1, "width": -1},
            {"blob_id": "b", "mime": "image/jpeg", "bytes": 1, "sha256": "nope"},
            {"blob_id": "b", "mime": "image/jpeg", "bytes": 1, "content": b"raw"},
        ]
        for value in cases:
            with self.subTest(value=value):
                with self.assertRaises(AiosError):
                    validate_media_ref(value)


if __name__ == "__main__":
    unittest.main()
