"""The hardware abstraction layer: provider selection, health and deadlines.

`hal` depends only on `infra`. It implements the contracts in `infra/hardware` and is
constructed by `control`; the simulator lives above it and is injected, so the dependency
never points from HAL back to a fake.
"""
from .config import (ARCHES, DEFAULT_TIMEOUT_MS, ENVIRONMENT_VARIABLE, OSES, PROTOCOL,
                     config_from_environment, load_config, validate_config)
from .health import CLOSED, HALF_OPEN, OPEN, CircuitBreaker
from .manager import HardwareManager
from .protocol import (ExternalProviderClient, MAX_CONTROL_FRAME, PROTOCOL_VERSION,
                       scrubbed_environment)
from .registry import ProviderRegistration, ProviderRegistry

__all__ = ["ARCHES", "CLOSED", "CircuitBreaker", "DEFAULT_TIMEOUT_MS",
           "ENVIRONMENT_VARIABLE", "ExternalProviderClient", "HALF_OPEN",
           "HardwareManager", "MAX_CONTROL_FRAME", "OPEN", "OSES", "PROTOCOL",
           "PROTOCOL_VERSION", "ProviderRegistration", "ProviderRegistry",
           "config_from_environment", "load_config", "scrubbed_environment",
           "validate_config"]
