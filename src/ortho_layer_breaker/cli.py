"""Command-line interface for ortho_layer_breaker experimentation operations."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

from ortho_layer_breaker.api import ExpBreakerRuntime
from ortho_layer_breaker.core.exp_state_db import (
    ScheduleOverlapConflictError,
    StaleVersionConflictError,
    TargetingLeakageError,
    read_json_file,
)
from ortho_layer_breaker.layer_config_registry.contracts import (
    BucketArmSpec,
    PublishLayerCommand,
)
from ortho_layer_breaker.ortho_hash_bucketer.contracts import TrafficRoutingRequest
from ortho_layer_breaker.srm_chisq_monitor.contracts import SrmThresholdPolicy


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_config_path() -> Path:
    return _project_root() / "configs" / "ortho_layers.json"


def _sample_data_path(filename: str) -> Path:
    return _project_root() / "sample_data" / filename


def run_demo_scenario(db_path: str | Path | None = None) -> dict[str, Any]:
    """Execute clean multi-layer routing, causal join, SRM detection, and automatic rollback."""
    temp_ctx = tempfile.TemporaryDirectory() if db_path is None else None
    resolved_db = Path(temp_ctx.name) / "demo.sqlite3" if temp_ctx is not None else Path(db_path)
    try:
        runtime = ExpBreakerRuntime(db_path=resolved_db, config_path=_default_config_path())
        traffic_fixture = read_json_file(_sample_data_path("ortho_experiment_traffic.json"))
        rollback_fixture = read_json_file(_sample_data_path("srm_imbalance_rollback.json"))

        routed_decisions = []
        for req_raw in traffic_fixture["requests"]:
            decision = runtime.bucketer.route_request(TrafficRoutingRequest.from_dict(req_raw))
            routed_decisions.append(decision.to_dict())

        # Re-route first request to prove cache hit before rollback
        first_req = TrafficRoutingRequest.from_dict(traffic_fixture["requests"][0])
        cached_repeat = runtime.bucketer.route_request(first_req, record_verdict=False)
        pre_trip_cache_hits = runtime.bucketer.cache_stats().cache_hits

        join_outcome = runtime.joiner.join_from_dicts(
            raw_exposures=traffic_fixture["exposures"],
            raw_events=traffic_fixture["events"],
            attr_window_sec=int(traffic_fixture.get("attr_window_sec", 1800)),
            cutoff_ts=int(traffic_fixture["cutoff_ts"]),
        )
        observed_by_layer = runtime.joiner.observed_counts_by_layer(join_outcome)

        healthy_layer = rollback_fixture["healthy_check"]["layer_id"]
        healthy_report, healthy_trip = runtime.breaker.evaluate_srm_and_enforce(
            layer_id=healthy_layer,
            observed_counts=rollback_fixture["healthy_check"]["observed_counts"],
            evaluated_ts=int(rollback_fixture["healthy_check"]["evaluated_ts"]),
        )

        skewed_layer = rollback_fixture["imbalance_trip"]["layer_id"]
        srm_report, trip_outcome = runtime.breaker.evaluate_srm_and_enforce(
            layer_id=skewed_layer,
            observed_counts=rollback_fixture["imbalance_trip"]["observed_counts"],
            evaluated_ts=int(rollback_fixture["imbalance_trip"]["evaluated_ts"]),
        )

        # Immediately route the same unit after SRM rollback; cache must invalidate via config_hash
        post_trip_req = TrafficRoutingRequest(
            request_id="req_post_trip_verify",
            unit_id=first_req.unit_id,
            request_ts=int(rollback_fixture["imbalance_trip"]["evaluated_ts"]) + 5,
            platform=first_req.platform,
            region=first_req.region,
            scene=first_req.scene,
            app_version=first_req.app_version,
        )
        post_trip_decision = runtime.bucketer.route_request(post_trip_req)
        post_trip_arm = post_trip_decision.arm_for_layer(skewed_layer)
        ledger_snapshot = runtime.ledger.build_snapshot()

        return {
            "scenario": "demo",
            "journal_mode": runtime.db.journal_mode(),
            "active_layers": [layer.layer_id for layer in runtime.registry.list_active_layers()],
            "routed_count": len(routed_decisions),
            "pre_trip_cache_hits": pre_trip_cache_hits,
            "repeat_cache_hit_layers": [a.layer_id for a in cached_repeat.assignments if a.cache_hit],
            "join_diagnostics": join_outcome.diagnostics.to_dict() if join_outcome.diagnostics else {},
            "join_observed_layers": observed_by_layer,
            "healthy_srm": {
                "layer_id": healthy_layer,
                "status": healthy_report.status,
                "p_value": round(healthy_report.p_value, 6),
                "action": healthy_trip.action,
            },
            "imbalance_rollback": {
                "layer_id": skewed_layer,
                "srm_status": srm_report.status,
                "chi2_stat": round(srm_report.chi2_stat, 4),
                "p_value": srm_report.p_value,
                "trip_action": trip_outcome.action,
                "new_version": trip_outcome.new_version,
                "new_config_hash": trip_outcome.new_config_hash,
                "post_trip_assigned_arm": post_trip_arm,
                "cache_invalidations": runtime.bucketer.cache_stats().config_invalidations,
            },
            "audit_chain_verified": ledger_snapshot.chain_verified,
            "circuit_audit_count": len(ledger_snapshot.circuit_audits),
        }
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def run_degraded_scenario(db_path: str | Path | None = None) -> dict[str, Any]:
    """Execute dirty/degraded fixture covering TRAP-23/25/26/31/42/43/54 defensive handling."""
    temp_ctx = tempfile.TemporaryDirectory() if db_path is None else None
    resolved_db = Path(temp_ctx.name) / "degraded.sqlite3" if temp_ctx is not None else Path(db_path)
    try:
        runtime = ExpBreakerRuntime(db_path=resolved_db, config_path=_default_config_path())
        fixture = read_json_file(_sample_data_path("degraded_anomalies.json"))

        # 1. TRAP-26 stale version publish rejection
        stale_rejected = False
        stale_error = ""
        try:
            runtime.registry.publish_from_dict(fixture["stale_publish"])
        except StaleVersionConflictError as exc:
            stale_rejected = True
            stale_error = exc.error_code

        # 2. TRAP-25 overlapping schedule window rejection
        overlap_rejected = False
        overlap_error = ""
        try:
            runtime.registry.publish_from_dict(fixture["overlapping_schedule_publish"])
        except ScheduleOverlapConflictError as exc:
            overlap_rejected = True
            overlap_error = exc.error_code

        # 3. Post-assignment targeting leakage rejection
        leak_rejected = False
        leak_error = ""
        try:
            runtime.targeting.validate_policy(fixture["leakage_targeting_policy"])
        except TargetingLeakageError as exc:
            leak_rejected = True
            leak_error = exc.error_code

        # 4. TRAP-31 extreme log-weight allocation (+1200 / -1200)
        extreme_raw = fixture["extreme_log_weight_layer"]
        extreme_res = runtime.registry.publish_layer(
            PublishLayerCommand(
                layer_id=str(extreme_raw["layer_id"]),
                layer_name=str(extreme_raw["layer_name"]),
                layer_salt=str(extreme_raw["layer_salt"]),
                expected_version=0,
                effective_from=int(extreme_raw["effective_from"]),
                effective_to=int(extreme_raw["effective_to"]),
                fallback_arm_id=str(extreme_raw["fallback_arm_id"]),
                arms=tuple(BucketArmSpec.from_dict(a) for a in extreme_raw["arms"]),
                targeting=dict(extreme_raw.get("targeting") or {}),
                publish_ts=int(extreme_raw["effective_from"]),
            )
        )
        extreme_probs = runtime.bucketer.preview_arm_probabilities(extreme_res.published)

        # 5. TRAP-23 half-open boundary & TRAP-42 future/pre-exposure leakage
        join_out = runtime.joiner.join_from_dicts(
            raw_exposures=fixture["leaky_exposures"],
            raw_events=fixture["leaky_events"],
            attr_window_sec=int(fixture["attr_window_sec"]),
            cutoff_ts=int(fixture["cutoff_ts"]),
        )

        # 6. TRAP-43 zero-exposure arm & zero-traffic safe metrics
        zero_arm_report, zero_arm_trip = runtime.breaker.evaluate_srm_and_enforce(
            layer_id=str(fixture["zero_exposure_srm"]["layer_id"]),
            observed_counts=dict(fixture["zero_exposure_srm"]["observed_counts"]),
            srm_policy=SrmThresholdPolicy(alpha=0.001, min_sample_size=200),
            evaluated_ts=int(fixture["zero_exposure_srm"]["evaluated_ts"]),
        )
        zero_traffic_report = runtime.srm_monitor.evaluate_counts(
            layer_id="rerank_layer",
            expected_ratios={"control_mmr_03": 0.67, "treat_dpp_05": 0.33},
            observed_counts={"control_mmr_03": 0, "treat_dpp_05": 0},
        )

        return {
            "scenario": "degraded",
            "trap_26_stale_publish_rejected": stale_rejected,
            "trap_26_error_code": stale_error,
            "trap_25_overlap_rejected": overlap_rejected,
            "trap_25_error_code": overlap_error,
            "targeting_leakage_rejected": leak_rejected,
            "targeting_leakage_error_code": leak_error,
            "trap_31_extreme_probabilities": {k: round(v, 6) for k, v in extreme_probs.items()},
            "trap_23_42_join_diagnostics": join_out.diagnostics.to_dict() if join_out.diagnostics else {},
            "trap_43_zero_exposure_status": zero_arm_report.status,
            "trap_43_zero_exposure_arms": list(zero_arm_report.zero_exposure_arms),
            "trap_43_zero_exposure_trip_action": zero_arm_trip.action,
            "trap_43_zero_traffic_status": zero_traffic_report.status,
            "audit_chain_verified": runtime.ledger.verify_chain()[0],
        }
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ortho-layer-breaker",
        description="Search & rec orthogonal A/B hashing bucketer, SRM monitor, and circuit breaker CLI",
    )
    parser.add_argument("--db", default=None, help="SQLite WAL database path")
    parser.add_argument("--config", default=str(_default_config_path()), help="Bootstrap layers JSON path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run clean end-to-end routing + SRM auto-rollback demo")
    sub.add_parser("degraded", help="Run degraded anomaly suite verifying all defensive guards")

    pub = sub.add_parser("publish-layer", help="Publish a layer version from a JSON file")
    pub.add_argument("--payload", required=True, help="Path to layer publish JSON file")

    route = sub.add_parser("route", help="Route a single online request across orthogonal layers")
    route.add_argument("--request-id", required=True)
    route.add_argument("--unit-id", required=True)
    route.add_argument("--request-ts", type=int, default=1740000000)
    route.add_argument("--platform", default="ios")
    route.add_argument("--region", default="cn-east")
    route.add_argument("--scene", default="search_main")
    route.add_argument("--app-version", default="7.5.0")

    srm = sub.add_parser("check-srm", help="Evaluate SRM for a layer and optionally trip rollback")
    srm.add_argument("--layer-id", required=True)
    srm.add_argument("--counts-json", required=True, help='Observed arm counts JSON, e.g. \'{"a":500,"b":100}\'')
    srm.add_argument("--alpha", type=float, default=0.001)
    srm.add_argument("--min-samples", type=int, default=200)
    srm.add_argument("--no-trip", action="store_true")

    verdicts = sub.add_parser("verdicts", help="Inspect persisted routing verdicts and trip audits")
    verdicts.add_argument("--layer-id", default=None)
    verdicts.add_argument("--limit", type=int, default=50)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        print(json.dumps(run_demo_scenario(db_path=args.db), ensure_ascii=False, indent=2))
        return 0
    if args.command == "degraded":
        print(json.dumps(run_degraded_scenario(db_path=args.db), ensure_ascii=False, indent=2))
        return 0

    db_path = args.db or "/tmp/ortho_layer_breaker_cli.sqlite3"
    runtime = ExpBreakerRuntime(db_path=db_path, config_path=args.config)

    if args.command == "publish-layer":
        payload = read_json_file(args.payload)
        result = runtime.registry.publish_from_dict(payload)
        print(json.dumps(result.published.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "route":
        req = TrafficRoutingRequest(
            request_id=args.request_id,
            unit_id=args.unit_id,
            request_ts=args.request_ts,
            platform=args.platform,
            region=args.region,
            scene=args.scene,
            app_version=args.app_version,
        )
        decision = runtime.bucketer.route_request(req)
        print(json.dumps(decision.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "check-srm":
        counts = {str(k): int(v) for k, v in json.loads(args.counts_json).items()}
        policy = SrmThresholdPolicy(alpha=args.alpha, min_sample_size=args.min_samples)
        if args.no_trip:
            active = runtime.registry.require_active_layer(args.layer_id)
            report = runtime.srm_monitor.evaluate_counts(args.layer_id, active.expected_ratios(), counts, policy)
            out: dict[str, Any] = {"srm_report": report.to_dict(), "circuit_outcome": None}
        else:
            report, outcome = runtime.breaker.evaluate_srm_and_enforce(args.layer_id, counts, srm_policy=policy)
            out = {"srm_report": report.to_dict(), "circuit_outcome": outcome.to_dict()}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.command == "verdicts":
        snapshot = runtime.ledger.build_snapshot(layer_id=args.layer_id, limit=args.limit)
        print(json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2))
        return 0

    parser.print_help(sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
