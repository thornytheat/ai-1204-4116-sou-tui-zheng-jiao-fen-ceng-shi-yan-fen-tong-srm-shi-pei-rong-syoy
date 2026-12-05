"""SQLite WAL state database, atomic manifest I/O, and domain errors."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from typing import Any, Iterator


class OrthoLayerError(Exception):
    """Base error for orthogonal layer experimentation operations."""

    error_code: str = "ORTHO_LAYER_ERROR"

    def __init__(self, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail or {}


class ScheduleOverlapConflictError(OrthoLayerError):
    """Raised when a layer publish overlaps an active schedule window."""

    error_code = "SCHEDULE_OVERLAP_CONFLICT"


class StaleVersionConflictError(OrthoLayerError):
    """Raised when optimistic concurrency version locking fails."""

    error_code = "STALE_VERSION_CONFLICT"


class LayerNotFoundError(OrthoLayerError):
    """Raised when a target experiment layer does not exist."""

    error_code = "LAYER_NOT_FOUND"


class TargetingLeakageError(OrthoLayerError):
    """Raised when targeting predicates reference post-assignment outcomes."""

    error_code = "TARGETING_LEAKAGE_DETECTED"


class InvalidTrafficPayloadError(OrthoLayerError):
    """Raised when a traffic or config payload fails schema validation."""

    error_code = "INVALID_TRAFFIC_PAYLOAD"


class CircuitBreakerStateError(OrthoLayerError):
    """Raised when a circuit breaker state transition is invalid."""

    error_code = "CIRCUIT_BREAKER_STATE_ERROR"


class TicketNotFoundError(OrthoLayerError):
    """Raised when a decision ticket cannot be located by id or request id."""

    error_code = "TICKET_NOT_FOUND"


class ReplayIdentityConflictError(OrthoLayerError):
    """Raised when a request id is replayed with a different traffic identity."""

    error_code = "REPLAY_IDENTITY_CONFLICT"


class TicketIntegrityError(OrthoLayerError):
    """Raised when a persisted decision ticket fails its SHA-256 digest check."""

    error_code = "TICKET_INTEGRITY_FAILURE"


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS layer_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    layer_id TEXT NOT NULL,
    layer_name TEXT NOT NULL,
    layer_salt TEXT NOT NULL,
    version INTEGER NOT NULL,
    effective_from INTEGER NOT NULL,
    effective_to INTEGER NOT NULL,
    fallback_arm_id TEXT NOT NULL,
    arms_json TEXT NOT NULL,
    targeting_json TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    circuit_tripped INTEGER NOT NULL DEFAULT 0,
    rollback_source_version INTEGER,
    created_ts INTEGER NOT NULL,
    UNIQUE(layer_id, version)
);

CREATE INDEX IF NOT EXISTS idx_layer_versions_active
    ON layer_versions (layer_id, status, version DESC);

CREATE TABLE IF NOT EXISTS circuit_states (
    layer_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    consecutive_breaches INTEGER NOT NULL DEFAULT 0,
    last_chi2 REAL NOT NULL DEFAULT 0.0,
    last_p_value REAL NOT NULL DEFAULT 1.0,
    tripped_ts INTEGER NOT NULL DEFAULT 0,
    cooldown_until INTEGER NOT NULL DEFAULT 0,
    active_fallback_arm TEXT NOT NULL DEFAULT '',
    trip_reason TEXT NOT NULL DEFAULT '',
    trip_count INTEGER NOT NULL DEFAULT 0,
    updated_ts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS routing_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id TEXT NOT NULL UNIQUE,
    request_id TEXT NOT NULL,
    unit_id TEXT NOT NULL,
    layer_id TEXT NOT NULL,
    config_version INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    assigned_arm TEXT NOT NULL,
    bucket_slot INTEGER NOT NULL,
    eligible INTEGER NOT NULL,
    circuit_state TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    created_ts INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_routing_verdicts_layer_ts
    ON routing_verdicts (layer_id, created_ts DESC);

CREATE TABLE IF NOT EXISTS circuit_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id TEXT NOT NULL UNIQUE,
    layer_id TEXT NOT NULL,
    action TEXT NOT NULL,
    prev_version INTEGER NOT NULL,
    new_version INTEGER NOT NULL,
    fallback_arm_id TEXT NOT NULL,
    chi2_stat REAL NOT NULL,
    p_value REAL NOT NULL,
    trigger_reason TEXT NOT NULL,
    prev_digest TEXT NOT NULL,
    entry_digest TEXT NOT NULL,
    created_ts INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_circuit_audit_layer_ts
    ON circuit_audit_log (layer_id, created_ts DESC);

CREATE TABLE IF NOT EXISTS exclusive_decision_tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL UNIQUE,
    request_id TEXT NOT NULL UNIQUE,
    unit_id TEXT NOT NULL,
    request_ts INTEGER NOT NULL,
    ticket_version INTEGER NOT NULL,
    ticket_state TEXT NOT NULL,
    identity_digest TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    ticket_digest TEXT NOT NULL,
    created_ts INTEGER NOT NULL,
    updated_ts INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_exclusive_tickets_request
    ON exclusive_decision_tickets (request_id, created_ts DESC);

CREATE TABLE IF NOT EXISTS experiment_withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    experiment_id TEXT NOT NULL UNIQUE,
    layer_id TEXT NOT NULL,
    arm_id TEXT NOT NULL,
    withdrawn_ts INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    digest TEXT NOT NULL,
    created_ts INTEGER NOT NULL,
    UNIQUE(layer_id, arm_id)
);

CREATE INDEX IF NOT EXISTS idx_experiment_withdrawals_layer
    ON experiment_withdrawals (layer_id, withdrawn_ts DESC);

CREATE TABLE IF NOT EXISTS exclusive_late_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    layer_id TEXT NOT NULL,
    arm_id TEXT NOT NULL,
    observed_ts INTEGER NOT NULL,
    accepted INTEGER NOT NULL,
    reason TEXT NOT NULL,
    recorded_ts INTEGER NOT NULL,
    UNIQUE(request_id, layer_id, arm_id, observed_ts)
);

CREATE INDEX IF NOT EXISTS idx_late_records_request
    ON exclusive_late_records (request_id, id ASC);
"""


def canonical_json_digest(payload: Any) -> str:
    """Return a deterministic SHA-256 hex digest for JSON-serializable payloads."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def write_atomic_json(path: str | Path, payload: Any) -> Path:
    """Write JSON atomically using temporary file creation, fsync, and replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target


def read_json_file(path: str | Path) -> Any:
    """Read and parse a UTF-8 JSON file."""
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


class ExpStateDatabase:
    """Thread-safe SQLite WAL database manager shared across experiment modules."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA_SQL)
            finally:
                conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a serialized SQLite WAL transaction with automatic rollback on failure."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Open a read-only SQLite WAL connection."""
        with self._lock:
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    def journal_mode(self) -> str:
        """Return the active SQLite journal mode (expected 'wal')."""
        with self.read_connection() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"
