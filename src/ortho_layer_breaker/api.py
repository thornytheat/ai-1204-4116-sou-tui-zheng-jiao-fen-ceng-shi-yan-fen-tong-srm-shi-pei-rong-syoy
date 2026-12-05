"""Pure-stdlib ThreadingHTTPServer API and dispatch router for ortho_layer_breaker."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ortho_layer_breaker.audience_targeting.service import AudienceTargetingService
from ortho_layer_breaker.circuit_rollback_switch.contracts import CircuitBreakerPolicy
from ortho_layer_breaker.circuit_rollback_switch.service import CircuitRollbackSwitchService
from ortho_layer_breaker.core.exp_state_db import (
    CircuitBreakerStateError,
    ExpStateDatabase,
    InvalidTrafficPayloadError,
    LayerNotFoundError,
    OrthoLayerError,
    ReplayIdentityConflictError,
    ScheduleOverlapConflictError,
    StaleVersionConflictError,
    TargetingLeakageError,
    TicketIntegrityError,
    TicketNotFoundError,
    read_json_file,
)
from ortho_layer_breaker.exp_verdict_ledger.service import ExpVerdictLedgerService
from ortho_layer_breaker.exclusive_ticket.contracts import (
    ArbitrationPolicy,
    ExperimentRef,
    ExclusivityRule,
    LateRecordCommand,
    WithdrawExperimentCommand,
)
from ortho_layer_breaker.exclusive_ticket.service import ExclusiveTicketService
from ortho_layer_breaker.exposure_window_join.service import ExposureWindowJoinService
from ortho_layer_breaker.layer_config_registry.service import LayerConfigRegistryService
from ortho_layer_breaker.ortho_hash_bucketer.contracts import TrafficRoutingRequest
from ortho_layer_breaker.ortho_hash_bucketer.service import OrthoHashBucketerService
from ortho_layer_breaker.srm_chisq_monitor.contracts import SrmThresholdPolicy
from ortho_layer_breaker.srm_chisq_monitor.service import SrmChisqMonitorService

API_ROUTES_CATALOG = [
    {"method": "GET", "path": "/healthz", "description": "Service and SQLite WAL liveness check"},
    {"method": "GET", "path": "/routes", "description": "List available JSON HTTP endpoints"},
    {"method": "POST", "path": "/api/layers/publish", "description": "Publish versioned orthogonal layer config"},
    {"method": "POST", "path": "/api/route", "description": "Route online request across orthogonal layers"},
    {"method": "POST", "path": "/api/exclusive/route", "description": "Build mutually-exclusive decision ticket for a request"},
    {"method": "POST", "path": "/api/exclusive/backfill", "description": "Backfill a tombstone-safe ticket without rewriting an existing one"},
    {"method": "POST", "path": "/api/exclusive/late-records", "description": "Screen late-arriving layer records against tombstones"},
    {"method": "POST", "path": "/api/exclusive/withdraw", "description": "Permanently withdraw an experiment (tombstone)"},
    {"method": "GET", "path": "/api/exclusive/ticket", "description": "Query a decision ticket and withdrawal tombstones"},
    {"method": "POST", "path": "/api/srm/evaluate", "description": "Evaluate SRM and optionally trip fallback switch"},
    {"method": "GET", "path": "/api/verdicts", "description": "Query routing verdicts and hash-chained trip audits"},
]


class ExpBreakerRuntime:
    """Assembled multi-module runtime backed by a shared SQLite WAL database."""

    def __init__(
        self,
        db_path: str | Path,
        config_path: str | Path | None = None,
        srm_policy: SrmThresholdPolicy | None = None,
        breaker_policy: CircuitBreakerPolicy | None = None,
    ) -> None:
        self.db = ExpStateDatabase(db_path)
        self.registry = LayerConfigRegistryService(self.db)
        self.targeting = AudienceTargetingService()
        self.ledger = ExpVerdictLedgerService(self.db)
        self.bucketer = OrthoHashBucketerService(
            registry=self.registry,
            targeting=self.targeting,
            ledger=self.ledger,
        )
        self.joiner = ExposureWindowJoinService()
        self.srm_monitor = SrmChisqMonitorService(default_policy=srm_policy)
        self.breaker = CircuitRollbackSwitchService(
            db=self.db,
            registry=self.registry,
            srm_monitor=self.srm_monitor,
            ledger=self.ledger,
            policy=breaker_policy,
        )
        self.exclusive = ExclusiveTicketService(self.db, self.registry)
        if config_path is not None and Path(config_path).is_file():
            raw_config = read_json_file(config_path)
            self.registry.bootstrap_from_config_file(config_path)
            self._configure_exclusivity(raw_config)

    def _configure_exclusivity(self, raw_config: dict[str, Any]) -> None:
        """Load exclusivity rules from the bootstrap config file, if present."""
        raw_rules = raw_config.get("exclusivity_rules") or []
        if raw_rules:
            rules = tuple(ExclusivityRule.from_dict(item) for item in raw_rules)
            self.exclusive.configure_exclusivity(rules)
        policy_raw = raw_config.get("arbitration_policy")
        if policy_raw:
            self.exclusive.configure_policy(ArbitrationPolicy.from_dict(policy_raw))


def _decode_json_body(body_bytes: bytes) -> dict[str, Any]:
    if not body_bytes:
        return {}
    try:
        parsed = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidTrafficPayloadError(f"invalid JSON request body: {exc}") from exc
    if not isinstance(parsed, dict):
        raise InvalidTrafficPayloadError("JSON request body must be an object")
    return parsed


def _error_status(exc: OrthoLayerError) -> int:
    if isinstance(
        exc,
        (
            ScheduleOverlapConflictError,
            StaleVersionConflictError,
            CircuitBreakerStateError,
            ReplayIdentityConflictError,
        ),
    ):
        return HTTPStatus.CONFLICT
    if isinstance(exc, (LayerNotFoundError, TicketNotFoundError)):
        return HTTPStatus.NOT_FOUND
    if isinstance(exc, (InvalidTrafficPayloadError, TargetingLeakageError)):
        return HTTPStatus.BAD_REQUEST
    if isinstance(exc, TicketIntegrityError):
        return HTTPStatus.CONFLICT
    return HTTPStatus.INTERNAL_SERVER_ERROR


def dispatch_exp_api(
    runtime: ExpBreakerRuntime,
    method: str,
    raw_path: str,
    body_bytes: bytes = b"",
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP dispatcher returning (status_code, json_payload)."""
    parsed_url = urlparse(raw_path)
    path = parsed_url.path.rstrip("/") or "/"
    query = parse_qs(parsed_url.query)
    verb = method.upper()

    try:
        if verb == "GET" and path == "/healthz":
            active = runtime.registry.list_active_layers()
            chain_ok, audit_count = runtime.ledger.verify_chain()
            return int(HTTPStatus.OK), {
                "status": "ok",
                "service": "ortho_layer_breaker",
                "journal_mode": runtime.db.journal_mode(),
                "active_layer_count": len(active),
                "active_layers": [layer.layer_id for layer in active],
                "audit_chain_verified": chain_ok,
                "audit_entry_count": audit_count,
            }

        if verb == "GET" and path == "/routes":
            return int(HTTPStatus.OK), {"service": "ortho_layer_breaker", "routes": API_ROUTES_CATALOG}

        if verb == "POST" and path == "/api/layers/publish":
            payload = _decode_json_body(body_bytes)
            if "targeting" in payload and payload["targeting"]:
                runtime.targeting.validate_policy(payload["targeting"])
            result = runtime.registry.publish_from_dict(payload)
            return int(HTTPStatus.CREATED), {
                "status": "published",
                "previous_version": result.previous_version,
                "superseded_version": result.superseded_version,
                "layer": result.published.to_dict(),
            }

        if verb == "POST" and path == "/api/route":
            payload = _decode_json_body(body_bytes)
            if "request_id" not in payload or "unit_id" not in payload:
                raise InvalidTrafficPayloadError("route payload requires request_id and unit_id")
            req = TrafficRoutingRequest.from_dict(payload)
            record = bool(payload.get("record_verdict", True))
            decision = runtime.bucketer.route_request(req, record_verdict=record)
            return int(HTTPStatus.OK), {
                "decision": decision.to_dict(),
                "cache_stats": runtime.bucketer.cache_stats().to_dict(),
            }

        if verb == "POST" and path == "/api/exclusive/route":
            payload = _decode_json_body(body_bytes)
            if "request_id" not in payload or "unit_id" not in payload:
                raise InvalidTrafficPayloadError(
                    "exclusive route payload requires request_id and unit_id"
                )
            req = TrafficRoutingRequest.from_dict(payload)
            exposed_refs = tuple(
                ExperimentRef.from_dict(item) for item in payload.get("exposed_refs", [])
            )
            outcome = runtime.exclusive.build_ticket(
                req, exposed_refs=exposed_refs, now_ts=int(payload.get("created_ts", 0))
            )
            return int(HTTPStatus.OK), {
                "created": outcome.created,
                "replay": outcome.replay,
                "ticket": outcome.ticket.to_dict(),
                "exclusivity_rules": [rule.to_dict() for rule in runtime.exclusive.rules()],
            }

        if verb == "POST" and path == "/api/exclusive/backfill":
            payload = _decode_json_body(body_bytes)
            if "request_id" not in payload or "unit_id" not in payload:
                raise InvalidTrafficPayloadError(
                    "exclusive backfill payload requires request_id and unit_id"
                )
            req = TrafficRoutingRequest.from_dict(payload)
            outcome = runtime.exclusive.backfill_ticket(
                req,
                exposed_refs=tuple(
                    ExperimentRef.from_dict(item) for item in payload.get("exposed_refs", [])
                ),
                now_ts=int(payload.get("created_ts", 0)),
            )
            return int(HTTPStatus.OK), {
                "created": outcome.created,
                "replay": outcome.replay,
                "ticket": outcome.ticket.to_dict(),
            }

        if verb == "POST" and path == "/api/exclusive/late-records":
            payload = _decode_json_body(body_bytes)
            if "request_id" not in payload:
                raise InvalidTrafficPayloadError("late-records payload requires request_id")
            command = LateRecordCommand.from_dict(payload)
            outcome = runtime.exclusive.record_late_arrivals(command)
            return int(HTTPStatus.OK), {
                "ticket_version_changed": outcome.ticket_version_changed,
                "accepted": [item.to_dict() for item in outcome.accepted],
                "rejected": [
                    {"ref": ref.to_dict(), "reason": reason}
                    for ref, reason in outcome.rejected
                ],
                "ticket": outcome.ticket.to_dict(),
            }

        if verb == "POST" and path == "/api/exclusive/withdraw":
            payload = _decode_json_body(body_bytes)
            command = WithdrawExperimentCommand.from_dict(payload)
            record = runtime.exclusive.withdraw_experiment(command)
            return int(HTTPStatus.CREATED), {
                "status": "withdrawn",
                "withdrawal": record.to_dict(),
            }

        if verb == "GET" and path == "/api/exclusive/ticket":
            request_id = query.get("request_id", [None])[0]
            if not request_id:
                raise InvalidTrafficPayloadError("ticket query requires request_id")
            ticket = runtime.exclusive.get_ticket(request_id)
            return int(HTTPStatus.OK), {
                "ticket": ticket.to_dict(),
                "late_records": runtime.exclusive.list_late_records(request_id),
                "withdrawals": [
                    item.to_dict() for item in runtime.exclusive.withdrawals()
                ],
                "rules": [rule.to_dict() for rule in runtime.exclusive.rules()],
            }

        if verb == "POST" and path == "/api/srm/evaluate":
            payload = _decode_json_body(body_bytes)
            if "layer_id" not in payload:
                raise InvalidTrafficPayloadError("srm evaluate payload requires layer_id")
            layer_id = str(payload["layer_id"])
            auto_trip = bool(payload.get("auto_trip", True))
            eval_ts = int(payload.get("evaluated_ts", 0))
            srm_policy = SrmThresholdPolicy(
                alpha=float(payload.get("alpha", 0.001)),
                min_sample_size=int(payload.get("min_sample_size", 200)),
                flag_zero_exposure_critical=bool(payload.get("flag_zero_exposure_critical", True)),
            )
            join_diag: dict[str, Any] | None = None
            if "exposures" in payload:
                join_outcome = runtime.joiner.join_from_dicts(
                    raw_exposures=payload.get("exposures", []),
                    raw_events=payload.get("events", []),
                    attr_window_sec=int(payload.get("attr_window_sec", 1800)),
                    cutoff_ts=int(payload["cutoff_ts"]) if payload.get("cutoff_ts") is not None else None,
                )
                observed_counts = runtime.joiner.observed_counts_by_layer(join_outcome).get(layer_id, {})
                join_diag = join_outcome.diagnostics.to_dict() if join_outcome.diagnostics else None
            else:
                observed_counts = {
                    str(k): int(v) for k, v in dict(payload.get("observed_counts") or {}).items()
                }

            if auto_trip:
                report, outcome = runtime.breaker.evaluate_srm_and_enforce(
                    layer_id=layer_id,
                    observed_counts=observed_counts,
                    srm_policy=srm_policy,
                    evaluated_ts=eval_ts,
                )
                return int(HTTPStatus.OK), {
                    "srm_report": report.to_dict(),
                    "circuit_outcome": outcome.to_dict(),
                    "join_diagnostics": join_diag,
                }

            active_layer = runtime.registry.require_active_layer(layer_id)
            report = runtime.srm_monitor.evaluate_counts(
                layer_id=layer_id,
                expected_ratios=active_layer.expected_ratios(),
                observed_counts=observed_counts,
                policy=srm_policy,
                evaluated_ts=eval_ts,
            )
            return int(HTTPStatus.OK), {
                "srm_report": report.to_dict(),
                "circuit_outcome": None,
                "join_diagnostics": join_diag,
            }

        if verb == "GET" and path == "/api/verdicts":
            layer_id = query.get("layer_id", [None])[0]
            limit = int(query.get("limit", ["200"])[0])
            snapshot = runtime.ledger.build_snapshot(layer_id=layer_id, limit=limit)
            return int(HTTPStatus.OK), {
                "ledger": snapshot.to_dict(),
                "circuit_states": [s.to_dict() for s in runtime.breaker.list_states()],
            }

        return int(HTTPStatus.NOT_FOUND), {
            "error_code": "ROUTE_NOT_FOUND",
            "message": f"unsupported endpoint {verb} {path}",
        }
    except OrthoLayerError as exc:
        return int(_error_status(exc)), {
            "error_code": exc.error_code,
            "message": exc.message,
            "detail": exc.detail,
        }
    except (KeyError, ValueError, TypeError) as exc:
        return int(HTTPStatus.BAD_REQUEST), {
            "error_code": "INVALID_REQUEST_DATA",
            "message": str(exc),
        }


def create_http_server(
    host: str,
    port: int,
    runtime: ExpBreakerRuntime,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to an ExpBreakerRuntime instance."""

    class ExpApiRequestHandler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            status, payload = dispatch_exp_api(runtime, self.command, self.path, body)
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            self._handle()

        def do_POST(self) -> None:
            self._handle()

        def log_message(self, format: str, *args: Any) -> None:
            return

    return ThreadingHTTPServer((host, port), ExpApiRequestHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run ortho_layer_breaker HTTP API server.")
    parser.add_argument("--host", default=os.environ.get("ORTHO_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("ORTHO_PORT", "8000")))
    parser.add_argument(
        "--db",
        default=os.environ.get("ORTHO_DB_PATH", "/tmp/ortho_layer_breaker.sqlite3"),
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("ORTHO_CONFIG_PATH", "configs/ortho_layers.json"),
    )
    args = parser.parse_args(argv)
    runtime = ExpBreakerRuntime(db_path=args.db, config_path=args.config)
    server = create_http_server(args.host, args.port, runtime)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
