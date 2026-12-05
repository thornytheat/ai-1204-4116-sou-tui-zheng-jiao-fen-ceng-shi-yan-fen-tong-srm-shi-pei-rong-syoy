"""Core persistence and domain error primitives for ortho_layer_breaker."""

from ortho_layer_breaker.core.exp_state_db import (
    CircuitBreakerStateError,
    ExpStateDatabase,
    InvalidTrafficPayloadError,
    LayerNotFoundError,
    OrthoLayerError,
    ScheduleOverlapConflictError,
    StaleVersionConflictError,
    TargetingLeakageError,
    canonical_json_digest,
    read_json_file,
    write_atomic_json,
)

__all__ = [
    "CircuitBreakerStateError",
    "ExpStateDatabase",
    "InvalidTrafficPayloadError",
    "LayerNotFoundError",
    "OrthoLayerError",
    "ScheduleOverlapConflictError",
    "StaleVersionConflictError",
    "TargetingLeakageError",
    "canonical_json_digest",
    "read_json_file",
    "write_atomic_json",
]
