"""SQLite WAL store for exclusive decision tickets and experiment withdrawal tombstones."""

from __future__ import annotations

import json
import time

from ortho_layer_breaker.core.exp_state_db import (
    ExpStateDatabase,
    TicketIntegrityError,
    canonical_json_digest,
)
from ortho_layer_breaker.exclusive_ticket.arbiter import (
    WithdrawalLedger,
    compute_ticket_digest,
)
from ortho_layer_breaker.exclusive_ticket.contracts import (
    ExclusiveDecisionTicket,
    ExperimentRef,
    TicketArmDecision,
    WithdrawalRecord,
)


def _row_to_ticket(row) -> ExclusiveDecisionTicket:
    payload = json.loads(str(row["payload_json"]))
    decision_items = tuple(
        TicketArmDecision.from_dict(item) for item in payload.get("assignments", [])
    )
    refs = tuple(ExperimentRef.from_dict(item) for item in payload.get("withdrawn_excluded", []))
    late_rejections = tuple(
        (ExperimentRef.from_dict(item["ref"]), str(item["reason"]))
        for item in payload.get("late_rejections", [])
    )
    late_accepted = tuple(
        (ExperimentRef.from_dict(item["ref"]), str(item["reason"]))
        for item in payload.get("late_accepted", [])
    )
    return ExclusiveDecisionTicket(
        ticket_id=str(row["ticket_id"]),
        request_id=str(row["request_id"]),
        unit_id=str(row["unit_id"]),
        request_ts=int(row["request_ts"]),
        ticket_version=int(row["ticket_version"]),
        ticket_state=str(row["ticket_state"]),
        assignments=decision_items,
        conflict_rules=tuple(str(item) for item in payload.get("conflict_rules", [])),
        withdrawn_excluded=refs,
        coverage_score=float(payload.get("coverage_score", 0.0)),
        created_ts=int(row["created_ts"]),
        updated_ts=int(row["updated_ts"]),
        identity_digest=str(row["identity_digest"]),
        ticket_digest=str(row["ticket_digest"]),
        late_rejections=late_rejections,
        late_accepted=late_accepted,
    )


class ExclusiveTicketStore:
    """SQLite WAL repository for request-unique decision tickets and withdrawal tombstones."""

    def __init__(self, db: ExpStateDatabase) -> None:
        self._db = db

    # ------------------------------------------------------------------ withdrawals
    def append_withdrawal(
        self,
        layer_id: str,
        arm_id: str,
        withdrawn_ts: int,
        reason: str,
        experiment_id: str = "",
    ) -> WithdrawalRecord:
        """Persist an immutable withdrawal tombstone (idempotent by (layer_id, arm_id)).

        The first withdrawal wins: a later attempt re-uses the existing tombstone verbatim so
        a withdrawal can never be re-dated, re-reasoned, or effectively undone.
        """
        ts = withdrawn_ts if withdrawn_ts > 0 else int(time.time())
        resolved_id = experiment_id or f"wd:{layer_id}:{arm_id}:{ts}"
        digest = canonical_json_digest(
            {
                "experiment_id": resolved_id,
                "layer_id": layer_id,
                "arm_id": arm_id,
                "withdrawn_ts": ts,
                "reason": reason,
            }
        )
        with self._db.transaction() as conn:
            existing = self._fetch_withdrawal(conn, (layer_id, arm_id))
            if existing is not None:
                return existing
            conn.execute(
                """
                INSERT INTO experiment_withdrawals (
                    experiment_id, layer_id, arm_id, withdrawn_ts, reason, digest, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (resolved_id, layer_id, arm_id, ts, reason, digest, ts),
            )
            row = self._fetch_withdrawal(conn, (layer_id, arm_id))
            assert row is not None
            return self._row_to_withdrawal(row)

    def _fetch_withdrawal(self, conn, key: tuple[str, str]):
        return conn.execute(
            "SELECT * FROM experiment_withdrawals WHERE layer_id = ? AND arm_id = ? "
            "ORDER BY withdrawn_ts ASC, id ASC LIMIT 1",
            key,
        ).fetchone()

    def _row_to_withdrawal(self, row) -> WithdrawalRecord:
        return WithdrawalRecord(
            experiment_id=str(row["experiment_id"]),
            layer_id=str(row["layer_id"]),
            arm_id=str(row["arm_id"]),
            withdrawn_ts=int(row["withdrawn_ts"]),
            reason=str(row["reason"]),
            digest=str(row["digest"]),
            created_ts=int(row["created_ts"]),
        )

    def load_withdrawal_ledger(self, layer_ids: tuple[str, ...] = ()) -> WithdrawalLedger:
        """Load all tombstones (optionally restricted to given layers) into a ledger view."""
        with self._db.read_connection() as conn:
            if layer_ids:
                placeholders = ",".join("?" for _ in layer_ids)
                rows = conn.execute(
                    f"SELECT * FROM experiment_withdrawals WHERE layer_id IN ({placeholders}) "
                    "ORDER BY id ASC",
                    tuple(layer_ids),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM experiment_withdrawals ORDER BY id ASC").fetchall()
        return WithdrawalLedger(tuple(self._row_to_withdrawal(row) for row in rows))

    def list_withdrawals(self, layer_id: str | None = None) -> list[WithdrawalRecord]:
        """Return persisted tombstones, newest-last."""
        with self._db.read_connection() as conn:
            if layer_id:
                rows = conn.execute(
                    "SELECT * FROM experiment_withdrawals WHERE layer_id = ? ORDER BY id ASC",
                    (layer_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM experiment_withdrawals ORDER BY id ASC").fetchall()
        return [self._row_to_withdrawal(row) for row in rows]

    # ------------------------------------------------------------------ tickets
    def fetch_ticket_by_request(self, request_id: str) -> ExclusiveDecisionTicket | None:
        """Look up the single stable ticket bound to a request id."""
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM exclusive_decision_tickets WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return _row_to_ticket(row) if row is not None else None

    def fetch_ticket_by_id(self, ticket_id: str) -> ExclusiveDecisionTicket | None:
        """Look up a ticket by primary key."""
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM exclusive_decision_tickets WHERE ticket_id = ?",
                (ticket_id,),
            ).fetchone()
            return _row_to_ticket(row) if row is not None else None

    def list_tickets(self, request_id: str | None = None, limit: int = 200) -> list[ExclusiveDecisionTicket]:
        """List persisted decision tickets."""
        bounded = max(1, min(int(limit), 5000))
        with self._db.read_connection() as conn:
            if request_id:
                rows = conn.execute(
                    "SELECT * FROM exclusive_decision_tickets WHERE request_id = ? "
                    "ORDER BY created_ts ASC LIMIT ?",
                    (request_id, bounded),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM exclusive_decision_tickets ORDER BY created_ts DESC LIMIT ?",
                    (bounded,),
                ).fetchall()
        return [_row_to_ticket(row) for row in rows]

    def insert_ticket(self, ticket: ExclusiveDecisionTicket) -> tuple[ExclusiveDecisionTicket, bool]:
        """Insert a finalized ticket exactly once; concurrent replay loses the race safely."""
        with self._db.transaction() as conn:
            payload = json.dumps(
                ticket.persistable_payload(), ensure_ascii=False, sort_keys=True
            )
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO exclusive_decision_tickets (
                    ticket_id, request_id, unit_id, request_ts, ticket_version, ticket_state,
                    identity_digest, payload_json, ticket_digest, created_ts, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket.ticket_id,
                    ticket.request_id,
                    ticket.unit_id,
                    ticket.request_ts,
                    ticket.ticket_version,
                    ticket.ticket_state,
                    ticket.identity_digest,
                    payload,
                    ticket.ticket_digest,
                    ticket.created_ts,
                    ticket.updated_ts,
                ),
            )
            if cursor.rowcount > 0:
                return ticket, True
            existing = conn.execute(
                "SELECT * FROM exclusive_decision_tickets WHERE request_id = ?",
                (ticket.request_id,),
            ).fetchone()
        assert existing is not None
        return _row_to_ticket(existing), False

    def amend_ticket(self, ticket: ExclusiveDecisionTicket) -> ExclusiveDecisionTicket:
        """Persist a version bump (late accepted records or a backfill) for an existing ticket."""
        with self._db.transaction() as conn:
            payload = json.dumps(
                ticket.persistable_payload(), ensure_ascii=False, sort_keys=True
            )
            conn.execute(
                """
                UPDATE exclusive_decision_tickets
                SET ticket_version = ?, ticket_state = ?, payload_json = ?, ticket_digest = ?,
                    updated_ts = ?
                WHERE ticket_id = ?
                """,
                (
                    ticket.ticket_version,
                    ticket.ticket_state,
                    payload,
                    ticket.ticket_digest,
                    ticket.updated_ts,
                    ticket.ticket_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM exclusive_decision_tickets WHERE ticket_id = ?",
                (ticket.ticket_id,),
            ).fetchone()
        assert row is not None
        return _row_to_ticket(row)

    def append_late_records(
        self,
        request_id: str,
        observations: tuple[tuple[str, str, int, bool, str], ...],
        recorded_ts: int,
    ) -> int:
        """Persist screened late records for audit; accepted flags never revive tombstones."""
        if not observations:
            return 0
        with self._db.transaction() as conn:
            inserted = 0
            for layer_id, arm_id, observed_ts, accepted, reason in observations:
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO exclusive_late_records (
                        request_id, layer_id, arm_id, observed_ts, accepted, reason, recorded_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        request_id,
                        layer_id,
                        arm_id,
                        observed_ts,
                        1 if accepted else 0,
                        reason,
                        recorded_ts,
                    ),
                )
                if cursor.rowcount > 0:
                    inserted += 1
            return inserted

    def list_late_records(self, request_id: str) -> list[dict]:
        """Return screened late records for one request, newest-last."""
        with self._db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM exclusive_late_records WHERE request_id = ? ORDER BY id ASC",
                (request_id,),
            ).fetchall()
        return [
            {
                "request_id": str(row["request_id"]),
                "layer_id": str(row["layer_id"]),
                "arm_id": str(row["arm_id"]),
                "observed_ts": int(row["observed_ts"]),
                "accepted": bool(row["accepted"]),
                "reason": str(row["reason"]),
                "recorded_ts": int(row["recorded_ts"]),
            }
            for row in rows
        ]

    def verify_all_ticket_digests(self) -> tuple[bool, int]:
        """Recompute every persisted ticket digest to prove the ledger is untampered."""
        with self._db.read_connection() as conn:
            rows = conn.execute("SELECT * FROM exclusive_decision_tickets ORDER BY id ASC").fetchall()
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            recomputed = compute_ticket_digest(payload)
            if recomputed != str(row["ticket_digest"]):
                raise TicketIntegrityError(
                    f"ticket digest mismatch for {row['ticket_id']}",
                    {"ticket_id": str(row["ticket_id"])},
                )
        return True, len(rows)
