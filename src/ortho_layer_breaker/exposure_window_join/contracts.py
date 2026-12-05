"""Contracts for exposure-to-click/conversion causal attribution joining."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ExposureEvent:
    """Logged experiment exposure event for a unit on an orthogonal layer."""

    exposure_id: str
    unit_id: str
    layer_id: str
    arm_id: str
    expose_ts: int
    config_version: int = 1

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ExposureEvent":
        return cls(
            exposure_id=str(raw["exposure_id"]),
            unit_id=str(raw["unit_id"]),
            layer_id=str(raw["layer_id"]),
            arm_id=str(raw["arm_id"]),
            expose_ts=int(raw["expose_ts"]),
            config_version=int(raw.get("config_version", 1)),
        )


@dataclass(frozen=True)
class ClickConversionEvent:
    """Downstream click or conversion event subject to causal window attribution."""

    event_id: str
    unit_id: str
    layer_id: str
    event_ts: int
    event_type: str = "click"
    value: float = 1.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ClickConversionEvent":
        return cls(
            event_id=str(raw["event_id"]),
            unit_id=str(raw["unit_id"]),
            layer_id=str(raw["layer_id"]),
            event_ts=int(raw["event_ts"]),
            event_type=str(raw.get("event_type", "click")),
            value=float(raw.get("value", 1.0)),
        )


@dataclass(frozen=True)
class AttributedPair:
    """Causally valid exposure-to-event attribution match."""

    event_id: str
    exposure_id: str
    unit_id: str
    layer_id: str
    arm_id: str
    expose_ts: int
    event_ts: int
    delay_seconds: int
    event_type: str
    value: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "exposure_id": self.exposure_id,
            "unit_id": self.unit_id,
            "layer_id": self.layer_id,
            "arm_id": self.arm_id,
            "expose_ts": self.expose_ts,
            "event_ts": self.event_ts,
            "delay_seconds": self.delay_seconds,
            "event_type": self.event_type,
            "value": self.value,
        }


@dataclass(frozen=True)
class JoinDiagnostics:
    """Detailed counters explaining every rejected or unattributed event."""

    total_exposures: int
    valid_exposures: int
    total_events: int
    attributed_events: int
    rejected_future_cutoff_exposures: int
    rejected_future_cutoff_events: int
    rejected_pre_exposure_leakage: int
    rejected_boundary_expired: int
    unmatched_no_exposure: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_exposures": self.total_exposures,
            "valid_exposures": self.valid_exposures,
            "total_events": self.total_events,
            "attributed_events": self.attributed_events,
            "rejected_future_cutoff_exposures": self.rejected_future_cutoff_exposures,
            "rejected_future_cutoff_events": self.rejected_future_cutoff_events,
            "rejected_pre_exposure_leakage": self.rejected_pre_exposure_leakage,
            "rejected_boundary_expired": self.rejected_boundary_expired,
            "unmatched_no_exposure": self.unmatched_no_exposure,
        }


@dataclass(frozen=True)
class ArmExposureAggregate:
    """Per-layer per-arm aggregated exposure and attributed conversion metrics."""

    layer_id: str
    arm_id: str
    exposure_count: int
    attributed_clicks: int
    attributed_conversions: int
    attributed_value: float
    ctr: float
    cvr: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "arm_id": self.arm_id,
            "exposure_count": self.exposure_count,
            "attributed_clicks": self.attributed_clicks,
            "attributed_conversions": self.attributed_conversions,
            "attributed_value": round(self.attributed_value, 4),
            "ctr": round(self.ctr, 6),
            "cvr": round(self.cvr, 6),
        }


@dataclass(frozen=True)
class JoinOutcome:
    """Complete attribution join output with pairs, aggregates, and diagnostics."""

    attributed_pairs: tuple[AttributedPair, ...] = field(default_factory=tuple)
    aggregates: tuple[ArmExposureAggregate, ...] = field(default_factory=tuple)
    diagnostics: JoinDiagnostics | None = None
