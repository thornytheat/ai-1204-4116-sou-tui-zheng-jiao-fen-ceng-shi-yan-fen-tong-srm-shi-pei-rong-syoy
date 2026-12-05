"""Leak-free pre-assignment predicate evaluation and deterministic holdout gating."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from ortho_layer_breaker.audience_targeting.contracts import (
    POST_ASSIGNMENT_LEAKAGE_FIELDS,
    AudienceRule,
    EligibilityVerdict,
    TargetingPolicy,
    TrafficContext,
)
from ortho_layer_breaker.core.exp_state_db import TargetingLeakageError

SEMVER_RE = re.compile(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")
POST_EXPOSURE_PREFIXES = ("post_", "after_", "downstream_", "attributed_", "outcome_")


def parse_semver(version_text: Any) -> tuple[int, int, int] | None:
    """Parse a semantic version string such as '7.4.2' into a comparable 3-tuple."""
    if not isinstance(version_text, str):
        return None
    match = SEMVER_RE.match(version_text)
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    return (major, minor, patch)


def assert_policy_leak_free(policy: TargetingPolicy) -> None:
    """Reject targeting policies that reference post-assignment or outcome fields."""
    offending: list[str] = []
    for rule in policy.rules:
        key = rule.field.strip().lower()
        if key in POST_ASSIGNMENT_LEAKAGE_FIELDS or key.startswith(POST_EXPOSURE_PREFIXES):
            offending.append(rule.field)
    if offending:
        raise TargetingLeakageError(
            f"targeting policy '{policy.policy_id}' references post-assignment fields: "
            + ", ".join(sorted(set(offending))),
            {"policy_id": policy.policy_id, "leakage_fields": sorted(set(offending))},
        )


def compute_holdout_fraction(unit_id: str, holdout_salt: str) -> float:
    """Deterministically map (unit_id, holdout_salt) to a uniform score in [0.0, 1.0)."""
    token = f"holdout:{holdout_salt}:{unit_id}".encode("utf-8")
    digest = hashlib.sha256(token).digest()
    integer = int.from_bytes(digest[:8], byteorder="big", signed=False)
    return integer / float(1 << 64)


def evaluate_single_rule(rule: AudienceRule, pre_attrs: dict[str, Any]) -> bool:
    """Evaluate one pre-assignment predicate against sanitized traffic attributes."""
    actual = pre_attrs.get(rule.field)
    op = rule.op
    expected = rule.value

    if op == "eq":
        return actual == expected
    if op == "neq":
        return actual != expected
    if op == "in":
        if not isinstance(expected, (list, tuple, set, frozenset)):
            return False
        return actual in expected
    if op == "not_in":
        if not isinstance(expected, (list, tuple, set, frozenset)):
            return True
        return actual not in expected
    if op == "prefix":
        if not isinstance(actual, str) or not isinstance(expected, str):
            return False
        return actual.startswith(expected)
    if op == "gte":
        if actual is None or expected is None:
            return False
        try:
            return float(actual) >= float(expected)
        except (TypeError, ValueError):
            return False
    if op == "lte":
        if actual is None or expected is None:
            return False
        try:
            return float(actual) <= float(expected)
        except (TypeError, ValueError):
            return False
    if op in {"semver_gte", "semver_lt"}:
        lhs = parse_semver(actual)
        rhs = parse_semver(expected)
        if lhs is None or rhs is None:
            return False
        return lhs >= rhs if op == "semver_gte" else lhs < rhs
    return False


def evaluate_targeting_policy(
    policy: TargetingPolicy,
    context: TrafficContext,
) -> EligibilityVerdict:
    """Evaluate leak-free rules and deterministic holdout exclusion for a traffic request."""
    policy.validate()
    assert_policy_leak_free(policy)

    pre_attrs = context.pre_assignment_view()
    holdout_score = compute_holdout_fraction(context.unit_id, policy.holdout_salt)
    if policy.holdout_ratio > 0.0 and holdout_score < policy.holdout_ratio:
        return EligibilityVerdict(
            policy_id=policy.policy_id,
            unit_id=context.unit_id,
            eligible=False,
            reason_code="HOLDOUT_EXCLUDED",
            holdout_bucket=holdout_score,
            matched_rules=0,
            total_rules=len(policy.rules),
            failed_fields=(),
        )

    if not policy.rules:
        return EligibilityVerdict(
            policy_id=policy.policy_id,
            unit_id=context.unit_id,
            eligible=True,
            reason_code="ELIGIBLE_OPEN",
            holdout_bucket=holdout_score,
            matched_rules=0,
            total_rules=0,
            failed_fields=(),
        )

    matched = 0
    failed_fields: list[str] = []
    for rule in policy.rules:
        if evaluate_single_rule(rule, pre_attrs):
            matched += 1
        else:
            failed_fields.append(rule.field)

    if policy.match_mode == "all":
        passed = matched == len(policy.rules)
    else:
        passed = matched > 0

    if passed:
        return EligibilityVerdict(
            policy_id=policy.policy_id,
            unit_id=context.unit_id,
            eligible=True,
            reason_code="ELIGIBLE_MATCHED",
            holdout_bucket=holdout_score,
            matched_rules=matched,
            total_rules=len(policy.rules),
            failed_fields=(),
        )
    return EligibilityVerdict(
        policy_id=policy.policy_id,
        unit_id=context.unit_id,
        eligible=False,
        reason_code="RULE_MISMATCH",
        holdout_bucket=holdout_score,
        matched_rules=matched,
        total_rules=len(policy.rules),
        failed_fields=tuple(failed_fields),
    )
