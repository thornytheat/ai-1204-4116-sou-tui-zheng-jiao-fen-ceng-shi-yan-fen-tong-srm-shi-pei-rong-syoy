"""Contracts for routing decision audit records and circuit-trip ledger entries."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RoutingVerdictEntry:
    """Persisted audit record of a single layer routing decision."""

    decision_id: str
    request_id: str
    unit_id: str
    layer_id: str
    config_version: int
    config_hash: str
    assigned_arm: str
    bucket_slot: int
    eligible: bool
    circuit_state: str
    reason_code: str
    created_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "request_id": self.request_id,
            "unit_id": self.unit_id,
            "layer_id": self.layer_id,
            "config_version": self.config_version,
            "config_hash": self.config_hash,
            "assigned_arm": self.assigned_arm,
            "bucket_slot": self.bucket_slot,
            "eligible": self.eligible,
            "circuit_state": self.circuit_state,
            "reason_code": self.reason_code,
            "created_ts": self.created_ts,
        }


@dataclass(frozen=True)
class CircuitAuditEntry:
    """Hash-chained audit log entry recording a circuit trip or recovery."""

    trip_id: str
    layer_id: str
    action: str
    prev_version: int
    new_version: int
    fallback_arm_id: str
    chi2_stat: float
    p_value: float
    trigger_reason: str
    prev_digest: str
    entry_digest: str
    created_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "trip_id": self.trip_id,
            "layer_id": self.layer_id,
            "action": self.action,
            "prev_version": self.prev_version,
            "new_version": self.new_version,
            "fallback_arm_id": self.fallback_arm_id,
            "chi2_stat": round(self.chi2_stat, 6),
            "p_value": self.p_value,
            "trigger_reason": self.trigger_reason,
            "prev_digest": self.prev_digest,
            "entry_digest": self.entry_digest,
            "created_ts": self.created_ts,
        }


@dataclass(frozen=True)
class VerdictQueryFilter:
    """Filter criteria for querying routing decisions and circuit transitions."""

    layer_id: str | None = None
    unit_id: str | None = None
    circuit_state: str | None = None
    since_ts: int | None = None
    limit: int = 100


@dataclass(frozen=True)
class LayerHealthSummary:
    """Aggregated routing and rollback telemetry for one experiment layer."""

    layer_id: str
    total_routed: int
    eligible_routed: int
    fallback_routed: int
    arm_distribution: dict[str, int]
    trip_events: int
    latest_circuit_state: str
    latest_config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "total_routed": self.total_routed,
            "eligible_routed": self.eligible_routed,
            "fallback_routed": self.fallback_routed,
            "arm_distribution": dict(self.arm_distribution),
            "trip_events": self.trip_events,
            "latest_circuit_state": self.latest_circuit_state,
            "latest_config_hash": self.latest_config_hash,
        }


@dataclass(frozen=True)
class LedgerSnapshot:
    """Full audit export snapshot combining verdicts, trips, and integrity status."""

    routing_verdicts: tuple[RoutingVerdictEntry, ...] = field(default_factory=tuple)
    circuit_audits: tuple[CircuitAuditEntry, ...] = field(default_factory=tuple)
    layer_summaries: tuple[LayerHealthSummary, ...] = field(default_factory=tuple)
    chain_verified: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "chain_verified": self.chain_verified,
            "routing_verdict_count": len(self.routing_verdicts),
            "circuit_audit_count": len(self.circuit_audits),
            "layer_summaries": [item.to_dict() for item in self.layer_summaries],
            "routing_verdicts": [item.to_dict() for item in self.routing_verdicts],
            "circuit_audits": [item.to_dict() for item in self.circuit_audits],
        }
