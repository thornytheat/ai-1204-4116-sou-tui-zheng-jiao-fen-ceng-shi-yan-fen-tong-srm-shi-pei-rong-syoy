"""Contracts for chi-square Sample Ratio Mismatch (SRM) detection."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from ortho_layer_breaker.core.exp_state_db import InvalidTrafficPayloadError


@dataclass(frozen=True)
class SrmThresholdPolicy:
    """Statistical thresholds governing SRM anomaly classification."""

    alpha: float = 0.001
    min_sample_size: int = 200
    flag_zero_exposure_critical: bool = True

    def validate(self) -> None:
        if not (0.0 < self.alpha < 1.0):
            raise InvalidTrafficPayloadError("SRM alpha must be strictly in (0, 1)")
        if self.min_sample_size < 1:
            raise InvalidTrafficPayloadError("min_sample_size must be >= 1")


@dataclass(frozen=True)
class ArmObservation:
    """Expected allocation share and observed exposure count for one experiment arm."""

    arm_id: str
    expected_ratio: float
    observed_count: int

    def validate(self) -> None:
        if not self.arm_id or not self.arm_id.strip():
            raise InvalidTrafficPayloadError("arm_id must be non-empty")
        if not math.isfinite(self.expected_ratio) or self.expected_ratio < 0.0:
            raise InvalidTrafficPayloadError(f"arm '{self.arm_id}' expected_ratio must be >= 0")
        if self.observed_count < 0:
            raise InvalidTrafficPayloadError(f"arm '{self.arm_id}' observed_count cannot be negative")


@dataclass(frozen=True)
class SrmCheckRequest:
    """Input payload for evaluating SRM on a single orthogonal experiment layer."""

    layer_id: str
    observations: tuple[ArmObservation, ...]
    policy: SrmThresholdPolicy = field(default_factory=SrmThresholdPolicy)
    evaluated_ts: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SrmCheckRequest":
        obs_list: list[ArmObservation] = []
        if "observations" in raw:
            for item in raw["observations"]:
                obs = ArmObservation(
                    arm_id=str(item["arm_id"]),
                    expected_ratio=float(item["expected_ratio"]),
                    observed_count=int(item["observed_count"]),
                )
                obs.validate()
                obs_list.append(obs)
        else:
            expected_map = dict(raw.get("expected_ratios") or {})
            observed_map = dict(raw.get("observed_counts") or {})
            for arm_id in sorted(set(expected_map) | set(observed_map)):
                obs = ArmObservation(
                    arm_id=str(arm_id),
                    expected_ratio=float(expected_map.get(arm_id, 0.0)),
                    observed_count=int(observed_map.get(arm_id, 0)),
                )
                obs.validate()
                obs_list.append(obs)
        policy = SrmThresholdPolicy(
            alpha=float(raw.get("alpha", 0.001)),
            min_sample_size=int(raw.get("min_sample_size", 200)),
            flag_zero_exposure_critical=bool(raw.get("flag_zero_exposure_critical", True)),
        )
        policy.validate()
        return cls(
            layer_id=str(raw["layer_id"]),
            observations=tuple(obs_list),
            policy=policy,
            evaluated_ts=int(raw.get("evaluated_ts", 0)),
        )


@dataclass(frozen=True)
class ArmDeviation:
    """Per-arm expected vs observed exposure breakdown and Pearson residual."""

    arm_id: str
    expected_ratio: float
    expected_count: float
    observed_count: int
    observed_ratio: float
    relative_diff: float
    chi2_component: float
    zero_exposure: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "expected_ratio": round(self.expected_ratio, 6),
            "expected_count": round(self.expected_count, 3),
            "observed_count": self.observed_count,
            "observed_ratio": round(self.observed_ratio, 6),
            "relative_diff": round(self.relative_diff, 6),
            "chi2_component": round(self.chi2_component, 6),
            "zero_exposure": self.zero_exposure,
        }


@dataclass(frozen=True)
class SrmEvaluationReport:
    """Complete chi-square SRM test verdict for one experiment layer."""

    layer_id: str
    status: str
    srm_detected: bool
    total_observed: int
    degrees_of_freedom: int
    chi2_stat: float
    p_value: float
    alpha: float
    zero_exposure_arms: tuple[str, ...]
    unexpected_traffic_arms: tuple[str, ...]
    arm_deviations: tuple[ArmDeviation, ...]
    summary_reason: str
    evaluated_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "status": self.status,
            "srm_detected": self.srm_detected,
            "total_observed": self.total_observed,
            "degrees_of_freedom": self.degrees_of_freedom,
            "chi2_stat": round(self.chi2_stat, 6),
            "p_value": self.p_value,
            "alpha": self.alpha,
            "zero_exposure_arms": list(self.zero_exposure_arms),
            "unexpected_traffic_arms": list(self.unexpected_traffic_arms),
            "arm_deviations": [item.to_dict() for item in self.arm_deviations],
            "summary_reason": self.summary_reason,
            "evaluated_ts": self.evaluated_ts,
        }
