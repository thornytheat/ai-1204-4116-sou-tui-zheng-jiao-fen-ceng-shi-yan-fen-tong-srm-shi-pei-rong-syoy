"""Unit tests for M1 layer_config_registry (including TRAP-25 and TRAP-26)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from ortho_layer_breaker.core.exp_state_db import (
    ExpStateDatabase,
    InvalidTrafficPayloadError,
    ScheduleOverlapConflictError,
    StaleVersionConflictError,
)
from ortho_layer_breaker.layer_config_registry.contracts import (
    BucketArmSpec,
    PublishLayerCommand,
    RollbackLayerCommand,
)
from ortho_layer_breaker.layer_config_registry.service import LayerConfigRegistryService


class TestLayerConfigRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "registry.sqlite3"
        self.db = ExpStateDatabase(self.db_path)
        self.service = LayerConfigRegistryService(self.db)
        self.base_arms = (
            BucketArmSpec("ctrl", "control", 0.0, 0.5, {"top_k": 100}),
            BucketArmSpec("treat", "treatment", 0.0, 0.5, {"top_k": 150}),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish(
        self,
        layer_id: str = "recall_layer",
        expected_version: int = 0,
        start: int = 1000,
        end: int = 2000,
        supersede_active: bool = False,
        salt: str = "salt-v1",
    ):
        return self.service.publish_layer(
            PublishLayerCommand(
                layer_id=layer_id,
                layer_name="Recall Layer",
                layer_salt=salt,
                expected_version=expected_version,
                effective_from=start,
                effective_to=end,
                fallback_arm_id="ctrl",
                arms=self.base_arms,
                supersede_active=supersede_active,
                publish_ts=start,
            )
        )

    def test_wal_mode_and_initial_publish(self) -> None:
        self.assertEqual(self.db.journal_mode(), "wal")
        result = self._publish(expected_version=0, start=1000, end=2000)
        self.assertEqual(result.published.version, 1)
        self.assertEqual(result.previous_version, 0)
        self.assertEqual(len(result.published.config_hash), 24)
        active = self.service.get_active_layer("recall_layer", now_ts=1500)
        self.assertIsNotNone(active)
        self.assertEqual(active.version, 1)

    def test_trap_25_schedule_overlap_rejected_and_abutting_allowed(self) -> None:
        """TRAP-25: Overlapping effective window must fail, while abutting [2000, 3000) succeeds."""
        self._publish(expected_version=0, start=1000, end=2000)
        with self.assertRaises(ScheduleOverlapConflictError):
            self._publish(expected_version=1, start=1500, end=2500, supersede_active=False)

        # Adjacent half-open boundary [2000, 3000) does not overlap [1000, 2000)
        abutting = self._publish(expected_version=1, start=2000, end=3000, supersede_active=False)
        self.assertEqual(abutting.published.version, 2)
        self.assertEqual(self.service.get_active_layer("recall_layer", now_ts=1999).version, 1)
        self.assertEqual(self.service.get_active_layer("recall_layer", now_ts=2000).version, 2)

    def test_trap_26_optimistic_lock_rejects_stale_publish(self) -> None:
        """TRAP-26: Stale expected_version must raise StaleVersionConflictError without mutating state."""
        self._publish(expected_version=0, start=1000, end=2000)
        self._publish(expected_version=1, start=1000, end=2000, supersede_active=True, salt="salt-v2")

        with self.assertRaises(StaleVersionConflictError) as ctx:
            self._publish(expected_version=1, start=1000, end=2000, supersede_active=True, salt="salt-stale")
        self.assertEqual(ctx.exception.error_code, "STALE_VERSION_CONFLICT")
        self.assertEqual(self.service.get_active_layer("recall_layer").version, 2)

    def test_circuit_fallback_bumps_version_and_changes_config_hash(self) -> None:
        first = self._publish(expected_version=0, start=1000, end=5000).published
        prev_cfg, tripped_cfg = self.service.apply_circuit_fallback(
            RollbackLayerCommand(layer_id="recall_layer", reason="SRM p<1e-6", tripped_ts=1200)
        )
        self.assertEqual(prev_cfg.version, 1)
        self.assertEqual(tripped_cfg.version, 2)
        self.assertTrue(tripped_cfg.circuit_tripped)
        self.assertEqual(tripped_cfg.rollback_source_version, 1)
        self.assertNotEqual(first.config_hash, tripped_cfg.config_hash)
        self.assertEqual(len(tripped_cfg.arms), 1)
        self.assertEqual(tripped_cfg.arms[0].arm_id, "ctrl")

    def test_restore_historical_version_clears_tripped_flag(self) -> None:
        self._publish(expected_version=0, start=1000, end=5000)
        self.service.apply_circuit_fallback(
            RollbackLayerCommand(layer_id="recall_layer", reason="trip", tripped_ts=1200)
        )
        restored = self.service.restore_version("recall_layer", target_version=1, restore_ts=1600)
        self.assertEqual(restored.published.version, 3)
        self.assertFalse(restored.published.circuit_tripped)
        self.assertEqual(len(restored.published.arms), 2)

    def test_invalid_fallback_arm_and_inverted_window_rejected(self) -> None:
        with self.assertRaises(InvalidTrafficPayloadError):
            self.service.publish_layer(
                PublishLayerCommand(
                    layer_id="bad_layer",
                    layer_name="Bad",
                    layer_salt="salt",
                    expected_version=0,
                    effective_from=2000,
                    effective_to=2000,
                    fallback_arm_id="ctrl",
                    arms=self.base_arms,
                )
            )
        with self.assertRaises(InvalidTrafficPayloadError):
            self.service.publish_layer(
                PublishLayerCommand(
                    layer_id="bad_layer",
                    layer_name="Bad",
                    layer_salt="salt",
                    expected_version=0,
                    effective_from=1000,
                    effective_to=2000,
                    fallback_arm_id="missing_arm",
                    arms=self.base_arms,
                )
            )


if __name__ == "__main__":
    unittest.main()
