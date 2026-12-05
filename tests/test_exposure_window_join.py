"""Unit tests for M4 exposure_window_join (including TRAP-23 and TRAP-42)."""

from __future__ import annotations

import unittest

from ortho_layer_breaker.core.exp_state_db import InvalidTrafficPayloadError
from ortho_layer_breaker.exposure_window_join.contracts import (
    ClickConversionEvent,
    ExposureEvent,
)
from ortho_layer_breaker.exposure_window_join.service import ExposureWindowJoinService


class TestExposureWindowJoin(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ExposureWindowJoinService()

    def test_trap_23_half_open_window_exact_boundaries(self) -> None:
        """TRAP-23: [expose_ts, expose_ts + attr_win) includes start and excludes exact end."""
        exposures = [ExposureEvent("exp_1", "u1", "recall_layer", "treat", expose_ts=1000)]
        events = [
            ClickConversionEvent("clk_start", "u1", "recall_layer", event_ts=1000, event_type="click"),
            ClickConversionEvent("clk_last_valid", "u1", "recall_layer", event_ts=1599, event_type="click"),
            ClickConversionEvent("clk_exact_end", "u1", "recall_layer", event_ts=1600, event_type="click"),
        ]
        outcome = self.service.join_events(exposures, events, attr_window_sec=600)
        attributed_ids = {pair.event_id for pair in outcome.attributed_pairs}
        self.assertEqual(attributed_ids, {"clk_start", "clk_last_valid"})
        self.assertEqual(outcome.diagnostics.rejected_boundary_expired, 1)

    def test_trap_42_rejects_pre_exposure_and_future_cutoff_leakage(self) -> None:
        """TRAP-42: Rejects retroactive clicks before exposure and events past cutoff_ts."""
        exposures = [
            ExposureEvent("exp_ok", "u1", "rank_layer", "treat", expose_ts=2000),
            ExposureEvent("exp_future", "u2", "rank_layer", "ctrl", expose_ts=3000),
        ]
        events = [
            ClickConversionEvent("clk_before_exp", "u1", "rank_layer", event_ts=1999, event_type="click"),
            ClickConversionEvent("clk_valid", "u1", "rank_layer", event_ts=2100, event_type="click"),
            ClickConversionEvent("conv_after_cutoff", "u1", "rank_layer", event_ts=2500, event_type="conversion"),
        ]
        outcome = self.service.join_events(exposures, events, attr_window_sec=1000, cutoff_ts=2500)
        self.assertEqual([p.event_id for p in outcome.attributed_pairs], ["clk_valid"])
        self.assertEqual(outcome.diagnostics.rejected_pre_exposure_leakage, 1)
        self.assertEqual(outcome.diagnostics.rejected_future_cutoff_exposures, 1)
        self.assertEqual(outcome.diagnostics.rejected_future_cutoff_events, 1)

    def test_last_touch_causal_attribution_across_multiple_exposures(self) -> None:
        exposures = [
            ExposureEvent("exp_early", "u1", "recall_layer", "ctrl", expose_ts=1000),
            ExposureEvent("exp_late", "u1", "recall_layer", "treat", expose_ts=1200),
        ]
        events = [
            ClickConversionEvent("clk_between", "u1", "recall_layer", event_ts=1150, event_type="click"),
            ClickConversionEvent("clk_after_late", "u1", "recall_layer", event_ts=1300, event_type="click"),
        ]
        outcome = self.service.join_events(exposures, events, attr_window_sec=600)
        by_event = {p.event_id: p for p in outcome.attributed_pairs}
        self.assertEqual(by_event["clk_between"].exposure_id, "exp_early")
        self.assertEqual(by_event["clk_between"].arm_id, "ctrl")
        self.assertEqual(by_event["clk_after_late"].exposure_id, "exp_late")
        self.assertEqual(by_event["clk_after_late"].arm_id, "treat")

    def test_layer_isolation_prevents_cross_layer_attribution(self) -> None:
        exposures = [ExposureEvent("exp_r", "u1", "recall_layer", "treat", expose_ts=1000)]
        events = [ClickConversionEvent("clk_rank", "u1", "rank_layer", event_ts=1050, event_type="click")]
        outcome = self.service.join_events(exposures, events, attr_window_sec=600)
        self.assertEqual(len(outcome.attributed_pairs), 0)
        self.assertEqual(outcome.diagnostics.unmatched_no_exposure, 1)

    def test_arm_aggregates_and_observed_counts_extraction(self) -> None:
        exposures = [
            ExposureEvent("e1", "u1", "recall_layer", "ctrl", expose_ts=1000),
            ExposureEvent("e2", "u2", "recall_layer", "ctrl", expose_ts=1010),
            ExposureEvent("e3", "u3", "recall_layer", "treat", expose_ts=1020),
        ]
        events = [
            ClickConversionEvent("c1", "u1", "recall_layer", event_ts=1050, event_type="click", value=1.0),
            ClickConversionEvent("v1", "u3", "recall_layer", event_ts=1060, event_type="conversion", value=88.0),
        ]
        outcome = self.service.join_events(exposures, events, attr_window_sec=300)
        observed = self.service.observed_counts_by_layer(outcome)
        self.assertEqual(observed["recall_layer"], {"ctrl": 2, "treat": 1})
        aggs = {a.arm_id: a for a in self.service.aggregates_for_layer(outcome, "recall_layer")}
        self.assertAlmostEqual(aggs["ctrl"].ctr, 0.5)
        self.assertAlmostEqual(aggs["treat"].cvr, 1.0)
        self.assertAlmostEqual(aggs["treat"].attributed_value, 88.0)

    def test_non_positive_window_rejected_and_anomaly_summary(self) -> None:
        with self.assertRaises(InvalidTrafficPayloadError):
            self.service.join_events([], [], attr_window_sec=0)
        outcome = self.service.join_events(
            [ExposureEvent("e1", "u1", "recall_layer", "ctrl", expose_ts=1000)],
            [ClickConversionEvent("c1", "u1", "recall_layer", event_ts=900)],
            attr_window_sec=300,
        )
        anomalies = self.service.detect_leakage_anomalies(outcome)
        self.assertTrue(anomalies["has_anomalies"])
        self.assertEqual(anomalies["pre_exposure_leakage"], 1)


if __name__ == "__main__":
    unittest.main()
