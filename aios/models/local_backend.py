"""The local-inference protocol slot, and a dependency-free reference implementation.

An on-device engine (llama.cpp server, Qualcomm Genie, an ONNX runner) speaks HTTP today
only through the OpenAI-compatible adapter. What was missing is the *interface position*:
a place where a local engine can be declared as its own kind, so that "which engine runs
my model" is a platform choice instead of a base_url convention.

`InlineLocalBackend` is the reference implementation: deterministic, zero-dependency,
same protocol. It is what the test suite runs on, and what `kind: "local"` resolves to
until a real engine is wired in. Determinism matters more than fluency here - a backend
whose answers vary by run cannot back an idempotency test, and a development backend
that calls out to a network would make the "no network in unit tests" rule a lie.
"""
import hashlib
import json

from ..infra.errors import require, text

MAX_INPUT = 32768
# Embedding dimensionality. Fixed, because a vector index must be able to assume one
# width per embedding space; a real engine declares its own and the index rejects a mix.
DIMENSIONS = 64


def _local_text(prompt, revision):
    """A deterministic stand-in answer, keyed by content and revision.

    Not a simulation of quality: a development backend has to answer *something*
    bounded, without a network, in zero time, and identically every time - those
    four properties are what make a run's checkpoints, replays and evaluations
    testable against a "local" backend.
    """
    digest = hashlib.sha256((revision + ":" + prompt).encode("utf-8", "replace")).hexdigest()
    return "local(%s): %s" % (revision, digest[:32])


class InlineLocalBackend:
    """Deterministic local-generation reference backend."""
    name = "inline-local"
    capabilities = frozenset({"generation", "embedding"})

    def __init__(self, revision="local-1", resident_bytes=268435456):
        require(isinstance(revision, str) and revision, "INVALID_ARGUMENT", "revision required")
        self.revision = revision
        self.model = revision
        self.url = ""
        # Residency is declared, not measured: this build cannot introspect a real
        # engine's footprint, and a fake number would make the residency budget a
        # fantasy. 256 MiB is a plausible small-model footprint used for tests.
        self.resident_bytes = resident_bytes

    def output_limit(self, max_tokens=None):
        return max_tokens

    @staticmethod
    def _bounded(prompt):
        return text(prompt, "prompt", MAX_INPUT)

    def generate(self, prompt, max_tokens=None, timeout=60.0):
        self._bounded(prompt)
        return {"text": _local_text(prompt, self.revision), "finish_reason": "stop",
                "usage": {"completion_tokens": 0, "prompt_tokens": 0, "total_tokens": 0}}

    def generate_messages(self, messages, max_tokens=None, timeout=60.0):
        require(isinstance(messages, list) and messages, "INVALID_ARGUMENT", "messages required")
        prompt = " ".join(str(m.get("content", "")) for m in messages if isinstance(m, dict))
        self._bounded(prompt)
        return self.generate(prompt, max_tokens, timeout)

    def embed(self, value, timeout=60.0):
        value = self._bounded(value)
        vector = []
        seed = hashlib.sha256(value.encode("utf-8", "replace")).digest()
        while len(vector) < DIMENSIONS:
            seed = hashlib.sha256(seed).digest()
            vector.extend(b / 127.5 - 1.0 for b in seed[: max(0, DIMENSIONS - len(vector))])
        return {"vector": vector, "model": self.model}

    def stream_generate(self, messages, max_tokens, timeout, reasoning_effort=None,
                        include_usage=False):
        # Accepted for signature parity with the OpenAI adapter; this backend always
        # reports usage, so the option has nothing extra to add.
        output = self.generate_messages(messages, max_tokens, timeout)
        body = output["text"]
        for offset in range(0, len(body), 24):
            yield body[offset:offset + 24]
        # The consumer reads the reason off StopIteration; `for` would discard it.
        # Same shape as the openai stream: the generator's value carries the usage too.
        return {"finish_reason": output.get("finish_reason"), "usage": output.get("usage", {})}

    def agent_step(self, messages, tools, max_tokens=None, timeout=60.0, reasoning_effort=None):
        require(isinstance(messages, list) and messages, "INVALID_ARGUMENT", "messages required")
        prompt = " ".join(str(m.get("content", "")) for m in messages if isinstance(m, dict))
        self._bounded(prompt)
        return {"text": _local_text(prompt, self.revision), "finish_reason": "stop",
                "usage": {"completion_tokens": 0, "prompt_tokens": 0, "total_tokens": 0}}


def local_backend_from_profile_config(config):
    """Build the reference local backend from a profile config.

    Same shape `backend_from_profile_config` accepts for `openai`; `base_url` is
    deliberately meaningless here (the engine is in-process), and passing one is
    refused rather than ignored - a config that half-applies is how drift starts.
    """
    allowed = {"kind", "revision", "resident_bytes", "enabled", "capabilities", "max_output_tokens"}
    unknown = set(config) - allowed - {"kind"}
    require(not unknown, "INVALID_ARGUMENT", "unknown local profile keys: " + ",".join(sorted(unknown)))
    return InlineLocalBackend(revision=text(config.get("revision") or "local-1", "revision", 128),
                              resident_bytes=int(config.get("resident_bytes", 268435456)))
