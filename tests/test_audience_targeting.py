"""Unit tests for M3 audience_targeting."""

from __future__ import annotations

import unittest

from ortho_layer_breaker.audience_targeting.contracts import (
    AudienceRule,
    TargetingPolicy,
    TrafficContext,
)
from ortho_layer_breaker.audience_targeting.service import AudienceTargetingService
from ortho_layer_breaker.core.exp_state_db import (
    InvalidTrafficPayloadError,
    TargetingLeakageError,
)


class TestAudienceTargeting(unittest.TestCase):
    def setUp(self) -> None:
        self.service = AudienceTargetingService()

    def test_multi_predicate_and_semver_matching(self) -> None:
        policy = {
            "policy_id": "pol_mobile_cn",
            "holdout_ratio": 0.0,
            "rules": [
                {"field": "platform", "op": "in", "value": ["ios", "android"]},
                {"field": "region", "op": "prefix", "value": "cn-"},
                {"field": "app_version", "op": "semver_gte", "value": "7.2.0"},
            ],
        }
        good_ctx = TrafficContext(
            unit_id="u_1", platform="ios", region="cn-east", app_version="7.10.1"
        )
        old_ctx = TrafficContext(
            unit_id="u_2", platform="ios", region="cn-east", app_version="7.1.9"
        )
        v_good = self.service.evaluate(policy, good_ctx)
        v_old = self.service.evaluate(policy, old_ctx)
        self.assertTrue(v_good.eligible)
        self.assertEqual(v_good.matched_rules, 3)
        self.assertFalse(v_old.eligible)
        self.assertEqual(v_old.failed_fields, ("app_version",))

    def test_rejects_post_assignment_leakage_rules(self) -> None:
        leaky_policy = {
            "policy_id": "pol_bad",
            "rules": [
                {"field": "platform", "op": "eq", "value": "ios"},
                {"field": "clicked", "op": "eq", "value": True},
            ],
        }
        with self.assertRaises(TargetingLeakageError):
            self.service.validate_policy(leaky_policy)

        prefixed_leaky = TargetingPolicy(
            policy_id="pol_bad_prefix",
            rules=(AudienceRule("post_exposure_dwell", "gte", 30),),
        )
        with self.assertRaises(TargetingLeakageError):
            self.service.validate_policy(prefixed_leaky)

    def test_pre_assignment_view_strips_outcome_fields_from_context(self) -> None:
        ctx = TrafficContext(
            unit_id="u_strip",
            platform="ios",
            attributes={"tier": "gold", "converted": True, "revenue": 199.0},
        )
        view = ctx.pre_assignment_view()
        self.assertEqual(view["tier"], "gold")
        self.assertNotIn("converted", view)
        self.assertNotIn("revenue", view)

    def test_deterministic_holdout_exclusion_ratio(self) -> None:
        policy = TargetingPolicy(
            policy_id="pol_holdout_20",
            holdout_ratio=0.20,
            holdout_salt="stable-holdout-salt",
        )
        contexts = [TrafficContext(unit_id=f"u_hold_{i}") for i in range(500)]
        verdicts, summary = self.service.batch_evaluate(policy, contexts)
        self.assertEqual(summary.total_evaluated, 500)
        self.assertGreater(summary.holdout_excluded, 60)
        self.assertLess(summary.holdout_excluded, 150)
        # Re-evaluating the same unit produces identical holdout decision
        repeat = self.service.evaluate(policy, contexts[0])
        self.assertEqual(repeat.eligible, verdicts[0].eligible)
        self.assertEqual(repeat.holdout_bucket, verdicts[0].holdout_bucket)

    def test_any_match_mode_and_invalid_operator_guard(self) -> None:
        policy = {
            "policy_id": "pol_any",
            "match_mode": "any",
            "rules": [
                {"field": "user_segment", "op": "eq", "value": "vip"},
                {"field": "region", "op": "eq", "value": "cn-east"},
            ],
        }
        ctx = TrafficContext(unit_id="u_any", user_segment="new", region="cn-east")
        verdict = self.service.evaluate(policy, ctx)
        self.assertTrue(verdict.eligible)
        self.assertEqual(verdict.matched_rules, 1)

        with self.assertRaises(InvalidTrafficPayloadError):
            self.service.validate_policy(
                {"policy_id": "bad_op", "rules": [{"field": "platform", "op": "regex_eval", "value": ".*"}]}
            )


if __name__ == "__main__":
    unittest.main()
