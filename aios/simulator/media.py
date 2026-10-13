"""The simulated microphone and camera.

Same shape as `vehicle.py`: a device that answers, and says so on every answer. Nothing
here is a policy decision. What an application must hold to read the microphone, and which
resource lease must be admitted before it is read at all, are decided in
`control/router/sensing.py`; this only supplies the reading.

The device holds the state rather than the Core, because the state belongs to the thing
being simulated. `simulator.media.set` writes it and `SensingRouter` reads it, and neither
of them has to know that the other exists.
"""
from ..infra.errors import require

__all__ = ["SimulatedMedia"]

# The seats the camera reports on. A key outside this set is a malformed occupancy, not a
# new seat, so the vocabulary is fixed here rather than taken from whatever arrives.
SEATS = {"driver", "front_passenger", "rear_left", "rear_right"}


class SimulatedMedia:
    """What the microphone and camera are pretending to have heard and seen."""

    name = "simulator"

    def __init__(self):
        # Start empty: a fresh platform has heard nothing until an operator (or a simulator
        # client) sets a sample via `simulator.media.set`. Seeding an utterance here would
        # put demo content into the control plane.
        self.transcript = ""
        self.occupancy = {"driver": True, "front_passenger": False}

    def set(self, transcript, occupancy):
        """Install a new sample. Both fields are optional and keep their current value."""
        require(occupancy is not None and isinstance(occupancy, dict)
                and set(occupancy) <= SEATS
                and all(type(v) is bool for v in occupancy.values()),
                "INVALID_ARGUMENT", "invalid occupancy")
        if transcript is not None:
            self.transcript = transcript
        self.occupancy = dict(occupancy)
        return {"updated": True, "simulated": True}

    def recognize(self):
        return {"text": self.transcript, "seat": "driver", "simulated": True}

    def speak(self, utterance):
        # No audio is produced. Reporting the text back is what lets a caller verify the
        # round trip without a speaker being present.
        return {"state": "simulated", "text": utterance, "audio_emitted": False}

    def analyze(self):
        return {"occupancy": dict(self.occupancy), "simulated": True}