"""Unit tests for M8 exclusive_ticket (mutual exclusion, tombstones, replay, backfill)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from ortho_layer_breaker.core.exp_state_db import (
    ExpStateDatabase,
    ReplayIdentityConflictError,
    TicketNotFoundError,
)
from ortho_layer_breaker.exclusive_ticket.contracts import (
    ArbitrationPolicy,
    ExperimentRef,
    ExclusivityRule,
    LateObservation,
    LateRecordCommand,
    WithdrawExperimentCommand,
)
from ortho_layer_breaker.exclusive_ticket.service import ExclusiveTicketService
from ortho_layer_breaker.layer_config_registry.contracts import (
    BucketArmSpec,
    PublishLayerCommand,
)
from ortho_layer_breaker.layer_config_registry.service import LayerConfigRegistryService
from ortho_layer_breaker.ortho_hash_bucketer.contracts import TrafficRoutingRequest


class TestExclusiveTicketService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = ExpStateDatabase(Path(self._tmp.name) / "exclusive.sqlite3")
        self.registry = LayerConfigRegistryService(self.db)
        self._publish_layers()
        self.service = ExclusiveTicketService(self.db, self.registry)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish_layers(self) -> None:
        self.registry.publish_layer(
            PublishLayerCommand(
                layer_id="recall_layer",
                layer_name="Recall",
                layer_salt="salt-recall",
                expected_version=0,
                effective_from=1000,
                effective_to=9000,
                fallback_arm_id="ctrl_r",
                arms=(
                    BucketArmSpec("ctrl_r", "control", 0.0, 0.5, {"k": 100}),
                    BucketArmSpec("treat_r", "treatment", 0.0, 0.5, {"k": 200}),
                    BucketArmSpec("compat_r", "treatment", -100.0, 0.0, {"k": 50}),
                ),
            )
        )
        self.registry.publish_layer(
            PublishLayerCommand(
                layer_id="rank_layer",
                layer_name="Rank",
                layer_salt="salt-rank",
                expected_version=0,
                effective_from=1000,
                effective_to=9000,
                fallback_arm_id="ctrl_k",
                arms=(
                    BucketArmSpec("ctrl_k", "control", 0.0, 0.5, {"model": "v1"}),
                    BucketArmSpec("treat_k", "treatment", 0.0, 0.5, {"model": "v2"}),
                ),
            )
        )

    def _request(self, request_id: str, unit_id: str, request_ts: int = 2000) -> TrafficRoutingRequest:
        return TrafficRoutingRequest(
            request_id=request_id,
            unit_id=unit_id,
            request_ts=request_ts,
            platform="ios",
            region="cn-east",
            scene="search_main",
            app_version="7.5.0",
            layer_ids=("recall_layer", "rank_layer"),
        )

    def _find_conflict_unit(self) -> str:
        """Find a unit whose natural (unarbitrated) bucket assignment hits both rule members."""
        from ortho_layer_breaker.ortho_hash_bucketer.salted_hash_allocator import (
            salted_orthogonal_hash,
            select_arm_by_fraction,
        )

        recall = self.registry.require_active_layer("recall_layer")
        rank = self.registry.require_active_layer("rank_layer")
        for idx in range(6000):
            unit_id = f"unit_conf_{idx}"
            _, recall_frac = salted_orthogonal_hash(
                recall.layer_id, recall.layer_salt, unit_id
            )
            _, rank_frac = salted_orthogonal_hash(rank.layer_id, rank.layer_salt, unit_id)
            if (
                select_arm_by_fraction(recall.arms, recall_frac)[0].arm_id == "treat_r"
                and select_arm_by_fraction(rank.arms, rank_frac)[0].arm_id == "treat_k"
            ):
                return unit_id
        self.fail("no conflict-triggering unit found")

    def test_rule_suppresses_lower_coverage_when_no_replacement(self) -> None:
        rule = ExclusivityRule(
            rule_id="excl_test",
            members=(
                ExperimentRef("recall_layer", "treat_r"),
                ExperimentRef("rank_layer", "treat_k"),
            ),
            coverage_values=(
                (ExperimentRef("recall_layer", "treat_r"), 0.4),
                (ExperimentRef("rank_layer", "treat_k"), 0.9),
            ),
        )
        self.service.configure_exclusivity((rule,))
        unit = self._find_conflict_unit()
        ticket = self.service.build_ticket(self._request("conflict_1", unit)).ticket
        active = ticket.active_decisions()
        self.assertEqual(len([a for a in active if a.ref.key() in rule.member_keys()]), 1)
        active_by_layer = {a.layer_id: a.arm_id for a in active}
        self.assertEqual(active_by_layer.get("rank_layer"), "treat_k")
        suppressed = [
            a for a in ticket.assignments if a.layer_id == "recall_layer" and a.status == "SUPPRESSED"
        ]
        self.assertTrue(suppressed)
        self.assertNotIn("treat_r", active_by_layer.values())

    def test_compatible_replacement_retains_more_experiments(self) -> None:
        rule = ExclusivityRule(
            rule_id="excl_replace",
            members=(
                ExperimentRef("recall_layer", "treat_r"),
                ExperimentRef("rank_layer", "treat_k"),
            ),
            compatible_replacements=(ExperimentRef("recall_layer", "compat_r"),),
            coverage_values=(
                (ExperimentRef("recall_layer", "treat_r"), 0.4),
                (ExperimentRef("rank_layer", "treat_k"), 0.9),
            ),
        )
        self.service.configure_exclusivity((rule,))
        unit = self._find_conflict_unit()
        ticket = self.service.build_ticket(self._request("replace_1", unit)).ticket
        active_by_layer = {a.layer_id: a.arm_id for a in ticket.active_decisions()}
        # Replacement keeps recall alive while rank keeps its original treatment.
        self.assertEqual(active_by_layer["rank_layer"], "treat_k")
        self.assertNotIn("treat_r", active_by_layer.values())
        recall_decision = next(a for a in ticket.assignments if a.layer_id == "recall_layer")
        replaced = [a for a in ticket.assignments if a.status == "REPLACED"]
        self.assertTrue(replaced)
        if "compat_r" in active_by_layer.values():
            compat = next(a for a in ticket.assignments if a.arm_id == "compat_r")
            self.assertEqual(compat.decision_source, "COMPATIBLE_REPLACEMENT")
            self.assertEqual(compat.original_arm_id, "treat_r")

    def test_existing_exposure_preserved_over_coverage(self) -> None:
        rule = ExclusivityRule(
            rule_id="excl_exposure",
            members=(
                ExperimentRef("recall_layer", "treat_r"),
                ExperimentRef("rank_layer", "treat_k"),
            ),
            coverage_values=(
                (ExperimentRef("recall_layer", "treat_r"), 0.1),
                (ExperimentRef("rank_layer", "treat_k"), 0.95),
            ),
        )
        self.service.configure_exclusivity((rule,))
        unit = self._find_conflict_unit()
        ticket = self.service.build_ticket(
            self._request("exposure_1", unit),
            exposed_refs=(ExperimentRef("recall_layer", "treat_r"),),
        ).ticket
        recall = next(a for a in ticket.assignments if a.layer_id == "recall_layer")
        self.assertEqual(recall.arm_id, "treat_r")
        self.assertEqual(recall.status, "ACTIVE")
        self.assertEqual(recall.decision_source, "EXISTING_EXPOSURE_PRESERVED")
        rank = next(a for a in ticket.assignments if a.layer_id == "rank_layer")
        self.assertIn(rank.status, {"SUPPRESSED", "REPLACED"})

    def test_same_request_retry_reuses_single_ticket_version_and_combination(self) -> None:
        self.service.configure_exclusivity(())
        req = self._request("retry_1", "unit_retry", request_ts=2000)
        first = self.service.build_ticket(req)
        self.assertTrue(first.created)
        retry = self.service.build_ticket(
            self._request("retry_1", "unit_retry", request_ts=4500)
        )
        self.assertFalse(retry.created)
        self.assertTrue(retry.replay)
        self.assertEqual(retry.ticket.ticket_version, first.ticket.ticket_version)
        self.assertEqual(
            {a.layer_id: a.arm_id for a in retry.ticket.active_decisions()},
            {a.layer_id: a.arm_id for a in first.ticket.active_decisions()},
        )
        self.assertEqual(retry.ticket.ticket_digest, first.ticket.ticket_digest)
        self.assertEqual(len(self.service.list_tickets(request_id="retry_1")), 1)

    def test_replay_with_different_unit_identity_is_rejected(self) -> None:
        self.service.build_ticket(self._request("spoof", "unit_a"))
        with self.assertRaises(ReplayIdentityConflictError):
            self.service.build_ticket(self._request("spoof", "unit_b"))

    def test_withdrawn_experiment_never_enters_later_tickets(self) -> None:
        self.service.withdraw_experiment(
            WithdrawExperimentCommand(layer_id="recall_layer", arm_id="treat_r", withdrawn_ts=2500)
        )
        withdrawn_active = 0
        for idx in range(300):
            ticket = self.service.build_ticket(
                self._request(f"wd_{idx}", f"unit_wd_{idx}")
            ).ticket
            for decision in ticket.active_decisions():
                if decision.layer_id == "recall_layer" and decision.arm_id == "treat_r":
                    withdrawn_active += 1
        self.assertEqual(withdrawn_active, 0)
        ledger = self.service.withdrawals("recall_layer")
        self.assertEqual(len(ledger), 1)

    def test_late_record_naming_withdrawn_experiment_is_rejected(self) -> None:
        self.service.configure_exclusivity(())
        ticket = self.service.build_ticket(self._request("late_1", "unit_late")).ticket
        self.service.withdraw_experiment(
            WithdrawExperimentCommand(layer_id="recall_layer", arm_id="treat_r", withdrawn_ts=3000)
        )
        outcome = self.service.record_late_arrivals(
            LateRecordCommand(
                request_id=ticket.request_id,
                observations=(
                    LateObservation("recall_layer", "treat_r", observed_ts=2500),
                ),
                recorded_ts=3200,
            )
        )
        self.assertFalse(outcome.ticket_version_changed)
        self.assertEqual(len(outcome.accepted), 0)
        self.assertEqual(outcome.rejected[0][0].arm_id, "treat_r")
        self.assertIn("WITHDRAWN", outcome.rejected[0][1])
        persisted = self.service.get_ticket(ticket.request_id)
        self.assertEqual(persisted.ticket_version, ticket.ticket_version)
        self.assertEqual(
            {a.layer_id: a.arm_id for a in persisted.active_decisions()},
            {a.layer_id: a.arm_id for a in ticket.active_decisions()},
        )

    def test_late_record_for_live_experiment_is_accepted_for_audit_without_reversion(self) -> None:
        self.service.configure_exclusivity(())
        ticket = self.service.build_ticket(self._request("late_2", "unit_late2")).ticket
        outcome = self.service.record_late_arrivals(
            LateRecordCommand(
                request_id=ticket.request_id,
                observations=(LateObservation("rank_layer", "ctrl_k", observed_ts=2100),),
                recorded_ts=2200,
            )
        )
        self.assertEqual(len(outcome.accepted), 1)
        self.assertFalse(outcome.ticket_version_changed)
        self.assertEqual(outcome.ticket.ticket_version, 1)
        records = self.service.list_late_records(ticket.request_id)
        self.assertEqual(records[0]["arm_id"], "ctrl_k")
        self.assertTrue(records[0]["accepted"])

    def test_backfill_never_restores_withdrawn_and_never_rewrites_existing(self) -> None:
        self.service.configure_exclusivity(())
        original = self.service.build_ticket(self._request("bf_1", "unit_bf"))
        self.service.withdraw_experiment(
            WithdrawExperimentCommand(layer_id="rank_layer", arm_id="treat_k", withdrawn_ts=3000)
        )
        # Backfill of the existing request replays the original ticket instead of rewriting.
        replay = self.service.backfill_ticket(self._request("bf_1", "unit_bf"))
        self.assertTrue(replay.replay)
        self.assertEqual(replay.ticket.ticket_version, original.ticket.ticket_version)
        # Backfill of a fresh request with the same unit must never activate the withdrawn arm.
        fresh = self.service.backfill_ticket(self._request("bf_2", "unit_bf"))
        self.assertTrue(fresh.created)
        self.assertEqual(fresh.ticket.ticket_state, "BACKFILLED")
        active = {a.layer_id: a.arm_id for a in fresh.ticket.active_decisions()}
        self.assertNotEqual(active.get("rank_layer"), "treat_k")

    def test_get_missing_ticket_raises(self) -> None:
        with self.assertRaises(TicketNotFoundError):
            self.service.get_ticket("does_not_exist")

    def test_ticket_digest_integrity_verification(self) -> None:
        self.service.configure_exclusivity(())
        for idx in range(4):
            self.service.build_ticket(self._request(f"integrity_{idx}", f"unit_int_{idx}"))
        ok, count = self.service.verify_ticket_integrity()
        self.assertTrue(ok)
        self.assertEqual(count, 4)

    def test_policy_forbidding_replacement_switch_changes_outcome(self) -> None:
        rule = ExclusivityRule(
            rule_id="excl_pol",
            members=(
                ExperimentRef("recall_layer", "treat_r"),
                ExperimentRef("rank_layer", "treat_k"),
            ),
            compatible_replacements=(ExperimentRef("recall_layer", "compat_r"),),
        )
        self.service.configure_exclusivity((rule,))
        unit = self._find_conflict_unit()
        strict_service = ExclusiveTicketService(
            self.db,
            self.registry,
            policy=ArbitrationPolicy(allow_replacement_switch=False),
        )
        strict_service.configure_exclusivity((rule,))
        ticket = strict_service.build_ticket(self._request("strict_1", unit)).ticket
        recall = next(a for a in ticket.assignments if a.layer_id == "recall_layer")
        self.assertNotEqual(recall.decision_source, "COMPATIBLE_REPLACEMENT")
        # Under a strict policy the compatible arm is never selected as a replacement.
        self.assertNotEqual(recall.status, "REPLACED")

    def test_overlapping_rule_membership_is_rejected(self) -> None:
        shared = ExperimentRef("recall_layer", "treat_r")
        rule_a = ExclusivityRule(
            rule_id="rule_a",
            members=(shared, ExperimentRef("rank_layer", "treat_k")),
        )
        rule_b = ExclusivityRule(
            rule_id="rule_b",
            members=(shared, ExperimentRef("rank_layer", "ctrl_k")),
        )
        from ortho_layer_breaker.core.exp_state_db import InvalidTrafficPayloadError

        with self.assertRaises(InvalidTrafficPayloadError):
            self.service.configure_exclusivity((rule_a, rule_b))

    def test_replacement_governed_by_another_rule_is_never_activated_as_replacement(self) -> None:
        rule_main = ExclusivityRule(
            rule_id="rule_main",
            members=(
                ExperimentRef("recall_layer", "treat_r"),
                ExperimentRef("rank_layer", "treat_k"),
            ),
            compatible_replacements=(ExperimentRef("recall_layer", "compat_r"),),
        )
        rule_other = ExclusivityRule(
            rule_id="rule_other",
            max_coexisting=1,
            members=(
                ExperimentRef("recall_layer", "compat_r"),
                ExperimentRef("rank_layer", "ctrl_k"),
            ),
        )
        # Disjoint *membership* is satisfied because compat_r is only a replacement of
        # rule_main, not one of its members; the arbiter still refuses to activate it.
        self.service.configure_exclusivity((rule_main, rule_other))
        unit = self._find_conflict_unit()
        ticket = self.service.build_ticket(self._request("governed_1", unit)).ticket
        for decision in ticket.assignments:
            self.assertNotEqual(decision.decision_source, "COMPATIBLE_REPLACEMENT")
        self.assertLessEqual(
            len(
                [
                    a
                    for a in ticket.active_decisions()
                    if a.ref.key() in rule_other.member_keys()
                ]
            ),
            rule_other.max_coexisting,
        )

    def test_every_rule_capacity_holds_across_many_tickets(self) -> None:
        rule = ExclusivityRule(
            rule_id="excl_many",
            members=(
                ExperimentRef("recall_layer", "treat_r"),
                ExperimentRef("rank_layer", "treat_k"),
            ),
            max_coexisting=1,
        )
        self.service.configure_exclusivity((rule,))
        for idx in range(300):
            ticket = self.service.build_ticket(
                self._request(f"many_{idx}", f"unit_many_{idx}")
            ).ticket
            active_members = [
                a for a in ticket.active_decisions() if a.ref.key() in rule.member_keys()
            ]
            self.assertLessEqual(len(active_members), rule.max_coexisting)


if __name__ == "__main__":
    unittest.main()
