"""Unit tests for M6 circuit_rollback_switch."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from ortho_layer_breaker.circuit_rollback_switch.contracts import (
    CircuitBreakerPolicy,
    CircuitResetCommand,
)
from ortho_layer_breaker.circuit_rollback_switch.service import CircuitRollbackSwitchService
from ortho_layer_breaker.core.exp_state_db import (
    CircuitBreakerStateError,
    ExpStateDatabase,
)
from ortho_layer_breaker.exp_verdict_ledger.service import ExpVerdictLedgerService
from ortho_layer_breaker.layer_config_registry.contracts import (
    BucketArmSpec,
    PublishLayerCommand,
)
from ortho_layer_breaker.layer_config_registry.service import LayerConfigRegistryService
from ortho_layer_breaker.srm_chisq_monitor.service import SrmChisqMonitorService


class TestCircuitRollbackSwitch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = ExpStateDatabase(Path(self._tmp.name) / "breaker.sqlite3")
        self.registry = LayerConfigRegistryService(self.db)
        self.srm = SrmChisqMonitorService()
        self.ledger = ExpVerdictLedgerService(self.db)
        self.breaker = CircuitRollbackSwitchService(
            db=self.db,
            registry=self.registry,
            srm_monitor=self.srm,
            ledger=self.ledger,
            policy=CircuitBreakerPolicy(consecutive_breaches_to_trip=1, cooldown_seconds=300),
        )
        self.registry.publish_layer(
            PublishLayerCommand(
                layer_id="rank_layer",
                layer_name="Rank Layer",
                layer_salt="rank-salt",
                expected_version=0,
                effective_from=1000,
                effective_to=9000,
                fallback_arm_id="ctrl_gbdt",
                arms=(
                    BucketArmSpec("ctrl_gbdt", "control", 0.0, 0.5),
                    BucketArmSpec("treat_dcn", "treatment", 0.0, 0.5),
                ),
            )
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_healthy_srm_keeps_circuit_closed(self) -> None:
        report, outcome = self.breaker.evaluate_srm_and_enforce(
            layer_id="rank_layer",
            observed_counts={"ctrl_gbdt": 1020, "treat_dcn": 980},
            evaluated_ts=2000,
        )
        self.assertFalse(report.srm_detected)
        self.assertFalse(outcome.tripped_now)
        self.assertEqual(outcome.action, "NOOP_HEALTHY")
        self.assertEqual(self.breaker.get_state("rank_layer").state, "CLOSED")

    def test_srm_breach_trips_circuit_updates_registry_and_records_audit(self) -> None:
        report, outcome = self.breaker.evaluate_srm_and_enforce(
            layer_id="rank_layer",
            observed_counts={"ctrl_gbdt": 1600, "treat_dcn": 400},
            evaluated_ts=2100,
        )
        self.assertTrue(report.srm_detected)
        self.assertTrue(outcome.tripped_now)
        self.assertEqual(outcome.action, "TRIPPED_TO_FALLBACK")
        self.assertEqual(outcome.previous_version, 1)
        self.assertEqual(outcome.new_version, 2)

        active = self.registry.require_active_layer("rank_layer")
        self.assertTrue(active.circuit_tripped)
        self.assertEqual(active.version, 2)
        audits = self.ledger.query_circuit_audits(layer_id="rank_layer")
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0].action, "TRIP_FALLBACK")

    def test_consecutive_breach_threshold_and_zero_exposure_instant_trip(self) -> None:
        strict_policy = CircuitBreakerPolicy(
            consecutive_breaches_to_trip=2,
            cooldown_seconds=300,
            zero_exposure_instant_trip=True,
        )
        # First ordinary SRM breach does not trip when threshold=2
        _, first = self.breaker.evaluate_srm_and_enforce(
            layer_id="rank_layer",
            observed_counts={"ctrl_gbdt": 1500, "treat_dcn": 500},
            breaker_policy=strict_policy,
            evaluated_ts=2200,
        )
        self.assertFalse(first.tripped_now)
        self.assertEqual(first.action, "BREACH_RECORDED_PENDING_TRIP")
        self.assertEqual(first.state_snapshot.consecutive_breaches, 1)

        # Zero-exposure critical condition trips immediately even with threshold=2
        _, second = self.breaker.evaluate_srm_and_enforce(
            layer_id="rank_layer",
            observed_counts={"ctrl_gbdt": 1000, "treat_dcn": 0},
            breaker_policy=strict_policy,
            evaluated_ts=2210,
        )
        self.assertTrue(second.tripped_now)
        self.assertEqual(second.state_snapshot.state, "TRIPPED_FALLBACK")

    def test_repeated_srm_while_tripped_is_idempotent(self) -> None:
        self.breaker.evaluate_srm_and_enforce(
            layer_id="rank_layer",
            observed_counts={"ctrl_gbdt": 1700, "treat_dcn": 300},
            evaluated_ts=2300,
        )
        _, repeat = self.breaker.evaluate_srm_and_enforce(
            layer_id="rank_layer",
            observed_counts={"ctrl_gbdt": 1700, "treat_dcn": 300},
            evaluated_ts=2310,
        )
        self.assertFalse(repeat.tripped_now)
        self.assertTrue(repeat.already_tripped)
        self.assertEqual(repeat.action, "ALREADY_TRIPPED")
        self.assertEqual(self.registry.require_active_layer("rank_layer").version, 2)

    def test_cooldown_guards_reset_and_recovery_restores_original_version(self) -> None:
        self.breaker.evaluate_srm_and_enforce(
            layer_id="rank_layer",
            observed_counts={"ctrl_gbdt": 1700, "treat_dcn": 300},
            evaluated_ts=2400,
        )
        with self.assertRaises(CircuitBreakerStateError):
            self.breaker.reset_circuit(
                CircuitResetCommand(layer_id="rank_layer", restore_version=1, now_ts=2500, force=False)
            )
        recovered = self.breaker.reset_circuit(
            CircuitResetCommand(layer_id="rank_layer", restore_version=1, now_ts=2750, force=False)
        )
        self.assertEqual(recovered.action, "RESET_TO_ACTIVE")
        self.assertEqual(recovered.state_snapshot.state, "CLOSED")
        active = self.registry.require_active_layer("rank_layer")
        self.assertFalse(active.circuit_tripped)
        self.assertEqual(active.version, 3)


if __name__ == "__main__":
    unittest.main()
