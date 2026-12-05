"""Contracts for pre-assignment audience targeting predicates."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ortho_layer_breaker.core.exp_state_db import InvalidTrafficPayloadError

ALLOWED_OPERATORS = frozenset({
    "eq",
    "neq",
    "in",
    "not_in",
    "gte",
    "lte",
    "semver_gte",
    "semver_lt",
    "prefix",
})

POST_ASSIGNMENT_LEAKAGE_FIELDS = frozenset({
    "clicked",
    "converted",
    "conversion_ts",
    "click_ts",
    "revenue",
    "gmv",
    "dwell_ms",
    "post_exposure_ctr",
    "downstream_ctr",
    "order_amount",
    "bounce_flag",
    "assigned_arm",
    "bucket_slot",
})


@dataclass(frozen=True)
class AudienceRule:
    """Single pre-assignment predicate evaluated against traffic attributes."""

    field: str
    op: str
    value: Any

    def validate(self) -> None:
        if not self.field or not self.field.strip():
            raise InvalidTrafficPayloadError("audience rule field must be non-empty")
        if self.op not in ALLOWED_OPERATORS:
            raise InvalidTrafficPayloadError(f"unsupported targeting operator: {self.op}")

    def to_dict(self) -> dict[str, Any]:
        return {"field": self.field, "op": self.op, "value": self.value}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AudienceRule":
        rule = cls(field=str(raw["field"]), op=str(raw["op"]), value=raw.get("value"))
        rule.validate()
        return rule


@dataclass(frozen=True)
class TargetingPolicy:
    """Eligibility policy attached to an orthogonal experiment layer."""

    policy_id: str
    rules: tuple[AudienceRule, ...] = field(default_factory=tuple)
    holdout_ratio: float = 0.0
    holdout_salt: str = "default-holdout"
    match_mode: str = "all"

    def validate(self) -> None:
        if not (0.0 <= self.holdout_ratio <= 1.0):
            raise InvalidTrafficPayloadError("holdout_ratio must be in [0.0, 1.0]")
        if self.match_mode not in {"all", "any"}:
            raise InvalidTrafficPayloadError(f"unsupported match_mode: {self.match_mode}")
        for rule in self.rules:
            rule.validate()

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "TargetingPolicy":
        if not raw:
            return cls(policy_id="open_all", rules=(), holdout_ratio=0.0)
        policy = cls(
            policy_id=str(raw.get("policy_id", "default_policy")),
            rules=tuple(AudienceRule.from_dict(r) for r in raw.get("rules", [])),
            holdout_ratio=float(raw.get("holdout_ratio", 0.0)),
            holdout_salt=str(raw.get("holdout_salt", "default-holdout")),
            match_mode=str(raw.get("match_mode", "all")),
        )
        policy.validate()
        return policy


@dataclass(frozen=True)
class TrafficContext:
    """Pre-assignment online request context used for eligibility checks."""

    unit_id: str
    platform: str = ""
    region: str = ""
    scene: str = ""
    app_version: str = ""
    user_segment: str = ""
    attributes: dict[str, Any] = field(default_factory=dict)

    def pre_assignment_view(self) -> dict[str, Any]:
        """Return a sanitized attribute map excluding any post-assignment leakage keys."""
        merged: dict[str, Any] = {
            "unit_id": self.unit_id,
            "platform": self.platform,
            "region": self.region,
            "scene": self.scene,
            "app_version": self.app_version,
            "user_segment": self.user_segment,
        }
        for key, value in self.attributes.items():
            if key.lower() not in POST_ASSIGNMENT_LEAKAGE_FIELDS:
                merged[key] = value
        return merged


@dataclass(frozen=True)
class EligibilityVerdict:
    """Deterministic eligibility decision for one unit against a targeting policy."""

    policy_id: str
    unit_id: str
    eligible: bool
    reason_code: str
    holdout_bucket: float
    matched_rules: int
    total_rules: int
    failed_fields: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_id": self.policy_id,
            "unit_id": self.unit_id,
            "eligible": self.eligible,
            "reason_code": self.reason_code,
            "holdout_bucket": round(self.holdout_bucket, 6),
            "matched_rules": self.matched_rules,
            "total_rules": self.total_rules,
            "failed_fields": list(self.failed_fields),
        }


@dataclass(frozen=True)
class TargetingSummary:
    """Batch evaluation statistics across a slice of traffic contexts."""

    policy_id: str
    total_evaluated: int
    eligible_count: int
    holdout_excluded: int
    rule_excluded: int
    reason_breakdown: dict[str, int]
