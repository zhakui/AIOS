"""Hardware provider configuration: what this platform is allowed to open.

The configuration is a contract with the operator, not a hint. It names one provider per
component, the transport it may use, and the deadline a call gets. Unknown fields and
unknown components are refused rather than ignored, because a typo in a provider name
would otherwise fall through to "unavailable" at runtime - the same symptom as a broken
device, but discovered by a driver instead of by the installer.

Simulation is opt-in twice: the component must say `simulated` (or name the simulator),
and the file must set `fallback.allow_simulator`. A production profile that forgets the
second half still refuses to start a fake device.
"""
import json
import os
from pathlib import Path

from ..infra.errors import require, text
from ..infra.hardware import COMPONENTS

PROTOCOL = 1
OSES = ("linux", "android", "qnx", "macos", "windows")
ARCHES = ("x86_64", "aarch64", "armv7", "arm64", "riscv64")
MAX_CONFIG_BYTES = 65536
MAX_OPTIONS_BYTES = 16384
DEFAULT_TIMEOUT_MS = 5000
ENVIRONMENT_VARIABLE = "AIOS_HARDWARE_CONFIG"

_TOP_FIELDS = {"protocol", "profile", "os", "arch", "components", "fallback"}
_COMPONENT_FIELDS = {"provider", "transport", "timeout_ms", "simulated", "options",
                     "endpoint", "device"}
_FALLBACK_FIELDS = {"allow_simulator"}


def _options(value):
    require(isinstance(value, dict), "INVALID_ARGUMENT", "provider options must be an object")
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError):
        require(False, "INVALID_ARGUMENT", "provider options must be valid UTF-8 JSON")
    require(len(encoded) <= MAX_OPTIONS_BYTES, "QUOTA_EXCEEDED",
            "provider options exceed the inline budget")
    return value


def validate_config(value):
    """Normalize a hardware profile, rejecting anything the runtime could not honour."""
    require(isinstance(value, dict), "INVALID_ARGUMENT", "hardware config must be an object")
    require(set(value) <= _TOP_FIELDS, "UNSUPPORTED_FIELD",
            "unsupported hardware config fields: %s"
            % sorted(set(value) - _TOP_FIELDS))
    require(value.get("protocol") == PROTOCOL, "PROTOCOL_MISMATCH",
            "hardware config protocol must be %d" % PROTOCOL)
    profile = text(value.get("profile", "default"), "profile", 128)
    os_name = value.get("os")
    require(os_name in OSES, "INVALID_ARGUMENT",
            "hardware config os must be one of " + ", ".join(OSES))
    arch = value.get("arch")
    if arch is not None:
        require(arch in ARCHES, "INVALID_ARGUMENT",
                "hardware config arch must be one of " + ", ".join(ARCHES))
    fallback = value.get("fallback", {})
    require(isinstance(fallback, dict) and set(fallback) <= _FALLBACK_FIELDS,
            "UNSUPPORTED_FIELD", "invalid hardware fallback settings")
    allow_simulator = fallback.get("allow_simulator", False)
    require(type(allow_simulator) is bool, "INVALID_ARGUMENT",
            "fallback.allow_simulator must be boolean")
    components = value.get("components", {})
    require(isinstance(components, dict), "INVALID_ARGUMENT",
            "hardware components must be an object")
    require(set(components) <= set(COMPONENTS), "INVALID_ARGUMENT",
            "unknown hardware component: %s" % sorted(set(components) - set(COMPONENTS)))
    normalized = {}
    for component, spec in components.items():
        require(isinstance(spec, dict), "INVALID_ARGUMENT",
                "component %s must be an object" % component)
        require(set(spec) <= _COMPONENT_FIELDS, "UNSUPPORTED_FIELD",
                "unsupported %s fields: %s"
                % (component, sorted(set(spec) - _COMPONENT_FIELDS)))
        provider = text(spec.get("provider"), "provider", 128)
        # A provider literally named "simulator" cannot opt out of the marker; otherwise
        # a config could hide a fake behind `simulated: false`.
        simulated = provider == "simulator" or spec.get("simulated", False)
        require(type(simulated) is bool, "INVALID_ARGUMENT",
                "component simulated must be boolean")
        require(not simulated or allow_simulator, "INVALID_ARGUMENT",
                "component %s selects a simulator without fallback.allow_simulator"
                % component)
        entry = {"provider": provider, "timeout_ms": spec.get("timeout_ms",
                                                             DEFAULT_TIMEOUT_MS),
                 "simulated": simulated}
        require(type(entry["timeout_ms"]) is int and
                100 <= entry["timeout_ms"] <= 60000, "INVALID_ARGUMENT",
                "component timeout_ms must be 100..60000")
        for optional in ("transport", "endpoint", "device"):
            if optional in spec:
                entry[optional] = text(spec[optional], optional, 512)
        if "options" in spec:
            entry["options"] = _options(spec["options"])
        normalized[component] = entry
    return {"protocol": PROTOCOL, "profile": profile, "os": os_name,
            "arch": arch, "components": normalized,
            "fallback": {"allow_simulator": allow_simulator}}


def load_config(path):
    """Read one hardware profile from disk. The file is small by contract."""
    path = Path(path)
    require(path.is_file(), "INVALID_ARGUMENT", "hardware config is not a file")
    require(path.stat().st_size <= MAX_CONFIG_BYTES, "QUOTA_EXCEEDED",
            "hardware config exceeds %d bytes" % MAX_CONFIG_BYTES)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        require(False, "INVALID_ARGUMENT",
                "hardware config is not readable JSON: " + type(error).__name__)
    return validate_config(value)


def config_from_environment(environ=None):
    """The profile named by AIOS_HARDWARE_CONFIG, or None when the variable is unset."""
    environ = os.environ if environ is None else environ
    path = environ.get(ENVIRONMENT_VARIABLE)
    return None if not path else load_config(path)


__all__ = ["ARCHES", "DEFAULT_TIMEOUT_MS", "ENVIRONMENT_VARIABLE", "MAX_CONFIG_BYTES",
           "OSES", "PROTOCOL", "config_from_environment", "load_config",
           "validate_config"]
