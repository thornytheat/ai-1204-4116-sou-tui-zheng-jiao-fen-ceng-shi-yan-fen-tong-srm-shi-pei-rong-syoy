"""SQLite WAL append-only audit store with hash-chained circuit-trip verification."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from ortho_layer_breaker.core.exp_state_db import (
    ExpStateDatabase,
    canonical_json_digest,
)
from ortho_layer_breaker.exp_verdict_ledger.contracts import (
    CircuitAuditEntry,
    LayerHealthSummary,
    RoutingVerdictEntry,
    VerdictQueryFilter,
)

GENESIS_DIGEST = "0" * 64


def compute_audit_entry_digest(
    prev_digest: str,
    trip_id: str,
    layer_id: str,
    action: str,
    prev_version: int,
    new_version: int,
    fallback_arm_id: str,
    chi2_stat: float,
    p_value: float,
    trigger_reason: str,
    created_ts: int,
) -> str:
    """Compute SHA-256 chain digest over an audit transition and its predecessor."""
    payload = {
        "prev_digest": prev_digest,
        "trip_id": trip_id,
        "layer_id": layer_id,
        "action": action,
        "prev_version": prev_version,
        "new_version": new_version,
        "fallback_arm_id": fallback_arm_id,
        "chi2_stat": round(float(chi2_stat), 8),
        "p_value": round(float(p_value), 12),
        "trigger_reason": trigger_reason,
        "created_ts": created_ts,
    }
    return canonical_json_digest(payload)


def _row_to_verdict(row: sqlite3.Row) -> RoutingVerdictEntry:
    return RoutingVerdictEntry(
        decision_id=str(row["decision_id"]),
        request_id=str(row["request_id"]),
        unit_id=str(row["unit_id"]),
        layer_id=str(row["layer_id"]),
        config_version=int(row["config_version"]),
        config_hash=str(row["config_hash"]),
        assigned_arm=str(row["assigned_arm"]),
        bucket_slot=int(row["bucket_slot"]),
        eligible=bool(row["eligible"]),
        circuit_state=str(row["circuit_state"]),
        reason_code=str(row["reason_code"]),
        created_ts=int(row["created_ts"]),
    )


def _row_to_circuit_audit(row: sqlite3.Row) -> CircuitAuditEntry:
    return CircuitAuditEntry(
        trip_id=str(row["trip_id"]),
        layer_id=str(row["layer_id"]),
        action=str(row["action"]),
        prev_version=int(row["prev_version"]),
        new_version=int(row["new_version"]),
        fallback_arm_id=str(row["fallback_arm_id"]),
        chi2_stat=float(row["chi2_stat"]),
        p_value=float(row["p_value"]),
        trigger_reason=str(row["trigger_reason"]),
        prev_digest=str(row["prev_digest"]),
        entry_digest=str(row["entry_digest"]),
        created_ts=int(row["created_ts"]),
    )


class VerdictAuditStore:
    """SQLite WAL repository for routing decision tickets and circuit-trip audits."""

    def __init__(self, db: ExpStateDatabase) -> None:
        self._db = db

    def append_routing_verdicts(self, entries: list[RoutingVerdictEntry]) -> int:
        """Persist routing decision entries idempotently using INSERT OR IGNORE."""
        if not entries:
            return 0
        with self._db.transaction() as conn:
            inserted = 0
            for entry in entries:
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO routing_verdicts (
                        decision_id, request_id, unit_id, layer_id, config_version,
                        config_hash, assigned_arm, bucket_slot, eligible,
                        circuit_state, reason_code, created_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.decision_id,
                        entry.request_id,
                        entry.unit_id,
                        entry.layer_id,
                        entry.config_version,
                        entry.config_hash,
                        entry.assigned_arm,
                        entry.bucket_slot,
                        1 if entry.eligible else 0,
                        entry.circuit_state,
                        entry.reason_code,
                        entry.created_ts,
                    ),
                )
                if cursor.rowcount > 0:
                    inserted += 1
            return inserted

    def append_circuit_audit(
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
        """Append a hash-chained circuit transition record inside a WAL transaction."""
        ts = created_ts if created_ts > 0 else int(time.time())
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM circuit_audit_log WHERE trip_id = ?",
                (trip_id,),
            ).fetchone()
            if existing is not None:
                return _row_to_circuit_audit(existing)

            last_row = conn.execute(
                "SELECT entry_digest FROM circuit_audit_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
            prev_digest = str(last_row["entry_digest"]) if last_row is not None else GENESIS_DIGEST
            entry_digest = compute_audit_entry_digest(
                prev_digest=prev_digest,
                trip_id=trip_id,
                layer_id=layer_id,
                action=action,
                prev_version=prev_version,
                new_version=new_version,
                fallback_arm_id=fallback_arm_id,
                chi2_stat=chi2_stat,
                p_value=p_value,
                trigger_reason=trigger_reason,
                created_ts=ts,
            )
            conn.execute(
                """
                INSERT INTO circuit_audit_log (
                    trip_id, layer_id, action, prev_version, new_version,
                    fallback_arm_id, chi2_stat, p_value, trigger_reason,
                    prev_digest, entry_digest, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trip_id,
                    layer_id,
                    action,
                    prev_version,
                    new_version,
                    fallback_arm_id,
                    float(chi2_stat),
                    float(p_value),
                    trigger_reason,
                    prev_digest,
                    entry_digest,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM circuit_audit_log WHERE trip_id = ?",
                (trip_id,),
            ).fetchone()
            return _row_to_circuit_audit(row)

    def query_routing_verdicts(self, flt: VerdictQueryFilter) -> list[RoutingVerdictEntry]:
        """Query persisted routing verdicts with optional layer, unit, state, and time filters."""
        clauses: list[str] = []
        params: list[Any] = []
        if flt.layer_id:
            clauses.append("layer_id = ?")
            params.append(flt.layer_id)
        if flt.unit_id:
            clauses.append("unit_id = ?")
            params.append(flt.unit_id)
        if flt.circuit_state:
            clauses.append("circuit_state = ?")
            params.append(flt.circuit_state)
        if flt.since_ts is not None:
            clauses.append("created_ts >= ?")
            params.append(int(flt.since_ts))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit = max(1, min(int(flt.limit), 5000))
        params.append(limit)
        with self._db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM routing_verdicts {where_sql} ORDER BY id DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_row_to_verdict(r) for r in rows]

    def query_circuit_audits(self, layer_id: str | None = None, limit: int = 100) -> list[CircuitAuditEntry]:
        """List hash-chained circuit audit records."""
        bounded = max(1, min(int(limit), 5000))
        with self._db.read_connection() as conn:
            if layer_id:
                rows = conn.execute(
                    "SELECT * FROM circuit_audit_log WHERE layer_id = ? ORDER BY id ASC LIMIT ?",
                    (layer_id, bounded),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM circuit_audit_log ORDER BY id ASC LIMIT ?",
                    (bounded,),
                ).fetchall()
            return [_row_to_circuit_audit(r) for r in rows]

    def verify_audit_chain(self) -> tuple[bool, int]:
        """Recompute every hash-chain digest in circuit_audit_log and verify tamper-freedom."""
        with self._db.read_connection() as conn:
            rows = conn.execute("SELECT * FROM circuit_audit_log ORDER BY id ASC").fetchall()
        expected_prev = GENESIS_DIGEST
        for row in rows:
            entry = _row_to_circuit_audit(row)
            if entry.prev_digest != expected_prev:
                return False, len(rows)
            recomputed = compute_audit_entry_digest(
                prev_digest=entry.prev_digest,
                trip_id=entry.trip_id,
                layer_id=entry.layer_id,
                action=entry.action,
                prev_version=entry.prev_version,
                new_version=entry.new_version,
                fallback_arm_id=entry.fallback_arm_id,
                chi2_stat=entry.chi2_stat,
                p_value=entry.p_value,
                trigger_reason=entry.trigger_reason,
                created_ts=entry.created_ts,
            )
            if recomputed != entry.entry_digest:
                return False, len(rows)
            expected_prev = entry.entry_digest
        return True, len(rows)

    def summarize_layers(self) -> list[LayerHealthSummary]:
        """Aggregate per-layer routing volume, arm split, and trip counts."""
        with self._db.read_connection() as conn:
            verdict_rows = conn.execute("SELECT * FROM routing_verdicts ORDER BY id ASC").fetchall()
            trip_rows = conn.execute(
                "SELECT layer_id, COUNT(*) AS cnt FROM circuit_audit_log WHERE action = 'TRIP_FALLBACK' GROUP BY layer_id"
            ).fetchall()
        trip_counts = {str(r["layer_id"]): int(r["cnt"]) for r in trip_rows}
        grouped: dict[str, list[RoutingVerdictEntry]] = {}
        for row in verdict_rows:
            entry = _row_to_verdict(row)
            grouped.setdefault(entry.layer_id, []).append(entry)
        for layer_id in trip_counts:
            grouped.setdefault(layer_id, [])

        summaries: list[LayerHealthSummary] = []
        for layer_id in sorted(grouped):
            items = grouped[layer_id]
            arm_dist: dict[str, int] = {}
            eligible_cnt = 0
            fallback_cnt = 0
            latest_state = "CLOSED"
            latest_hash = ""
            for item in items:
                arm_dist[item.assigned_arm] = arm_dist.get(item.assigned_arm, 0) + 1
                if item.eligible:
                    eligible_cnt += 1
                if item.circuit_state == "TRIPPED_FALLBACK":
                    fallback_cnt += 1
                latest_state = item.circuit_state
                latest_hash = item.config_hash
            summaries.append(
                LayerHealthSummary(
                    layer_id=layer_id,
                    total_routed=len(items),
                    eligible_routed=eligible_cnt,
                    fallback_routed=fallback_cnt,
                    arm_distribution=arm_dist,
                    trip_events=trip_counts.get(layer_id, 0),
                    latest_circuit_state=latest_state,
                    latest_config_hash=latest_hash,
                )
            )
        return summaries
