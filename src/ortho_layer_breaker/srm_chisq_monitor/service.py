"""Service interface for chi-square Sample Ratio Mismatch monitoring."""

from __future__ import annotations

from typing import Any, Iterable

from ortho_layer_breaker.exposure_window_join.contracts import ArmExposureAggregate
from ortho_layer_breaker.srm_chisq_monitor.chisq_goodness_evaluator import (
    chi_square_survival_p_value,
    evaluate_chi_square_srm,
)
from ortho_layer_breaker.srm_chisq_monitor.contracts import (
    ArmObservation,
    SrmCheckRequest,
    SrmEvaluationReport,
    SrmThresholdPolicy,
)


class SrmChisqMonitorService:
    """Evaluates Sample Ratio Mismatch across orthogonal experiment layers."""

    def __init__(self, default_policy: SrmThresholdPolicy | None = None) -> None:
        self._default_policy = default_policy or SrmThresholdPolicy()
        self._default_policy.validate()

    def compute_p_value(self, chi2_stat: float, df: int) -> float:
        """Compute upper-tail chi-square survival p-value."""
        return chi_square_survival_p_value(chi2_stat, df)

    def evaluate_layer(self, request: SrmCheckRequest) -> SrmEvaluationReport:
        """Evaluate SRM for a single layer request."""
        return evaluate_chi_square_srm(request)

    def evaluate_counts(
        self,
        layer_id: str,
        expected_ratios: dict[str, float],
        observed_counts: dict[str, int],
        policy: SrmThresholdPolicy | None = None,
        evaluated_ts: int = 0,
    ) -> SrmEvaluationReport:
        """Evaluate SRM directly from expected ratio and observed count dictionaries."""
        all_arms = sorted(set(expected_ratios) | set(observed_counts))
        observations = tuple(
            ArmObservation(
                arm_id=arm_id,
                expected_ratio=float(expected_ratios.get(arm_id, 0.0)),
                observed_count=int(observed_counts.get(arm_id, 0)),
            )
            for arm_id in all_arms
        )
        req = SrmCheckRequest(
            layer_id=layer_id,
            observations=observations,
            policy=policy or self._default_policy,
            evaluated_ts=evaluated_ts,
        )
        return evaluate_chi_square_srm(req)

    def evaluate_from_aggregates(
        self,
        layer_id: str,
        expected_ratios: dict[str, float],
        aggregates: Iterable[ArmExposureAggregate],
        policy: SrmThresholdPolicy | None = None,
        evaluated_ts: int = 0,
    ) -> SrmEvaluationReport:
        """Bridge exposure-window aggregates directly into a layer SRM evaluation."""
        observed: dict[str, int] = {}
        for agg in aggregates:
            if agg.layer_id == layer_id:
                observed[agg.arm_id] = observed.get(agg.arm_id, 0) + agg.exposure_count
        return self.evaluate_counts(
            layer_id=layer_id,
            expected_ratios=expected_ratios,
            observed_counts=observed,
            policy=policy,
            evaluated_ts=evaluated_ts,
        )

    def evaluate_from_dict(self, payload: dict[str, Any]) -> SrmEvaluationReport:
        """Parse a raw dictionary payload and return its SRM evaluation report."""
        req = SrmCheckRequest.from_dict(payload)
        return evaluate_chi_square_srm(req)
