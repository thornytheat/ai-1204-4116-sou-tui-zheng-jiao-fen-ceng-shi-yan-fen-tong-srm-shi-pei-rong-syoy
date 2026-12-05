"""Service interface for causal exposure-to-click/conversion attribution joining."""

from __future__ import annotations

from typing import Any, Iterable

from ortho_layer_breaker.exposure_window_join.contracts import (
    ArmExposureAggregate,
    ClickConversionEvent,
    ExposureEvent,
    JoinOutcome,
)
from ortho_layer_breaker.exposure_window_join.window_attribution_joiner import (
    execute_causal_window_join,
)


class ExposureWindowJoinService:
    """Joins experiment exposures with downstream clicks/conversions without temporal leakage."""

    def join_events(
        self,
        exposures: Iterable[ExposureEvent],
        events: Iterable[ClickConversionEvent],
        attr_window_sec: int = 1800,
        cutoff_ts: int | None = None,
    ) -> JoinOutcome:
        """Run half-open causal attribution join and return pairs, aggregates, and diagnostics."""
        return execute_causal_window_join(
            exposures=exposures,
            events=events,
            attr_window_sec=attr_window_sec,
            cutoff_ts=cutoff_ts,
        )

    def join_from_dicts(
        self,
        raw_exposures: Iterable[dict[str, Any]],
        raw_events: Iterable[dict[str, Any]],
        attr_window_sec: int = 1800,
        cutoff_ts: int | None = None,
    ) -> JoinOutcome:
        """Parse raw exposure/event JSON dictionaries and execute causal attribution join."""
        exposures = [ExposureEvent.from_dict(item) for item in raw_exposures]
        events = [ClickConversionEvent.from_dict(item) for item in raw_events]
        return self.join_events(
            exposures=exposures,
            events=events,
            attr_window_sec=attr_window_sec,
            cutoff_ts=cutoff_ts,
        )

    def aggregates_for_layer(
        self,
        outcome: JoinOutcome,
        layer_id: str,
    ) -> list[ArmExposureAggregate]:
        """Filter attribution aggregates for a specific orthogonal experiment layer."""
        return [agg for agg in outcome.aggregates if agg.layer_id == layer_id]

    def observed_counts_by_layer(self, outcome: JoinOutcome) -> dict[str, dict[str, int]]:
        """Extract {layer_id: {arm_id: exposure_count}} suitable for downstream SRM evaluation."""
        mapping: dict[str, dict[str, int]] = {}
        for agg in outcome.aggregates:
            mapping.setdefault(agg.layer_id, {})[agg.arm_id] = agg.exposure_count
        return mapping

    def detect_leakage_anomalies(self, outcome: JoinOutcome) -> dict[str, Any]:
        """Summarize temporal leakage and boundary expiry rejections from a join outcome."""
        diag = outcome.diagnostics
        if diag is None:
            return {"has_anomalies": False, "rejected_total": 0}
        rejected_total = (
            diag.rejected_future_cutoff_exposures
            + diag.rejected_future_cutoff_events
            + diag.rejected_pre_exposure_leakage
            + diag.rejected_boundary_expired
        )
        return {
            "has_anomalies": rejected_total > 0,
            "rejected_total": rejected_total,
            "pre_exposure_leakage": diag.rejected_pre_exposure_leakage,
            "future_cutoff_exposures": diag.rejected_future_cutoff_exposures,
            "future_cutoff_events": diag.rejected_future_cutoff_events,
            "boundary_expired": diag.rejected_boundary_expired,
        }
