"""SQLite WAL state machine managing SRM circuit tripping, cooldowns, and recovery."""

from __future__ import annotations

import sqlite3
import time

from ortho_layer_breaker.circuit_rollback_switch.contracts import (
    CircuitBreakerPolicy,
    CircuitStateSnapshot,
)
from ortho_layer_breaker.core.exp_state_db import (
    CircuitBreakerStateError,
    ExpStateDatabase,
)

STATE_CLOSED = "CLOSED"
STATE_TRIPPED_FALLBACK = "TRIPPED_FALLBACK"
STATE_HALF_OPEN_PROBE = "HALF_OPEN_PROBE"


def _row_to_snapshot(row: sqlite3.Row) -> CircuitStateSnapshot:
    return CircuitStateSnapshot(
        layer_id=str(row["layer_id"]),
        state=str(row["state"]),
        consecutive_breaches=int(row["consecutive_breaches"]),
        last_chi2=float(row["last_chi2"]),
        last_p_value=float(row["last_p_value"]),
        tripped_ts=int(row["tripped_ts"]),
        cooldown_until=int(row["cooldown_until"]),
        active_fallback_arm=str(row["active_fallback_arm"]),
        trip_reason=str(row["trip_reason"]),
        trip_count=int(row["trip_count"]),
        updated_ts=int(row["updated_ts"]),
    )


def default_closed_snapshot(layer_id: str) -> CircuitStateSnapshot:
    """Create a baseline CLOSED state snapshot for an uninitialized layer."""
    return CircuitStateSnapshot(
        layer_id=layer_id,
        state=STATE_CLOSED,
        consecutive_breaches=0,
        last_chi2=0.0,
        last_p_value=1.0,
        tripped_ts=0,
        cooldown_until=0,
        active_fallback_arm="",
        trip_reason="",
        trip_count=0,
        updated_ts=0,
    )


class BreakerStateMachine:
    """Persistent finite-state store for orthogonal experiment layer circuit breakers."""

    def __init__(self, db: ExpStateDatabase) -> None:
        self._db = db

    def get_state(self, layer_id: str) -> CircuitStateSnapshot:
        """Read current persisted circuit state for a layer."""
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            return _row_to_snapshot(row) if row is not None else default_closed_snapshot(layer_id)

    def list_states(self) -> list[CircuitStateSnapshot]:
        """List all persisted layer circuit states sorted by layer_id."""
        with self._db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM circuit_states ORDER BY layer_id ASC"
            ).fetchall()
            return [_row_to_snapshot(r) for r in rows]

    def record_healthy_observation(
        self,
        layer_id: str,
        chi2_stat: float,
        p_value: float,
        now_ts: int = 0,
    ) -> CircuitStateSnapshot:
        """Reset consecutive breach counter on healthy observation while preserving tripped state."""
        ts = now_ts if now_ts > 0 else int(time.time())
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            current = _row_to_snapshot(row) if row is not None else default_closed_snapshot(layer_id)
            next_state = current.state
            if current.state == STATE_HALF_OPEN_PROBE:
                next_state = STATE_CLOSED
            conn.execute(
                """
                INSERT INTO circuit_states (
                    layer_id, state, consecutive_breaches, last_chi2, last_p_value,
                    tripped_ts, cooldown_until, active_fallback_arm, trip_reason,
                    trip_count, updated_ts
                ) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(layer_id) DO UPDATE SET
                    state = excluded.state,
                    consecutive_breaches = 0,
                    last_chi2 = excluded.last_chi2,
                    last_p_value = excluded.last_p_value,
                    updated_ts = excluded.updated_ts
                """,
                (
                    layer_id,
                    next_state,
                    float(chi2_stat),
                    float(p_value),
                    current.tripped_ts,
                    current.cooldown_until,
                    current.active_fallback_arm,
                    current.trip_reason,
                    current.trip_count,
                    ts,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            return _row_to_snapshot(saved)

    def record_breach_and_check_trip(
        self,
        layer_id: str,
        chi2_stat: float,
        p_value: float,
        report_status: str,
        reason: str,
        policy: CircuitBreakerPolicy,
        now_ts: int = 0,
    ) -> tuple[bool, CircuitStateSnapshot]:
        """Increment breach counter and decide whether the circuit should trip immediately."""
        policy.validate()
        ts = now_ts if now_ts > 0 else int(time.time())
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            current = _row_to_snapshot(row) if row is not None else default_closed_snapshot(layer_id)
            if current.state == STATE_TRIPPED_FALLBACK:
                conn.execute(
                    """
                    UPDATE circuit_states
                    SET last_chi2 = ?, last_p_value = ?, updated_ts = ?
                    WHERE layer_id = ?
                    """,
                    (float(chi2_stat), float(p_value), ts, layer_id),
                )
                refreshed = conn.execute(
                    "SELECT * FROM circuit_states WHERE layer_id = ?",
                    (layer_id,),
                ).fetchone()
                return False, _row_to_snapshot(refreshed)

            new_breaches = current.consecutive_breaches + 1
            instant_critical = (
                policy.zero_exposure_instant_trip
                and report_status in {"CRITICAL_ZERO_EXPOSURE", "UNEXPECTED_ARM_LEAK"}
            )
            should_trip = instant_critical or new_breaches >= policy.consecutive_breaches_to_trip

            conn.execute(
                """
                INSERT INTO circuit_states (
                    layer_id, state, consecutive_breaches, last_chi2, last_p_value,
                    tripped_ts, cooldown_until, active_fallback_arm, trip_reason,
                    trip_count, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(layer_id) DO UPDATE SET
                    consecutive_breaches = excluded.consecutive_breaches,
                    last_chi2 = excluded.last_chi2,
                    last_p_value = excluded.last_p_value,
                    trip_reason = excluded.trip_reason,
                    updated_ts = excluded.updated_ts
                """,
                (
                    layer_id,
                    current.state,
                    new_breaches,
                    float(chi2_stat),
                    float(p_value),
                    current.tripped_ts,
                    current.cooldown_until,
                    current.active_fallback_arm,
                    reason,
                    current.trip_count,
                    ts,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            return should_trip, _row_to_snapshot(saved)

    def mark_tripped(
        self,
        layer_id: str,
        fallback_arm_id: str,
        reason: str,
        chi2_stat: float,
        p_value: float,
        cooldown_seconds: int,
        now_ts: int = 0,
    ) -> CircuitStateSnapshot:
        """Persist TRIPPED_FALLBACK transition and cooldown deadline."""
        ts = now_ts if now_ts > 0 else int(time.time())
        cooldown_until = ts + max(0, int(cooldown_seconds))
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT trip_count, consecutive_breaches FROM circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            prev_trips = int(row["trip_count"]) if row is not None else 0
            breaches = int(row["consecutive_breaches"]) if row is not None else 1
            conn.execute(
                """
                INSERT INTO circuit_states (
                    layer_id, state, consecutive_breaches, last_chi2, last_p_value,
                    tripped_ts, cooldown_until, active_fallback_arm, trip_reason,
                    trip_count, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(layer_id) DO UPDATE SET
                    state = excluded.state,
                    consecutive_breaches = excluded.consecutive_breaches,
                    last_chi2 = excluded.last_chi2,
                    last_p_value = excluded.last_p_value,
                    tripped_ts = excluded.tripped_ts,
                    cooldown_until = excluded.cooldown_until,
                    active_fallback_arm = excluded.active_fallback_arm,
                    trip_reason = excluded.trip_reason,
                    trip_count = excluded.trip_count,
                    updated_ts = excluded.updated_ts
                """,
                (
                    layer_id,
                    STATE_TRIPPED_FALLBACK,
                    max(1, breaches),
                    float(chi2_stat),
                    float(p_value),
                    ts,
                    cooldown_until,
                    fallback_arm_id,
                    reason,
                    prev_trips + 1,
                    ts,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            return _row_to_snapshot(saved)

    def mark_recovered(
        self,
        layer_id: str,
        now_ts: int = 0,
        force: bool = False,
        target_state: str = STATE_CLOSED,
    ) -> CircuitStateSnapshot:
        """Reset a tripped circuit after cooldown expiry (or force override)."""
        ts = now_ts if now_ts > 0 else int(time.time())
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            if row is None:
                return default_closed_snapshot(layer_id)
            current = _row_to_snapshot(row)
            if current.state == STATE_TRIPPED_FALLBACK and not force and ts < current.cooldown_until:
                raise CircuitBreakerStateError(
                    f"layer '{layer_id}' is still in cooldown until {current.cooldown_until} (now={ts})",
                    {
                        "layer_id": layer_id,
                        "cooldown_until": current.cooldown_until,
                        "now_ts": ts,
                    },
                )
            conn.execute(
                """
                UPDATE circuit_states
                SET state = ?, consecutive_breaches = 0, active_fallback_arm = '',
                    trip_reason = '', cooldown_until = 0, updated_ts = ?
                WHERE layer_id = ?
                """,
                (target_state, ts, layer_id),
            )
            saved = conn.execute(
                "SELECT * FROM circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            return _row_to_snapshot(saved)
