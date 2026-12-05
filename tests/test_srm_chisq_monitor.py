"""Unit tests for M5 srm_chisq_monitor (including TRAP-43)."""

from __future__ import annotations

import math
import unittest

from ortho_layer_breaker.exposure_window_join.contracts import ArmExposureAggregate
from ortho_layer_breaker.srm_chisq_monitor.contracts import SrmThresholdPolicy
from ortho_layer_breaker.srm_chisq_monitor.service import SrmChisqMonitorService


class TestSrmChisqMonitor(unittest.TestCase):
    def setUp(self) -> None:
        self.service = SrmChisqMonitorService(SrmThresholdPolicy(alpha=0.001, min_sample_size=200))

    def test_balanced_split_reports_healthy(self) -> None:
        report = self.service.evaluate_counts(
            layer_id="recall_layer",
            expected_ratios={"ctrl": 0.5, "treat": 0.5},
            observed_counts={"ctrl": 5025, "treat": 4975},
        )
        self.assertFalse(report.srm_detected)
        self.assertEqual(report.status, "HEALTHY")
        self.assertEqual(report.degrees_of_freedom, 1)
        self.assertGreater(report.p_value, 0.5)

    def test_severe_multivariate_srm_detected_with_accurate_p_value(self) -> None:
        # df=2 exact check: chi2 = 13.8155 -> p ~= 0.001
        p_df2 = self.service.compute_p_value(13.815510557964274, df=2)
        self.assertAlmostEqual(p_df2, 0.001, places=5)
        # df=3 upper-tail check: chi2 = 16.266 -> p ~= 0.001
        p_df3 = self.service.compute_p_value(16.266236, df=3)
        self.assertAlmostEqual(p_df3, 0.001, places=4)

        report = self.service.evaluate_counts(
            layer_id="rank_layer",
            expected_ratios={"ctrl": 0.5, "treat_a": 0.25, "treat_b": 0.25},
            observed_counts={"ctrl": 6200, "treat_a": 2500, "treat_b": 1300},
        )
        self.assertTrue(report.srm_detected)
        self.assertEqual(report.status, "SRM_DETECTED")
        self.assertLess(report.p_value, 1e-10)

    def test_trap_43_zero_exposure_arm_flagged_without_nan(self) -> None:
        """TRAP-43: Expected arm with 0 exposures produces finite chi2 and CRITICAL_ZERO_EXPOSURE."""
        report = self.service.evaluate_counts(
            layer_id="recall_layer",
            expected_ratios={"ctrl": 0.5, "treat": 0.5},
            observed_counts={"ctrl": 1000, "treat": 0},
        )
        self.assertTrue(report.srm_detected)
        self.assertEqual(report.status, "CRITICAL_ZERO_EXPOSURE")
        self.assertEqual(report.zero_exposure_arms, ("treat",))
        self.assertTrue(math.isfinite(report.chi2_stat))
        self.assertTrue(math.isfinite(report.p_value))
        self.assertAlmostEqual(report.chi2_stat, 1000.0, places=5)

    def test_trap_43_zero_traffic_and_empty_config_safe_defaults(self) -> None:
        """TRAP-43: All-zero exposures and empty arm lists return finite non-crashing reports."""
        zero_report = self.service.evaluate_counts(
            layer_id="rerank_layer",
            expected_ratios={"ctrl": 0.6, "treat": 0.4},
            observed_counts={"ctrl": 0, "treat": 0},
        )
        self.assertFalse(zero_report.srm_detected)
        self.assertEqual(zero_report.status, "ZERO_TRAFFIC")
        self.assertEqual(zero_report.chi2_stat, 0.0)
        self.assertEqual(zero_report.p_value, 1.0)

        empty_report = self.service.evaluate_counts(
            layer_id="empty_layer",
            expected_ratios={},
            observed_counts={},
        )
        self.assertFalse(empty_report.srm_detected)
        self.assertEqual(empty_report.status, "EMPTY_CONFIG")

    def test_insufficient_sample_and_unexpected_zero_weight_arm_leak(self) -> None:
        small = self.service.evaluate_counts(
            layer_id="recall_layer",
            expected_ratios={"ctrl": 0.5, "treat": 0.5},
            observed_counts={"ctrl": 40, "treat": 10},
        )
        self.assertFalse(small.srm_detected)
        self.assertEqual(small.status, "INSUFFICIENT_SAMPLE")

        leaked = self.service.evaluate_counts(
            layer_id="recall_layer",
            expected_ratios={"ctrl": 0.5, "treat": 0.5, "retired_arm": 0.0},
            observed_counts={"ctrl": 500, "treat": 500, "retired_arm": 25},
        )
        self.assertTrue(leaked.srm_detected)
        self.assertEqual(leaked.status, "UNEXPECTED_ARM_LEAK")
        self.assertEqual(leaked.unexpected_traffic_arms, ("retired_arm",))

    def test_evaluate_from_join_aggregates(self) -> None:
        aggs = [
            ArmExposureAggregate("rank_layer", "ctrl", 600, 30, 5, 50.0, 0.05, 0.008),
            ArmExposureAggregate("rank_layer", "treat", 610, 35, 6, 60.0, 0.057, 0.01),
        ]
        report = self.service.evaluate_from_aggregates(
            layer_id="rank_layer",
            expected_ratios={"ctrl": 0.5, "treat": 0.5},
            aggregates=aggs,
        )
        self.assertFalse(report.srm_detected)
        self.assertEqual(report.status, "HEALTHY")
        self.assertEqual(report.total_observed, 1210)


if __name__ == "__main__":
    unittest.main()
