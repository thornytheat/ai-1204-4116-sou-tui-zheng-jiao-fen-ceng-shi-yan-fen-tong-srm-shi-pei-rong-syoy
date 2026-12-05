"""End-to-end tests covering cross-module SQLite WAL rollback propagation, API dispatch, and CLI."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from ortho_layer_breaker.api import ExpBreakerRuntime, dispatch_exp_api
from ortho_layer_breaker.cli import (
    run_degraded_scenario,
    run_demo_scenario,
    run_exclusive_scenario,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "configs" / "ortho_layers.json"


class TestE2EOrthoLayerBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.runtime = ExpBreakerRuntime(db_path=self.db_path, config_path=CONFIG_PATH)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_api_healthz_and_routes_catalog(self) -> None:
        status, health = dispatch_exp_api(self.runtime, "GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["journal_mode"], "wal")
        self.assertEqual(health["active_layer_count"], 3)

        r_status, routes = dispatch_exp_api(self.runtime, "GET", "/routes")
        self.assertEqual(r_status, 200)
        paths = {item["path"] for item in routes["routes"]}
        self.assertIn("/api/layers/publish", paths)
        self.assertIn("/api/route", paths)
        self.assertIn("/api/srm/evaluate", paths)
        self.assertIn("/api/verdicts", paths)

    def test_api_end_to_end_srm_trip_propagates_to_bucketer_and_ledger(self) -> None:
        # Step 1: find an eligible unit assigned to a treatment arm in rank_layer
        target_unit = None
        for idx in range(120):
            uid = f"e2e_user_{idx}"
            status, body = dispatch_exp_api(
                self.runtime,
                "POST",
                "/api/route",
                json.dumps(
                    {
                        "request_id": f"e2e_req_{idx}",
                        "unit_id": uid,
                        "request_ts": 1740000500,
                        "platform": "ios",
                        "region": "cn-east",
                        "scene": "search_main",
                        "app_version": "7.5.0",
                        "layer_ids": ["rank_layer"],
                    }
                ).encode("utf-8"),
            )
            self.assertEqual(status, 200)
            assignment = body["decision"]["assignments"][0]
            if assignment["eligible"] and assignment["arm_role"] == "treatment":
                target_unit = uid
                break
        self.assertIsNotNone(target_unit)

        # Warm bucketer cache for target_unit
        status, cached_body = dispatch_exp_api(
            self.runtime,
            "POST",
            "/api/route",
            json.dumps(
                {
                    "request_id": "e2e_warm_req",
                    "unit_id": target_unit,
                    "request_ts": 1740000510,
                    "platform": "ios",
                    "region": "cn-east",
                    "scene": "search_main",
                    "app_version": "7.5.0",
                    "layer_ids": ["rank_layer"],
                }
            ).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertTrue(cached_body["decision"]["assignments"][0]["cache_hit"])

        # Step 2: trigger SRM evaluation via API -> trips circuit breaker in WAL
        srm_status, srm_body = dispatch_exp_api(
            self.runtime,
            "POST",
            "/api/srm/evaluate",
            json.dumps(
                {
                    "layer_id": "rank_layer",
                    "observed_counts": {
                        "control_gbdt_v4": 6500,
                        "treat_dcn_v2": 2400,
                        "treat_din_seq": 1100,
                    },
                    "evaluated_ts": 1740000600,
                    "auto_trip": True,
                }
            ).encode("utf-8"),
        )
        self.assertEqual(srm_status, 200)
        self.assertTrue(srm_body["srm_report"]["srm_detected"])
        self.assertEqual(srm_body["circuit_outcome"]["action"], "TRIPPED_TO_FALLBACK")

        # Step 3: re-route same unit -> cache invalidates and routes to fallback control
        post_status, post_body = dispatch_exp_api(
            self.runtime,
            "POST",
            "/api/route",
            json.dumps(
                {
                    "request_id": "e2e_post_trip",
                    "unit_id": target_unit,
                    "request_ts": 1740000610,
                    "platform": "ios",
                    "region": "cn-east",
                    "scene": "search_main",
                    "app_version": "7.5.0",
                    "layer_ids": ["rank_layer"],
                }
            ).encode("utf-8"),
        )
        self.assertEqual(post_status, 200)
        post_assign = post_body["decision"]["assignments"][0]
        self.assertFalse(post_assign["cache_hit"])
        self.assertEqual(post_assign["assigned_arm"], "control_gbdt_v4")
        self.assertEqual(post_assign["circuit_state"], "TRIPPED_FALLBACK")

        # Step 4: verify audit ledger reflects trip and fallback verdicts with intact hash chain
        v_status, verdicts_body = dispatch_exp_api(self.runtime, "GET", "/api/verdicts?layer_id=rank_layer")
        self.assertEqual(v_status, 200)
        self.assertTrue(verdicts_body["ledger"]["chain_verified"])
        self.assertEqual(verdicts_body["ledger"]["circuit_audit_count"], 1)

    def test_api_publish_conflict_returns_409(self) -> None:
        stale_payload = {
            "layer_id": "recall_layer",
            "layer_name": "Stale Recall",
            "layer_salt": "salt-stale",
            "expected_version": 0,
            "effective_from": 1767225600,
            "effective_to": 1770000000,
            "fallback_arm_id": "control_ann_v1",
            "arms": [
                {"arm_id": "control_ann_v1", "arm_role": "control", "log_weight": 0.0, "target_ratio": 0.5},
                {"arm_id": "treat_hnsw_dual", "arm_role": "treatment", "log_weight": 0.0, "target_ratio": 0.5},
            ],
        }
        status, body = dispatch_exp_api(
            self.runtime,
            "POST",
            "/api/layers/publish",
            json.dumps(stale_payload).encode("utf-8"),
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error_code"], "STALE_VERSION_CONFLICT")

    def test_cli_demo_scenario_succeeds_with_rollback_and_cache_invalidation(self) -> None:
        report = run_demo_scenario()
        self.assertEqual(report["scenario"], "demo")
        self.assertEqual(report["journal_mode"], "wal")
        self.assertEqual(report["healthy_srm"]["status"], "HEALTHY")
        self.assertEqual(report["imbalance_rollback"]["trip_action"], "TRIPPED_TO_FALLBACK")
        self.assertEqual(report["imbalance_rollback"]["post_trip_assigned_arm"], "control_gbdt_v4")
        self.assertGreaterEqual(report["imbalance_rollback"]["cache_invalidations"], 1)
        self.assertTrue(report["audit_chain_verified"])

    def test_cli_degraded_scenario_exercises_all_defensive_guards(self) -> None:
        report = run_degraded_scenario()
        self.assertEqual(report["scenario"], "degraded")
        self.assertTrue(report["trap_26_stale_publish_rejected"])
        self.assertTrue(report["trap_25_overlap_rejected"])
        self.assertTrue(report["targeting_leakage_rejected"])
        self.assertAlmostEqual(report["trap_31_extreme_probabilities"]["control_base"], 0.5, places=5)
        self.assertEqual(report["trap_23_42_join_diagnostics"]["rejected_pre_exposure_leakage"], 1)
        self.assertEqual(report["trap_23_42_join_diagnostics"]["rejected_boundary_expired"], 1)
        self.assertEqual(report["trap_23_42_join_diagnostics"]["rejected_future_cutoff_events"], 1)
        self.assertEqual(report["trap_43_zero_exposure_status"], "CRITICAL_ZERO_EXPOSURE")
        self.assertEqual(report["trap_43_zero_traffic_status"], "ZERO_TRAFFIC")
        self.assertTrue(report["audit_chain_verified"])

    def test_cli_exclusive_scenario_resolves_conflicts_and_tombstones(self) -> None:
        report = run_exclusive_scenario()
        self.assertEqual(report["scenario"], "exclusive")
        self.assertTrue(report["conflict_ticket"]["suppressed_any"])
        self.assertIn("rerank_vs_rank_budget", report["rules"])
        self.assertTrue(report["post_withdraw_active_excluded"])
        self.assertEqual(len(report["late_record"]["rejected"]), 1)
        self.assertIn("WITHDRAWN", report["late_record"]["rejected"][0]["reason"])
        self.assertFalse(report["late_record"]["ticket_version_changed"])
        self.assertTrue(report["retry_replay_same_ticket"])
        self.assertTrue(report["ticket_integrity_verified"])

    def test_api_exclusive_route_replay_and_withdrawal_flow(self) -> None:
        payload = {
            "request_id": "api_excl_1",
            "unit_id": "api_unit_1",
            "request_ts": 1740000100,
            "platform": "ios",
            "region": "cn-east",
            "scene": "search_main",
            "app_version": "7.5.2",
            "layer_ids": ["rank_layer", "rerank_layer"],
        }
        status, body = dispatch_exp_api(
            self.runtime, "POST", "/api/exclusive/route", json.dumps(payload).encode("utf-8")
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["created"])
        ticket = body["ticket"]
        self.assertEqual(len(ticket["active_combinations"]), 2)

        retried_status, retried_body = dispatch_exp_api(
            self.runtime,
            "POST",
            "/api/exclusive/route",
            json.dumps({**payload, "request_ts": 1740000900}).encode("utf-8"),
        )
        self.assertEqual(retried_status, 200)
        self.assertFalse(retried_body["created"])
        self.assertTrue(retried_body["replay"])
        self.assertEqual(retried_body["ticket"]["ticket_version"], ticket["ticket_version"])
        self.assertEqual(
            retried_body["ticket"]["ticket_digest"], ticket["ticket_digest"]
        )

        withdraw_status, withdraw_body = dispatch_exp_api(
            self.runtime,
            "POST",
            "/api/exclusive/withdraw",
            json.dumps(
                {"layer_id": "rerank_layer", "arm_id": "treat_dpp_05", "withdrawn_ts": 1740000200}
            ).encode("utf-8"),
        )
        self.assertEqual(withdraw_status, 201)
        self.assertEqual(withdraw_body["status"], "withdrawn")

        late_status, late_body = dispatch_exp_api(
            self.runtime,
            "POST",
            "/api/exclusive/late-records",
            json.dumps(
                {
                    "request_id": "api_excl_1",
                    "observations": [
                        {"layer_id": "rerank_layer", "arm_id": "treat_dpp_05", "observed_ts": 1740000300}
                    ],
                    "recorded_ts": 1740000400,
                }
            ).encode("utf-8"),
        )
        self.assertEqual(late_status, 200)
        self.assertEqual(len(late_body["accepted"]), 0)
        self.assertEqual(len(late_body["rejected"]), 1)
        self.assertFalse(late_body["ticket_version_changed"])

        get_status, get_body = dispatch_exp_api(
            self.runtime, "GET", "/api/exclusive/ticket?request_id=api_excl_1"
        )
        self.assertEqual(get_status, 200)
        self.assertEqual(get_body["ticket"]["ticket_version"], 1)
        self.assertEqual(len(get_body["late_records"]), 1)

        missing_status, missing_body = dispatch_exp_api(
            self.runtime, "GET", "/api/exclusive/ticket?request_id=missing"
        )
        self.assertEqual(missing_status, 404)
        self.assertEqual(missing_body["error_code"], "TICKET_NOT_FOUND")

    def test_api_exclusive_identity_spoof_returns_409(self) -> None:
        base = {
            "request_id": "api_spoof_1",
            "unit_id": "api_spoof_unit_a",
            "request_ts": 1740000100,
        }
        dispatch_exp_api(self.runtime, "POST", "/api/exclusive/route", json.dumps(base).encode("utf-8"))
        status, body = dispatch_exp_api(
            self.runtime,
            "POST",
            "/api/exclusive/route",
            json.dumps({**base, "unit_id": "api_spoof_unit_b"}).encode("utf-8"),
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error_code"], "REPLAY_IDENTITY_CONFLICT")


if __name__ == "__main__":
    unittest.main()
