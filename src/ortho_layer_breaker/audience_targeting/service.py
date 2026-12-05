"""Service interface for leak-free audience eligibility evaluation."""

from __future__ import annotations

from typing import Any, Iterable

from ortho_layer_breaker.audience_targeting.contracts import (
    EligibilityVerdict,
    TargetingPolicy,
    TargetingSummary,
    TrafficContext,
)
from ortho_layer_breaker.audience_targeting.predicate_evaluator import (
    assert_policy_leak_free,
    evaluate_targeting_policy,
)


class AudienceTargetingService:
    """Evaluates pre-assignment traffic eligibility without post-exposure leakage."""

    def validate_policy(self, raw_policy: dict[str, Any] | TargetingPolicy) -> TargetingPolicy:
        """Parse and verify that a targeting policy contains no post-assignment fields."""
        policy = (
            raw_policy
            if isinstance(raw_policy, TargetingPolicy)
            else TargetingPolicy.from_dict(raw_policy)
        )
        policy.validate()
        assert_policy_leak_free(policy)
        return policy

    def evaluate(
        self,
        raw_policy: dict[str, Any] | TargetingPolicy | None,
        context: TrafficContext,
    ) -> EligibilityVerdict:
        """Evaluate whether a single traffic request is eligible for an experiment layer."""
        policy = (
            raw_policy
            if isinstance(raw_policy, TargetingPolicy)
            else TargetingPolicy.from_dict(raw_policy)
        )
        return evaluate_targeting_policy(policy, context)

    def build_context(self, payload: dict[str, Any]) -> TrafficContext:
        """Construct a TrafficContext from a raw request dictionary."""
        extra_attrs = dict(payload.get("attributes") or {})
        known = {"unit_id", "platform", "region", "scene", "app_version", "user_segment", "attributes"}
        for key, value in payload.items():
            if key not in known and key not in extra_attrs:
                extra_attrs[key] = value
        return TrafficContext(
            unit_id=str(payload["unit_id"]),
            platform=str(payload.get("platform", "")),
            region=str(payload.get("region", "")),
            scene=str(payload.get("scene", "")),
            app_version=str(payload.get("app_version", "")),
            user_segment=str(payload.get("user_segment", "")),
            attributes=extra_attrs,
        )

    def batch_evaluate(
        self,
        raw_policy: dict[str, Any] | TargetingPolicy | None,
        contexts: Iterable[TrafficContext],
    ) -> tuple[list[EligibilityVerdict], TargetingSummary]:
        """Evaluate eligibility across a batch of traffic contexts and summarize reasons."""
        policy = (
            raw_policy
            if isinstance(raw_policy, TargetingPolicy)
            else TargetingPolicy.from_dict(raw_policy)
        )
        verdicts: list[EligibilityVerdict] = []
        breakdown: dict[str, int] = {}
        eligible_count = 0
        holdout_excluded = 0
        rule_excluded = 0

        for ctx in contexts:
            verdict = evaluate_targeting_policy(policy, ctx)
            verdicts.append(verdict)
            breakdown[verdict.reason_code] = breakdown.get(verdict.reason_code, 0) + 1
            if verdict.eligible:
                eligible_count += 1
            elif verdict.reason_code == "HOLDOUT_EXCLUDED":
                holdout_excluded += 1
            else:
                rule_excluded += 1

        summary = TargetingSummary(
            policy_id=policy.policy_id,
            total_evaluated=len(verdicts),
            eligible_count=eligible_count,
            holdout_excluded=holdout_excluded,
            rule_excluded=rule_excluded,
            reason_breakdown=breakdown,
        )
        return verdicts, summary
