"""Public facade for leak-free audience eligibility targeting."""

from ortho_layer_breaker.audience_targeting.contracts import (
    AudienceRule,
    EligibilityVerdict,
    TargetingPolicy,
    TargetingSummary,
    TrafficContext,
)
from ortho_layer_breaker.audience_targeting.service import AudienceTargetingService

__all__ = [
    "AudienceRule",
    "AudienceTargetingService",
    "EligibilityVerdict",
    "TargetingPolicy",
    "TargetingSummary",
    "TrafficContext",
]
