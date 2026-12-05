"""Unit tests for M7 exp_verdict_ledger."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from ortho_layer_breaker.core.exp_state_db import ExpStateDatabase
from ortho_layer_breaker.exp_verdict_ledger.contracts import (
    RoutingVerdictEntry,
    VerdictQueryFilter,
)
from ortho_layer_breaker.exp_verdict_ledger.service import ExpVerdictLedgerService


class TestExpVerdictLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ledger.sqlite3"
        self.db = ExpStateDatabase(self.db_path)
        self.ledger = ExpVerdictLedgerService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_idempotent_routing_verdict_recording_and_filtering(self) -> None:
        entry1 = RoutingVerdictEntry(
            decision_id="req_1:recall_layer:v1",
            request_id="req_1",
            unit_id="u_1",
            layer_id="recall_layer",
            config_version=1,
            config_hash="hash_v1",
            assigned_arm="treat_a",
            bucket_slot=4210,
            eligible=True,
            circuit_state="CLOSED",
            reason_code="HASH_BUCKET_ASSIGNED",
            created_ts=2000,
        )
        entry2 = RoutingVerdictEntry(
            decision_id="req_2:rank_layer:v2",
            request_id="req_2",
            unit_id="u_1",
            layer_id="rank_layer",
            config_version=2,
            config_hash="hash_v2",
            assigned_arm="ctrl_gbdt",
            bucket_slot=1280,
            eligible=True,
            circuit_state="TRIPPED_FALLBACK",
            reason_code="CIRCUIT_BREAKER_FALLBACK",
            created_ts=2100,
        )
        inserted = self.ledger.record_routing_batch([entry1, entry2])
        duplicate = self.ledger.record_routing_verdict(entry1)
        self.assertEqual(inserted, 2)
        self.assertEqual(duplicate, 0)

        tripped_only = self.ledger.query_verdicts(VerdictQueryFilter(circuit_state="TRIPPED_FALLBACK"))
        self.assertEqual(len(tripped_only), 1)
        self.assertEqual(tripped_only[0].layer_id, "rank_layer")

    def test_hash_chained_circuit_audit_verification(self) -> None:
        e1 = self.ledger.record_circuit_transition(
            trip_id="trip_1",
            layer_id="rank_layer",
            action="TRIP_FALLBACK",
            prev_version=1,
            new_version=2,
            fallback_arm_id="ctrl_gbdt",
            chi2_stat=142.5,
            p_value=1e-12,
            trigger_reason="SRM_DETECTED",
            created_ts=2100,
        )
        e2 = self.ledger.record_circuit_transition(
            trip_id="reset_1",
            layer_id="rank_layer",
            action="RESET_RECOVERED",
            prev_version=2,
            new_version=3,
            fallback_arm_id="ctrl_gbdt",
            chi2_stat=0.0,
            p_value=1.0,
            trigger_reason="verified_fix",
            created_ts=2600,
        )
        self.assertEqual(e2.prev_digest, e1.entry_digest)
        ok, count = self.ledger.verify_chain()
        self.assertTrue(ok)
        self.assertEqual(count, 2)

    def test_tampered_audit_row_detected_by_verify_chain(self) -> None:
        self.ledger.record_circuit_transition(
            trip_id="trip_tamper",
            layer_id="recall_layer",
            action="TRIP_FALLBACK",
            prev_version=1,
            new_version=2,
            fallback_arm_id="ctrl",
            chi2_stat=88.0,
            p_value=1e-9,
            trigger_reason="SRM_DETECTED",
            created_ts=2200,
        )
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE circuit_audit_log SET trigger_reason = 'FORGED' WHERE trip_id = 'trip_tamper'"
            )
        ok, count = self.ledger.verify_chain()
        self.assertFalse(ok)
        self.assertEqual(count, 1)

    def test_layer_health_summary_aggregates_routing_and_trips(self) -> None:
        self.ledger.record_routing_batch(
            [
                RoutingVerdictEntry("d1", "r1", "u1", "rank_layer", 1, "h1", "treat", 100, True, "CLOSED", "OK", 1000),
                RoutingVerdictEntry("d2", "r2", "u2", "rank_layer", 2, "h2", "ctrl", 200, True, "TRIPPED_FALLBACK", "CB", 1100),
            ]
        )
        self.ledger.record_circuit_transition(
            trip_id="t1",
            layer_id="rank_layer",
            action="TRIP_FALLBACK",
            prev_version=1,
            new_version=2,
            fallback_arm_id="ctrl",
            chi2_stat=55.0,
            p_value=1e-8,
            trigger_reason="SRM",
            created_ts=1050,
        )
        summaries = self.ledger.summarize_layer_health()
        self.assertEqual(len(summaries), 1)
        summary = summaries[0]
        self.assertEqual(summary.total_routed, 2)
        self.assertEqual(summary.fallback_routed, 1)
        self.assertEqual(summary.trip_events, 1)
        self.assertEqual(summary.latest_circuit_state, "TRIPPED_FALLBACK")

    def test_atomic_audit_manifest_export(self) -> None:
        self.ledger.record_circuit_transition(
            trip_id="trip_exp",
            layer_id="rerank_layer",
            action="TRIP_FALLBACK",
            prev_version=1,
            new_version=2,
            fallback_arm_id="ctrl_mmr",
            chi2_stat=64.0,
            p_value=1e-10,
            trigger_reason="SRM_DETECTED",
            created_ts=3000,
        )
        out_file = Path(self._tmp.name) / "audit_manifest.json"
        payload = self.ledger.export_audit_manifest(out_file)
        self.assertTrue(out_file.is_file())
        parsed = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertTrue(parsed["chain_verified"])
        self.assertEqual(parsed["circuit_audit_count"], 1)
        self.assertEqual(payload["circuit_audit_count"], 1)


if __name__ == "__main__":
    unittest.main()
