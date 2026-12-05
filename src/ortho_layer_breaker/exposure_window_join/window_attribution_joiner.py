"""Half-open causal exposure-to-click joiner enforcing TRAP-23 and TRAP-42."""

from __future__ import annotations

from bisect import bisect_right
from typing import Iterable

from ortho_layer_breaker.core.exp_state_db import InvalidTrafficPayloadError
from ortho_layer_breaker.exposure_window_join.contracts import (
    ArmExposureAggregate,
    AttributedPair,
    ClickConversionEvent,
    ExposureEvent,
    JoinDiagnostics,
    JoinOutcome,
)


def is_in_half_open_attribution_window(
    expose_ts: int,
    event_ts: int,
    attr_window_sec: int,
) -> bool:
    """TRAP-23: Check strict half-open membership event_ts in [expose_ts, expose_ts + attr_window_sec)."""
    return expose_ts <= event_ts < (expose_ts + attr_window_sec)


def execute_causal_window_join(
    exposures: Iterable[ExposureEvent],
    events: Iterable[ClickConversionEvent],
    attr_window_sec: int = 1800,
    cutoff_ts: int | None = None,
) -> JoinOutcome:
    """Join clicks/conversions to last-touch exposures without boundary or future leakage.

    Enforces:
      - TRAP-23: Half-open window [expose_ts, expose_ts + attr_window_sec) so exact
        upper-boundary timestamps are excluded and never double-counted.
      - TRAP-42: Causal temporal ordering (event_ts >= expose_ts) and optional watermark
        enforcement (expose_ts < cutoff_ts and event_ts < cutoff_ts) preventing future leakage.
    """
    if attr_window_sec <= 0:
        raise InvalidTrafficPayloadError("attr_window_sec must be strictly positive")

    raw_exposures = list(exposures)
    raw_events = list(events)

    valid_exposures: list[ExposureEvent] = []
    rejected_future_exposures = 0
    for exp in raw_exposures:
        if cutoff_ts is not None and exp.expose_ts >= cutoff_ts:
            rejected_future_exposures += 1
            continue
        valid_exposures.append(exp)

    indexed: dict[tuple[str, str], list[ExposureEvent]] = {}
    for exp in valid_exposures:
        indexed.setdefault((exp.unit_id, exp.layer_id), []).append(exp)

    ts_index: dict[tuple[str, str], list[int]] = {}
    for key, exp_list in indexed.items():
        exp_list.sort(key=lambda item: (item.expose_ts, item.exposure_id))
        ts_index[key] = [item.expose_ts for item in exp_list]

    attributed: list[AttributedPair] = []
    rejected_future_events = 0
    rejected_pre_exposure = 0
    rejected_boundary_expired = 0
    unmatched_no_exposure = 0

    for evt in raw_events:
        if cutoff_ts is not None and evt.event_ts >= cutoff_ts:
            rejected_future_events += 1
            continue

        key = (evt.unit_id, evt.layer_id)
        candidates = indexed.get(key)
        if not candidates:
            unmatched_no_exposure += 1
            continue

        timestamps = ts_index[key]
        # Last exposure with expose_ts <= evt.event_ts
        pos = bisect_right(timestamps, evt.event_ts) - 1
        if pos < 0:
            # All exposures for this unit+layer occurred strictly after the click/conversion
            rejected_pre_exposure += 1
            continue

        chosen = candidates[pos]
        if not is_in_half_open_attribution_window(chosen.expose_ts, evt.event_ts, attr_window_sec):
            rejected_boundary_expired += 1
            continue

        attributed.append(
            AttributedPair(
                event_id=evt.event_id,
                exposure_id=chosen.exposure_id,
                unit_id=evt.unit_id,
                layer_id=evt.layer_id,
                arm_id=chosen.arm_id,
                expose_ts=chosen.expose_ts,
                event_ts=evt.event_ts,
                delay_seconds=evt.event_ts - chosen.expose_ts,
                event_type=evt.event_type,
                value=evt.value,
            )
        )

    aggregates = _build_arm_aggregates(valid_exposures, attributed)
    diagnostics = JoinDiagnostics(
        total_exposures=len(raw_exposures),
        valid_exposures=len(valid_exposures),
        total_events=len(raw_events),
        attributed_events=len(attributed),
        rejected_future_cutoff_exposures=rejected_future_exposures,
        rejected_future_cutoff_events=rejected_future_events,
        rejected_pre_exposure_leakage=rejected_pre_exposure,
        rejected_boundary_expired=rejected_boundary_expired,
        unmatched_no_exposure=unmatched_no_exposure,
    )
    return JoinOutcome(
        attributed_pairs=tuple(attributed),
        aggregates=tuple(aggregates),
        diagnostics=diagnostics,
    )


def _build_arm_aggregates(
    valid_exposures: list[ExposureEvent],
    attributed_pairs: list[AttributedPair],
) -> list[ArmExposureAggregate]:
    exp_counts: dict[tuple[str, str], int] = {}
    click_counts: dict[tuple[str, str], int] = {}
    conv_counts: dict[tuple[str, str], int] = {}
    value_sums: dict[tuple[str, str], float] = {}

    for exp in valid_exposures:
        key = (exp.layer_id, exp.arm_id)
        exp_counts[key] = exp_counts.get(key, 0) + 1

    for pair in attributed_pairs:
        key = (pair.layer_id, pair.arm_id)
        if pair.event_type == "conversion":
            conv_counts[key] = conv_counts.get(key, 0) + 1
        else:
            click_counts[key] = click_counts.get(key, 0) + 1
        value_sums[key] = value_sums.get(key, 0.0) + pair.value

    results: list[ArmExposureAggregate] = []
    for layer_id, arm_id in sorted(exp_counts):
        exposures = exp_counts[(layer_id, arm_id)]
        clicks = click_counts.get((layer_id, arm_id), 0)
        convs = conv_counts.get((layer_id, arm_id), 0)
        total_val = value_sums.get((layer_id, arm_id), 0.0)
        ctr = clicks / exposures if exposures > 0 else 0.0
        cvr = convs / exposures if exposures > 0 else 0.0
        results.append(
            ArmExposureAggregate(
                layer_id=layer_id,
                arm_id=arm_id,
                exposure_count=exposures,
                attributed_clicks=clicks,
                attributed_conversions=convs,
                attributed_value=total_val,
                ctr=ctr,
                cvr=cvr,
            )
        )
    return results
