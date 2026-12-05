"""Unit tests for M2 ortho_hash_bucketer (including TRAP-31 and TRAP-54)."""

from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest

from ortho_layer_breaker.audience_targeting.service import AudienceTargetingService
from ortho_layer_breaker.core.exp_state_db import ExpStateDatabase
from ortho_layer_breaker.exp_verdict_ledger.service import ExpVerdictLedgerService
from ortho_layer_breaker.layer_config_registry.contracts import (
    BucketArmSpec,
    PublishLayerCommand,
    RollbackLayerCommand,
)
from ortho_layer_breaker.layer_config_registry.service import LayerConfigRegistryService
from ortho_layer_breaker.ortho_hash_bucketer.contracts import TrafficRoutingRequest
from ortho_layer_breaker.ortho_hash_bucketer.service import OrthoHashBucketerService


class TestOrthoHashBucketer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = ExpStateDatabase(Path(self._tmp.name) / "bucketer.sqlite3")
        self.registry = LayerConfigRegistryService(self.db)
        self.targeting = AudienceTargetingService()
        self.ledger = ExpVerdictLedgerService(self.db)
        self.bucketer = OrthoHashBucketerService(self.registry, self.targeting, self.ledger)

        self.registry.publish_layer(
            PublishLayerCommand(
                layer_id="recall_layer",
                layer_name="Recall",
                layer_salt="salt-recall-alpha",
                expected_version=0,
                effective_from=1000,
                effective_to=9000,
                fallback_arm_id="ctrl_recall",
                arms=(
                    BucketArmSpec("ctrl_recall", "control", 0.0, 0.5, {"k": 100}),
                    BucketArmSpec("treat_recall", "treatment", 0.0, 0.5, {"k": 200}),
                ),
            )
        )
        self.registry.publish_layer(
            PublishLayerCommand(
                layer_id="rank_layer",
                layer_name="Rank",
                layer_salt="salt-rank-beta",
                expected_version=0,
                effective_from=1000,
                effective_to=9000,
                fallback_arm_id="ctrl_rank",
                arms=(
                    BucketArmSpec("ctrl_rank", "control", 0.0, 0.5, {"model": "v1"}),
                    BucketArmSpec("treat_rank", "treatment", 0.0, 0.5, {"model": "v2"}),
                ),
            )
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_deterministic_orthogonal_layer_independence(self) -> None:
        joint_counts: dict[tuple[str, str], int] = {}
        for idx in range(400):
            req = TrafficRoutingRequest(
                request_id=f"req_{idx}",
                unit_id=f"user_ortho_{idx}",
                request_ts=2000,
            )
            dec = self.bucketer.route_request(req, record_verdict=False)
            pair = (dec.arm_for_layer("recall_layer"), dec.arm_for_layer("rank_layer"))
            joint_counts[pair] = joint_counts.get(pair, 0) + 1
        # All 4 orthogonal combinations must be populated cleanly (~100 each)
        self.assertEqual(len(joint_counts), 4)
        for count in joint_counts.values():
            self.assertGreater(count, 60)

    def test_trap_31_log_sum_exp_extreme_logits_stable(self) -> None:
        """TRAP-31: Extreme positive (+1200) and negative (-1200) log-weights stay finite without overflow."""
        extreme_pos = self.registry.publish_layer(
            PublishLayerCommand(
                layer_id="extreme_pos_layer",
                layer_name="Extreme Positive",
                layer_salt="salt-pos",
                expected_version=0,
                effective_from=1000,
                effective_to=9000,
                fallback_arm_id="arm_a",
                arms=(
                    BucketArmSpec("arm_a", "control", 1200.0, 0.5),
                    BucketArmSpec("arm_b", "treatment", 1200.0, 0.5),
                    BucketArmSpec("arm_c", "treatment", -1200.0, 0.0),
                ),
            )
        ).published
        probs_pos = self.bucketer.preview_arm_probabilities(extreme_pos)
        self.assertTrue(all(math.isfinite(p) for p in probs_pos.values()))
        self.assertAlmostEqual(probs_pos["arm_a"], 0.5, places=6)
        self.assertAlmostEqual(probs_pos["arm_b"], 0.5, places=6)
        self.assertAlmostEqual(probs_pos["arm_c"], 0.0, places=6)

        extreme_neg = self.registry.publish_layer(
            PublishLayerCommand(
                layer_id="extreme_neg_layer",
                layer_name="Extreme Negative",
                layer_salt="salt-neg",
                expected_version=0,
                effective_from=1000,
                effective_to=9000,
                fallback_arm_id="arm_x",
                arms=(
                    BucketArmSpec("arm_x", "control", -1500.0, 0.5),
                    BucketArmSpec("arm_y", "treatment", -1500.0, 0.5),
                ),
            )
        ).published
        probs_neg = self.bucketer.preview_arm_probabilities(extreme_neg)
        self.assertAlmostEqual(probs_neg["arm_x"], 0.5, places=6)
        self.assertAlmostEqual(probs_neg["arm_y"], 0.5, places=6)

    def test_trap_54_config_hash_cache_invalidation_on_version_update(self) -> None:
        """TRAP-54: Publishing a new config_hash immediately invalidates cached assignments."""
        req = TrafficRoutingRequest(request_id="r1", unit_id="user_cache_1", request_ts=2000, layer_ids=("recall_layer",))
        first = self.bucketer.route_request(req, record_verdict=False)
        second = self.bucketer.route_request(req, record_verdict=False)
        self.assertFalse(first.assignments[0].cache_hit)
        self.assertTrue(second.assignments[0].cache_hit)
        old_hash = first.assignments[0].config_hash

        # Supersede with heavily shifted weights so only ctrl_recall is selected
        self.registry.publish_layer(
            PublishLayerCommand(
                layer_id="recall_layer",
                layer_name="Recall V2",
                layer_salt="salt-recall-v2",
                expected_version=1,
                effective_from=1000,
                effective_to=9000,
                fallback_arm_id="ctrl_recall",
                arms=(
                    BucketArmSpec("ctrl_recall", "control", 100.0, 1.0, {"k": 999}),
                    BucketArmSpec("treat_recall", "treatment", -100.0, 0.0, {"k": 1}),
                ),
                supersede_active=True,
            )
        )
        after_update = self.bucketer.route_request(req, record_verdict=False)
        self.assertFalse(after_update.assignments[0].cache_hit)
        self.assertNotEqual(after_update.assignments[0].config_hash, old_hash)
        self.assertEqual(after_update.assignments[0].assigned_arm, "ctrl_recall")
        self.assertGreaterEqual(self.bucketer.cache_stats().config_invalidations, 1)

    def test_trap_54_cache_invalidation_on_circuit_rollback(self) -> None:
        """TRAP-54: Circuit rollback changes config_hash and forces immediate fallback routing."""
        # Find a unit currently routed to treatment in recall_layer
        treat_unit = None
        for idx in range(100):
            uid = f"u_probe_{idx}"
            dec = self.bucketer.route_request(
                TrafficRoutingRequest(f"p_{idx}", uid, 2000, layer_ids=("recall_layer",)),
                record_verdict=False,
            )
            if dec.arm_for_layer("recall_layer") == "treat_recall":
                treat_unit = uid
                break
        self.assertIsNotNone(treat_unit)
        # Warm cache hit
        warm = self.bucketer.route_request(
            TrafficRoutingRequest("warm", treat_unit, 2000, layer_ids=("recall_layer",)),
            record_verdict=False,
        )
        self.assertTrue(warm.assignments[0].cache_hit)

        # Trip circuit in registry
        self.registry.apply_circuit_fallback(
            RollbackLayerCommand(layer_id="recall_layer", reason="SRM trip", tripped_ts=2100)
        )
        post = self.bucketer.route_request(
            TrafficRoutingRequest("post", treat_unit, 2105, layer_ids=("recall_layer",)),
            record_verdict=False,
        )
        self.assertFalse(post.assignments[0].cache_hit)
        self.assertEqual(post.assignments[0].assigned_arm, "ctrl_recall")
        self.assertEqual(post.assignments[0].circuit_state, "TRIPPED_FALLBACK")

    def test_ineligible_traffic_falls_back_to_control_without_polluting_cache(self) -> None:
        self.registry.publish_layer(
            PublishLayerCommand(
                layer_id="ios_only_layer",
                layer_name="iOS Only",
                layer_salt="salt-ios",
                expected_version=0,
                effective_from=1000,
                effective_to=9000,
                fallback_arm_id="ctrl_ios",
                arms=(
                    BucketArmSpec("ctrl_ios", "control", 0.0, 0.5),
                    BucketArmSpec("treat_ios", "treatment", 0.0, 0.5),
                ),
                targeting={
                    "policy_id": "ios_pol",
                    "rules": [{"field": "platform", "op": "eq", "value": "ios"}],
                },
            )
        )
        dec = self.bucketer.route_request(
            TrafficRoutingRequest("r_and", "u_and_1", 2000, platform="android", layer_ids=("ios_only_layer",)),
            record_verdict=False,
        )
        self.assertFalse(dec.assignments[0].eligible)
        self.assertEqual(dec.assignments[0].assigned_arm, "ctrl_ios")
        self.assertEqual(dec.assignments[0].reason_code, "RULE_MISMATCH")

    def test_routing_persists_verdicts_into_ledger(self) -> None:
        req = TrafficRoutingRequest(request_id="req_ledger_1", unit_id="u_ledger_1", request_ts=2000)
        dec = self.bucketer.route_request(req, record_verdict=True)
        self.assertEqual(len(dec.assignments), 2)
        verdicts = self.ledger.query_verdicts()
        self.assertEqual(len(verdicts), 2)
        self.assertEqual({v.layer_id for v in verdicts}, {"recall_layer", "rank_layer"})


if __name__ == "__main__":
    unittest.main()
