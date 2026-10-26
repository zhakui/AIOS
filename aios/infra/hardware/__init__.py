"""The hardware component contracts: types, protocols, capabilities and error codes.

This package is the contract half of the hardware boundary. It holds no provider state and
no OS code: `control` reads it to authorize and admit, `hal` implements it, and the
simulator is one reference implementation. Keeping it under `infra` preserves the import
direction that `infra/vehicle.py` established: both sides point down, never at each other.
"""
from .capabilities import COMPONENTS, OPERATIONS, describe, validate_operations
from .contracts import (AudioIo, Camera, Gnss, MapProvider, MotionSensor, NetworkLink,
                        VehicleBus)
from .errors import (COMPONENT_UNAVAILABLE, ERROR_CODES, PROVIDER_FAILED, PROVIDER_TIMEOUT,
                     PROTOCOL_MISMATCH, RATE_LIMITED, STALE_DATA, STREAM_CLOSED,
                     STREAM_OVERFLOW)
from .types import QUALITIES, media_ref, reading, validate_media_ref, validate_reading

__all__ = [
    "AudioIo", "Camera", "COMPONENTS", "COMPONENT_UNAVAILABLE", "ERROR_CODES", "Gnss",
    "MapProvider", "MotionSensor", "NetworkLink", "OPERATIONS", "PROVIDER_FAILED",
    "PROVIDER_TIMEOUT", "PROTOCOL_MISMATCH", "QUALITIES", "RATE_LIMITED", "STALE_DATA",
    "STREAM_CLOSED", "STREAM_OVERFLOW", "VehicleBus", "describe", "media_ref", "reading",
    "validate_media_ref", "validate_operations", "validate_reading",
]
