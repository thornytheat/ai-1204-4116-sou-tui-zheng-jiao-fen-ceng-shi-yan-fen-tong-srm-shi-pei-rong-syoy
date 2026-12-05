"""Pure-stdlib chi-square goodness-of-fit evaluator with TRAP-43 zero-exposure safety."""

from __future__ import annotations

import math
import time

from ortho_layer_breaker.srm_chisq_monitor.contracts import (
    ArmDeviation,
    ArmObservation,
    SrmCheckRequest,
    SrmEvaluationReport,
)


def _regularized_gamma_p_series(a: float, x: float, eps: float = 1e-12, max_iter: int = 300) -> float:
    """Lower regularized incomplete gamma P(a, x) via power series (converges fast for x < a + 1)."""
    if x <= 0.0:
        return 0.0
    gln = math.lgamma(a)
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(max_iter):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) < abs(total) * eps:
            break
    log_val = -x + a * math.log(x) - gln
    if log_val < -740.0:
        return 0.0
    return max(0.0, min(1.0, total * math.exp(log_val)))


def _regularized_gamma_q_cf(a: float, x: float, eps: float = 1e-12, max_iter: int = 300) -> float:
    """Upper regularized incomplete gamma Q(a, x) via modified Lentz continued fraction."""
    tiny = 1e-300
    gln = math.lgamma(a)
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, max_iter + 1):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    log_prefactor = -x + a * math.log(x) - gln
    if log_prefactor < -740.0:
        return 0.0
    return max(0.0, min(1.0, math.exp(log_prefactor) * h))


def chi_square_survival_p_value(chi2_stat: float, df: int) -> float:
    """Compute exact upper-tail survival probability P(Chi2_df >= chi2_stat)."""
    if df <= 0 or not math.isfinite(chi2_stat) or chi2_stat <= 0.0:
        return 1.0
    if df == 1:
        return max(0.0, min(1.0, math.erfc(math.sqrt(chi2_stat / 2.0))))
    if df == 2:
        half = chi2_stat / 2.0
        return 0.0 if half > 740.0 else math.exp(-half)
    a = df / 2.0
    x = chi2_stat / 2.0
    if x < a + 1.0:
        return max(0.0, min(1.0, 1.0 - _regularized_gamma_p_series(a, x)))
    return _regularized_gamma_q_cf(a, x)


def evaluate_chi_square_srm(request: SrmCheckRequest) -> SrmEvaluationReport:
    """TRAP-43: Run chi-square SRM detection with safe zero-exposure and empty-arm handling.

    Guards against division-by-zero, NaN/Inf residuals, zero-traffic windows, and arms with
    zero expected ratio receiving leaked traffic.
    """
    request.policy.validate()
    eval_ts = request.evaluated_ts if request.evaluated_ts > 0 else int(time.time())
    observations = list(request.observations)
    for obs in observations:
        obs.validate()

    active_arms: list[ArmObservation] = [o for o in observations if o.expected_ratio > 0.0]
    zero_expected_arms: list[ArmObservation] = [o for o in observations if o.expected_ratio == 0.0]
    unexpected_traffic = tuple(o.arm_id for o in zero_expected_arms if o.observed_count > 0)

    if not active_arms:
        return SrmEvaluationReport(
            layer_id=request.layer_id,
            status="EMPTY_CONFIG",
            srm_detected=False,
            total_observed=sum(o.observed_count for o in observations),
            degrees_of_freedom=0,
            chi2_stat=0.0,
            p_value=1.0,
            alpha=request.policy.alpha,
            zero_exposure_arms=(),
            unexpected_traffic_arms=unexpected_traffic,
            arm_deviations=(),
            summary_reason="no active arms with positive expected_ratio",
            evaluated_ts=eval_ts,
        )

    total_expected_weight = sum(o.expected_ratio for o in active_arms)
    total_active_observed = sum(o.observed_count for o in active_arms)
    total_observed = sum(o.observed_count for o in observations)

    if total_active_observed == 0:
        zero_arms = tuple(o.arm_id for o in active_arms)
        deviations = tuple(
            ArmDeviation(
                arm_id=o.arm_id,
                expected_ratio=o.expected_ratio / total_expected_weight,
                expected_count=0.0,
                observed_count=0,
                observed_ratio=0.0,
                relative_diff=0.0,
                chi2_component=0.0,
                zero_exposure=True,
            )
            for o in active_arms
        )
        return SrmEvaluationReport(
            layer_id=request.layer_id,
            status="ZERO_TRAFFIC",
            srm_detected=False,
            total_observed=total_observed,
            degrees_of_freedom=max(0, len(active_arms) - 1),
            chi2_stat=0.0,
            p_value=1.0,
            alpha=request.policy.alpha,
            zero_exposure_arms=zero_arms,
            unexpected_traffic_arms=unexpected_traffic,
            arm_deviations=deviations,
            summary_reason="zero total exposures across active arms; metric safely defaulted",
            evaluated_ts=eval_ts,
        )

    deviations_list: list[ArmDeviation] = []
    zero_exposure_list: list[str] = []
    chi2_total = 0.0

    for obs in active_arms:
        norm_ratio = obs.expected_ratio / total_expected_weight
        expected_cnt = total_active_observed * norm_ratio
        observed_ratio = obs.observed_count / total_active_observed
        rel_diff = (obs.observed_count - expected_cnt) / expected_cnt if expected_cnt > 0.0 else 0.0
        comp = ((obs.observed_count - expected_cnt) ** 2) / expected_cnt if expected_cnt > 0.0 else 0.0
        is_zero = obs.observed_count == 0
        if is_zero:
            zero_exposure_list.append(obs.arm_id)
        chi2_total += comp
        deviations_list.append(
            ArmDeviation(
                arm_id=obs.arm_id,
                expected_ratio=norm_ratio,
                expected_count=expected_cnt,
                observed_count=obs.observed_count,
                observed_ratio=observed_ratio,
                relative_diff=rel_diff,
                chi2_component=comp,
                zero_exposure=is_zero,
            )
        )

    df = max(1, len(active_arms) - 1)
    p_value = 1.0 if len(active_arms) == 1 else chi_square_survival_p_value(chi2_total, df)
    zero_exposure_arms = tuple(zero_exposure_list)

    if total_active_observed < request.policy.min_sample_size:
        return SrmEvaluationReport(
            layer_id=request.layer_id,
            status="INSUFFICIENT_SAMPLE",
            srm_detected=False,
            total_observed=total_observed,
            degrees_of_freedom=df,
            chi2_stat=chi2_total,
            p_value=p_value,
            alpha=request.policy.alpha,
            zero_exposure_arms=zero_exposure_arms,
            unexpected_traffic_arms=unexpected_traffic,
            arm_deviations=tuple(deviations_list),
            summary_reason=(
                f"observed exposures {total_active_observed} below min_sample_size "
                f"{request.policy.min_sample_size}"
            ),
            evaluated_ts=eval_ts,
        )

    if unexpected_traffic:
        return SrmEvaluationReport(
            layer_id=request.layer_id,
            status="UNEXPECTED_ARM_LEAK",
            srm_detected=True,
            total_observed=total_observed,
            degrees_of_freedom=df,
            chi2_stat=chi2_total,
            p_value=p_value,
            alpha=request.policy.alpha,
            zero_exposure_arms=zero_exposure_arms,
            unexpected_traffic_arms=unexpected_traffic,
            arm_deviations=tuple(deviations_list),
            summary_reason="zero-weight arm received leaked traffic: " + ", ".join(unexpected_traffic),
            evaluated_ts=eval_ts,
        )

    if zero_exposure_arms and request.policy.flag_zero_exposure_critical:
        return SrmEvaluationReport(
            layer_id=request.layer_id,
            status="CRITICAL_ZERO_EXPOSURE",
            srm_detected=True,
            total_observed=total_observed,
            degrees_of_freedom=df,
            chi2_stat=chi2_total,
            p_value=p_value,
            alpha=request.policy.alpha,
            zero_exposure_arms=zero_exposure_arms,
            unexpected_traffic_arms=unexpected_traffic,
            arm_deviations=tuple(deviations_list),
            summary_reason="expected arm(s) received zero exposures: " + ", ".join(zero_exposure_arms),
            evaluated_ts=eval_ts,
        )

    if p_value < request.policy.alpha:
        return SrmEvaluationReport(
            layer_id=request.layer_id,
            status="SRM_DETECTED",
            srm_detected=True,
            total_observed=total_observed,
            degrees_of_freedom=df,
            chi2_stat=chi2_total,
            p_value=p_value,
            alpha=request.policy.alpha,
            zero_exposure_arms=zero_exposure_arms,
            unexpected_traffic_arms=unexpected_traffic,
            arm_deviations=tuple(deviations_list),
            summary_reason=(
                f"chi2={chi2_total:.4f} (df={df}), p={p_value:.3e} < alpha={request.policy.alpha}"
            ),
            evaluated_ts=eval_ts,
        )

    return SrmEvaluationReport(
        layer_id=request.layer_id,
        status="HEALTHY",
        srm_detected=False,
        total_observed=total_observed,
        degrees_of_freedom=df,
        chi2_stat=chi2_total,
        p_value=p_value,
        alpha=request.policy.alpha,
        zero_exposure_arms=zero_exposure_arms,
        unexpected_traffic_arms=unexpected_traffic,
        arm_deviations=tuple(deviations_list),
        summary_reason=f"balanced traffic split (chi2={chi2_total:.4f}, p={p_value:.4f})",
        evaluated_ts=eval_ts,
    )
