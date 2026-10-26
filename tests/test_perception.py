"""The perception seam: one registry, one fallback, gates unchanged."""
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.infra.perception import Perception
from tests.test_core import ADMIN, manifest


class FakeAudio:
    name = "fake-audio"

    def __init__(self):
        self.calls = []

    def transcribe(self, content, mime):
        self.calls.append(("transcribe", content, mime))
        return {"text": "hello"}

    def synthesize(self, text):
        self.calls.append(("synthesize", text))
        return {"content_bytes": b"pcm"}


class FakeVision:
    name = "fake-vision"

    def __init__(self):
        self.calls = 0

    def analyze(self):
        self.calls += 1
        return {"objects": ["car"], "simulated": False}


class FakeMedia:
    name = "fake-media"

    def recognize(self):
        return {"text": "fallback", "simulated": True}

    def speak(self, text):
        return {"state": "simulated", "text": text, "audio_emitted": False}

    def analyze(self):
        return {"occupancy": {}, "simulated": True}


class PerceptionUnitTests(unittest.TestCase):
    def test_a_registered_adapter_wins_and_describe_names_it(self):
        vision = FakeVision()
        perception = Perception(media=FakeMedia())
        perception.register("vision", vision)
        self.assertIs(perception.engine("vision"), vision)
        self.assertIsNone(perception.engine("audio.input"))
        described = perception.describe()
        self.assertEqual(described["vision"], "fake-vision")
        self.assertEqual(described["audio.input"], "fake-media")

    def test_the_injected_audio_engine_is_the_default_for_both_audio_modalities(self):
        audio = FakeAudio()
        perception = Perception(audio=audio, media=FakeMedia())
        self.assertIs(perception.engine("audio.input"), audio)
        self.assertIs(perception.engine("audio.output"), audio)
        self.assertIsInstance(perception.fallback("vision"), FakeMedia)

    def test_unknown_modalities_and_incomplete_adapters_are_refused(self):
        perception = Perception(media=FakeMedia())
        with self.assertRaises(AiosError) as caught:
            perception.register("smell", FakeVision())
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")
        with self.assertRaises(AiosError) as caught:
            perception.register("vision", FakeAudio())
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("analyze", caught.exception.message)

    def test_an_audio_adapter_must_implement_both_directions(self):
        class TranscribeOnly:
            name = "asr-only"

            def transcribe(self, content, mime):
                return {"text": "x"}

        with self.assertRaises(AiosError) as caught:
            Perception(audio=TranscribeOnly(), media=FakeMedia())
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")


class PerceptionRoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.audio = FakeAudio()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN,
                         simulate_vehicle=True, audio=self.audio)
        m = manifest("com.example.perception")
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def call(self, method, **params):
        return self.core.dispatch(self.token, method, params)

    def test_a_registered_audio_engine_answers_without_the_simulator(self):
        lease = self.call("resource.acquire", resource="audio.input")["id"]
        result = self.call("audio.recognize", lease_id=lease,
                           content_base64="UklGRg==", mime="audio/wav")
        self.assertEqual(result["engine"], "fake-audio")
        self.assertEqual(result["text"], "hello")
        self.assertEqual(result["quality"], "valid")
        self.assertEqual(self.audio.calls[0][0], "transcribe")

    def test_a_registered_audio_output_adapter_synthesizes(self):
        lease = self.call("resource.acquire", resource="audio.output")["id"]
        result = self.call("audio.speak", lease_id=lease, text="hello")
        self.assertEqual(result["state"], "synthesized")
        self.assertEqual(result["engine"], "fake-audio")
        self.assertTrue(result["audio_emitted"])
        self.assertEqual(self.audio.calls[0], ("synthesize", "hello"))

    def test_a_registered_vision_adapter_overrides_the_simulator(self):
        vision = FakeVision()
        self.core.perception.register("vision", vision)
        lease = self.call("resource.acquire", resource="camera.semantic")["id"]
        result = self.call("camera.analyze", lease_id=lease)
        self.assertEqual(result, {"objects": ["car"], "simulated": False})
        self.assertEqual(vision.calls, 1)

    def test_the_gate_still_runs_before_the_registered_adapter(self):
        vision = FakeVision()
        self.core.perception.register("vision", vision)
        with self.assertRaises(AiosError) as caught:
            self.call("camera.analyze", lease_id="missing")
        self.assertEqual(caught.exception.code, "LEASE_INVALID")
        self.assertEqual(vision.calls, 0)


class PerceptionFallbackTests(unittest.TestCase):
    """With no engine injected, the simulator answers and says so."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        m = manifest("com.example.perception.fallback")
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def call(self, method, **params):
        return self.core.dispatch(self.token, method, params)

    def test_audio_falls_back_to_the_simulated_device(self):
        lease = self.call("resource.acquire", resource="audio.input")["id"]
        result = self.call("audio.recognize", lease_id=lease)
        self.assertTrue(result["simulated"])
        self.assertEqual(result["text"], "")
        self.assertEqual(self.core.perception.describe()["audio.input"], "simulator")

    def test_vision_falls_back_to_the_simulated_device(self):
        lease = self.call("resource.acquire", resource="camera.semantic")["id"]
        result = self.call("camera.analyze", lease_id=lease)
        self.assertTrue(result["simulated"])


if __name__ == "__main__":
    unittest.main()
