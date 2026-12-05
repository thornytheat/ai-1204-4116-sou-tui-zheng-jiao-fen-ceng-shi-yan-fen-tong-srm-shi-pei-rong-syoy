"""Service facade for recording and auditing routing verdicts and circuit trips."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ortho_layer_breaker.core.exp_state_db import ExpStateDatabase, write_atomic_json
from ortho_layer_breaker.exp_verdict_ledger.contracts import (
    CircuitAuditEntry,
    LayerHealthSummary,
    LedgerSnapshot,
    RoutingVerdictEntry,
    VerdictQueryFilter,
)
from ortho_layer_breaker.exp_verdict_ledger.verdict_audit_store import VerdictAuditStore


class ExpVerdictLedgerService:
    """High-level audit ledger tracking routing verdicts and circuit-breaker trips."""

    def __init__(self, db: ExpStateDatabase) -> None:
        self._store = VerdictAuditStore(db)

    def record_routing_verdict(self, entry: RoutingVerdictEntry) -> int:
        """Persist a single routing verdict entry."""
        return self._store.append_routing_verdicts([entry])

    def record_routing_batch(self, entries: list[RoutingVerdictEntry]) -> int:
        """Persist a batch of routing verdict entries inside one WAL transaction."""
        return self._store.append_routing_verdicts(entries)

    def record_circuit_transition(
        self,
        trip_id: str,
        layer_id: str,
        action: str,
        prev_version: int,
        new_version: int,
        fallback_arm_id: str,
        chi2_stat: float,
        p_value: float,
        trigger_reason: str,
        created_ts: int = 0,
    ) -> CircuitAuditEntry:
        """Append a hash-chained circuit trip or recovery record."""
        return self._store.append_circuit_audit(
            trip_id=trip_id,
            layer_id=layer_id,
            action=action,
            prev_version=prev_version,
            new_version=new_version,
            fallback_arm_id=fallback_arm_id,
            chi2_stat=chi2_stat,
            p_value=p_value,
            trigger_reason=trigger_reason,
            created_ts=created_ts,
        )

    def query_verdicts(self, query_filter: VerdictQueryFilter | None = None) -> list[RoutingVerdictEntry]:
        """Query persisted routing verdicts."""
        flt = query_filter or VerdictQueryFilter()
        return self._store.query_routing_verdicts(flt)

    def query_circuit_audits(self, layer_id: str | None = None, limit: int = 100) -> list[CircuitAuditEntry]:
        """Query circuit-trip audit entries."""
        return self._store.query_circuit_audits(layer_id=layer_id, limit=limit)

    def verify_chain(self) -> tuple[bool, int]:
        """Verify cryptographic hash-chain integrity across all circuit audit records."""
        return self._store.verify_audit_chain()

    def summarize_layer_health(self) -> list[LayerHealthSummary]:
        """Summarize routing distribution and rollback state per experiment layer."""
        return self._store.summarize_layers()

    def build_snapshot(self, layer_id: str | None = None, limit: int = 200) -> LedgerSnapshot:
        """Construct a complete audit snapshot across verdicts, trips, and health summaries."""
        verdicts = self.query_verdicts(VerdictQueryFilter(layer_id=layer_id, limit=limit))
        audits = self.query_circuit_audits(layer_id=layer_id, limit=limit)
        summaries = self.summarize_layer_health()
        if layer_id:
            summaries = [s for s in summaries if s.layer_id == layer_id]
        chain_ok, _ = self.verify_chain()
        return LedgerSnapshot(
            routing_verdicts=tuple(verdicts),
            circuit_audits=tuple(audits),
            layer_summaries=tuple(summaries),
            chain_verified=chain_ok,
        )

    def export_audit_manifest(self, output_path: str | Path, layer_id: str | None = None) -> dict[str, Any]:
        """Atomically write an audit ledger snapshot to a JSON manifest file."""
        snapshot = self.build_snapshot(layer_id=layer_id)
        payload = snapshot.to_dict()
        write_atomic_json(output_path, payload)
        return payload
