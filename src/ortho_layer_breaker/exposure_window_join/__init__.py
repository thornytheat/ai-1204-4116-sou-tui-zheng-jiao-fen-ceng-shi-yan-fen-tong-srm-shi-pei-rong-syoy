"""Public facade for causal half-open exposure-to-click attribution joining."""

from ortho_layer_breaker.exposure_window_join.contracts import (
    ArmExposureAggregate,
    AttributedPair,
    ClickConversionEvent,
    ExposureEvent,
    JoinDiagnostics,
    JoinOutcome,
)
from ortho_layer_breaker.exposure_window_join.service import ExposureWindowJoinService

__all__ = [
    "ArmExposureAggregate",
    "AttributedPair",
    "ClickConversionEvent",
    "ExposureEvent",
    "ExposureWindowJoinService",
    "JoinDiagnostics",
    "JoinOutcome",
]
