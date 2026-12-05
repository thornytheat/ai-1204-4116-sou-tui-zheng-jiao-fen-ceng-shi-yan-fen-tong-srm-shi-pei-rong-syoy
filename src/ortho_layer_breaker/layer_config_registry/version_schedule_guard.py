"""SQLite WAL version schedule guard implementing TRAP-25 and TRAP-26."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from ortho_layer_breaker.core.exp_state_db import (
    ExpStateDatabase,
    InvalidTrafficPayloadError,
    LayerNotFoundError,
    ScheduleOverlapConflictError,
    StaleVersionConflictError,
    canonical_json_digest,
)
from ortho_layer_breaker.layer_config_registry.contracts import (
    BucketArmSpec,
    LayerConfigVersion,
    LayerScheduleWindow,
    PublishLayerCommand,
    PublishLayerResult,
    RollbackLayerCommand,
)


def compute_layer_config_hash(
    layer_id: str,
    version: int,
    layer_salt: str,
    effective_from: int,
    effective_to: int,
    fallback_arm_id: str,
    arms: tuple[BucketArmSpec, ...],
    targeting: dict[str, Any],
    circuit_tripped: bool,
) -> str:
    """Compute a canonical SHA-256 hash capturing all routing-relevant layer fields."""
    payload = {
        "layer_id": layer_id,
        "version": version,
        "layer_salt": layer_salt,
        "effective_from": effective_from,
        "effective_to": effective_to,
        "fallback_arm_id": fallback_arm_id,
        "arms": [arm.to_dict() for arm in arms],
        "targeting": targeting,
        "circuit_tripped": bool(circuit_tripped),
    }
    return canonical_json_digest(payload)[:24]


def validate_publish_command(cmd: PublishLayerCommand) -> None:
    """Validate structural invariants for a layer publish command."""
    if not cmd.layer_id or not cmd.layer_id.strip():
        raise InvalidTrafficPayloadError("layer_id must be non-empty")
    if not cmd.layer_salt or not cmd.layer_salt.strip():
        raise InvalidTrafficPayloadError("layer_salt must be non-empty")
    if cmd.expected_version < 0:
        raise InvalidTrafficPayloadError("expected_version cannot be negative")
    LayerScheduleWindow(cmd.effective_from, cmd.effective_to).validate()
    if not cmd.arms:
        raise InvalidTrafficPayloadError(f"layer {cmd.layer_id} requires at least one arm")
    seen_arms: set[str] = set()
    for arm in cmd.arms:
        arm.validate()
        if arm.arm_id in seen_arms:
            raise InvalidTrafficPayloadError(f"duplicate arm_id {arm.arm_id} in layer {cmd.layer_id}")
        seen_arms.add(arm.arm_id)
    if cmd.fallback_arm_id not in seen_arms:
        raise InvalidTrafficPayloadError(
            f"fallback_arm_id '{cmd.fallback_arm_id}' not found in layer arms",
            {"layer_id": cmd.layer_id, "available_arms": sorted(seen_arms)},
        )


def row_to_layer_version(row: sqlite3.Row) -> LayerConfigVersion:
    """Hydrate a LayerConfigVersion dataclass from a SQLite row."""
    raw_arms = json.loads(row["arms_json"])
    raw_targeting = json.loads(row["targeting_json"])
    return LayerConfigVersion(
        layer_id=str(row["layer_id"]),
        layer_name=str(row["layer_name"]),
        layer_salt=str(row["layer_salt"]),
        version=int(row["version"]),
        effective_from=int(row["effective_from"]),
        effective_to=int(row["effective_to"]),
        fallback_arm_id=str(row["fallback_arm_id"]),
        arms=tuple(BucketArmSpec.from_dict(item) for item in raw_arms),
        targeting=dict(raw_targeting),
        config_hash=str(row["config_hash"]),
        status=str(row["status"]),
        circuit_tripped=bool(row["circuit_tripped"]),
        rollback_source_version=(
            int(row["rollback_source_version"])
            if row["rollback_source_version"] is not None
            else None
        ),
        created_ts=int(row["created_ts"]),
    )


class VersionScheduleGuard:
    """Persistence guard enforcing optimistic locks and half-open schedule non-overlap."""

    def __init__(self, db: ExpStateDatabase) -> None:
        self._db = db

    def _fetch_latest_version_number(self, conn: sqlite3.Connection, layer_id: str) -> int:
        row = conn.execute(
            "SELECT MAX(version) AS max_ver FROM layer_versions WHERE layer_id = ?",
            (layer_id,),
        ).fetchone()
        if row is None or row["max_ver"] is None:
            return 0
        return int(row["max_ver"])

    def _find_schedule_conflicts(
        self,
        conn: sqlite3.Connection,
        layer_id: str,
        candidate: LayerScheduleWindow,
        exclude_versions: set[int] | None = None,
    ) -> list[LayerConfigVersion]:
        """TRAP-25: Detect half-open [effective_from, effective_to) overlaps on live versions."""
        excluded = exclude_versions or set()
        rows = conn.execute(
            """
            SELECT * FROM layer_versions
            WHERE layer_id = ? AND status IN ('ACTIVE', 'SCHEDULED')
            ORDER BY version ASC
            """,
            (layer_id,),
        ).fetchall()
        conflicts: list[LayerConfigVersion] = []
        for row in rows:
            existing = row_to_layer_version(row)
            if existing.version in excluded:
                continue
            if candidate.overlaps(existing.schedule_window()):
                conflicts.append(existing)
        return conflicts

    def publish_with_guards(self, cmd: PublishLayerCommand) -> PublishLayerResult:
        """Persist a layer config version with optimistic lock (TRAP-26) and overlap check (TRAP-25)."""
        validate_publish_command(cmd)
        publish_ts = cmd.publish_ts if cmd.publish_ts > 0 else int(time.time())
        candidate_window = LayerScheduleWindow(cmd.effective_from, cmd.effective_to)

        with self._db.transaction() as conn:
            current_version = self._fetch_latest_version_number(conn, cmd.layer_id)
            if cmd.expected_version != current_version:
                raise StaleVersionConflictError(
                    f"stale publish for layer '{cmd.layer_id}': expected version "
                    f"{cmd.expected_version}, but latest version is {current_version}",
                    {
                        "layer_id": cmd.layer_id,
                        "expected_version": cmd.expected_version,
                        "current_version": current_version,
                    },
                )

            superseded_version: int | None = None
            excluded_versions: set[int] = set()
            if cmd.supersede_active and current_version > 0:
                active_row = conn.execute(
                    """
                    SELECT version FROM layer_versions
                    WHERE layer_id = ? AND status = 'ACTIVE'
                    ORDER BY version DESC LIMIT 1
                    """,
                    (cmd.layer_id,),
                ).fetchone()
                if active_row is not None:
                    superseded_version = int(active_row["version"])
                    excluded_versions.add(superseded_version)

            conflicts = self._find_schedule_conflicts(
                conn,
                cmd.layer_id,
                candidate_window,
                exclude_versions=excluded_versions,
            )
            if conflicts:
                first = conflicts[0]
                raise ScheduleOverlapConflictError(
                    f"effective window [{cmd.effective_from}, {cmd.effective_to}) for layer "
                    f"'{cmd.layer_id}' overlaps existing version {first.version} "
                    f"[{first.effective_from}, {first.effective_to})",
                    {
                        "layer_id": cmd.layer_id,
                        "conflicting_version": first.version,
                        "existing_window": [first.effective_from, first.effective_to],
                        "candidate_window": [cmd.effective_from, cmd.effective_to],
                    },
                )

            if superseded_version is not None:
                conn.execute(
                    "UPDATE layer_versions SET status = 'SUPERSEDED' WHERE layer_id = ? AND version = ?",
                    (cmd.layer_id, superseded_version),
                )

            new_version = current_version + 1
            config_hash = compute_layer_config_hash(
                layer_id=cmd.layer_id,
                version=new_version,
                layer_salt=cmd.layer_salt,
                effective_from=cmd.effective_from,
                effective_to=cmd.effective_to,
                fallback_arm_id=cmd.fallback_arm_id,
                arms=cmd.arms,
                targeting=cmd.targeting,
                circuit_tripped=False,
            )
            conn.execute(
                """
                INSERT INTO layer_versions (
                    layer_id, layer_name, layer_salt, version, effective_from, effective_to,
                    fallback_arm_id, arms_json, targeting_json, config_hash, status,
                    circuit_tripped, rollback_source_version, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', 0, NULL, ?)
                """,
                (
                    cmd.layer_id,
                    cmd.layer_name,
                    cmd.layer_salt,
                    new_version,
                    cmd.effective_from,
                    cmd.effective_to,
                    cmd.fallback_arm_id,
                    json.dumps([arm.to_dict() for arm in cmd.arms], ensure_ascii=False),
                    json.dumps(cmd.targeting, ensure_ascii=False),
                    config_hash,
                    publish_ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM layer_versions WHERE layer_id = ? AND version = ?",
                (cmd.layer_id, new_version),
            ).fetchone()
            return PublishLayerResult(
                published=row_to_layer_version(row),
                superseded_version=superseded_version,
                previous_version=current_version,
            )

    def apply_fallback_rollback(self, cmd: RollbackLayerCommand) -> tuple[LayerConfigVersion, LayerConfigVersion]:
        """Atomically trip an active layer into a 100% fallback control version."""
        tripped_ts = cmd.tripped_ts if cmd.tripped_ts > 0 else int(time.time())
        with self._db.transaction() as conn:
            active_row = conn.execute(
                """
                SELECT * FROM layer_versions
                WHERE layer_id = ? AND status = 'ACTIVE'
                ORDER BY version DESC LIMIT 1
                """,
                (cmd.layer_id,),
            ).fetchone()
            if active_row is None:
                raise LayerNotFoundError(
                    f"no active layer found for rollback: '{cmd.layer_id}'",
                    {"layer_id": cmd.layer_id},
                )
            prev_cfg = row_to_layer_version(active_row)
            target_arm_id = cmd.fallback_arm_id or prev_cfg.fallback_arm_id
            matched_arm = next((a for a in prev_cfg.arms if a.arm_id == target_arm_id), None)
            if matched_arm is None:
                raise InvalidTrafficPayloadError(
                    f"fallback arm '{target_arm_id}' missing from layer '{cmd.layer_id}'"
                )

            fallback_arms = (
                BucketArmSpec(
                    arm_id=matched_arm.arm_id,
                    arm_role="fallback",
                    log_weight=0.0,
                    target_ratio=1.0,
                    params=dict(matched_arm.params),
                ),
            )
            next_version = self._fetch_latest_version_number(conn, cmd.layer_id) + 1
            new_hash = compute_layer_config_hash(
                layer_id=prev_cfg.layer_id,
                version=next_version,
                layer_salt=prev_cfg.layer_salt,
                effective_from=prev_cfg.effective_from,
                effective_to=prev_cfg.effective_to,
                fallback_arm_id=target_arm_id,
                arms=fallback_arms,
                targeting=prev_cfg.targeting,
                circuit_tripped=True,
            )
            conn.execute(
                "UPDATE layer_versions SET status = 'ROLLED_BACK' WHERE layer_id = ? AND version = ?",
                (cmd.layer_id, prev_cfg.version),
            )
            conn.execute(
                """
                INSERT INTO layer_versions (
                    layer_id, layer_name, layer_salt, version, effective_from, effective_to,
                    fallback_arm_id, arms_json, targeting_json, config_hash, status,
                    circuit_tripped, rollback_source_version, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', 1, ?, ?)
                """,
                (
                    prev_cfg.layer_id,
                    prev_cfg.layer_name,
                    prev_cfg.layer_salt,
                    next_version,
                    prev_cfg.effective_from,
                    prev_cfg.effective_to,
                    target_arm_id,
                    json.dumps([a.to_dict() for a in fallback_arms], ensure_ascii=False),
                    json.dumps(prev_cfg.targeting, ensure_ascii=False),
                    new_hash,
                    prev_cfg.version,
                    tripped_ts,
                ),
            )
            new_row = conn.execute(
                "SELECT * FROM layer_versions WHERE layer_id = ? AND version = ?",
                (cmd.layer_id, next_version),
            ).fetchone()
            return prev_cfg, row_to_layer_version(new_row)

    def fetch_active_for_timestamp(self, layer_id: str, now_ts: int | None = None) -> LayerConfigVersion | None:
        """Return the active layer version matching now_ts (or latest ACTIVE if now_ts is None)."""
        with self._db.read_connection() as conn:
            if now_ts is None:
                row = conn.execute(
                    """
                    SELECT * FROM layer_versions
                    WHERE layer_id = ? AND status = 'ACTIVE'
                    ORDER BY version DESC LIMIT 1
                    """,
                    (layer_id,),
                ).fetchone()
                return row_to_layer_version(row) if row is not None else None
            rows = conn.execute(
                """
                SELECT * FROM layer_versions
                WHERE layer_id = ? AND status = 'ACTIVE'
                  AND effective_from <= ? AND ? < effective_to
                ORDER BY version DESC LIMIT 1
                """,
                (layer_id, now_ts, now_ts),
            ).fetchall()
            return row_to_layer_version(rows[0]) if rows else None

    def fetch_all_active(self, now_ts: int | None = None) -> list[LayerConfigVersion]:
        """List active layer versions across all orthogonal layers."""
        with self._db.read_connection() as conn:
            if now_ts is None:
                rows = conn.execute(
                    """
                    SELECT lv.*
                    FROM layer_versions lv
                    INNER JOIN (
                        SELECT layer_id, MAX(version) AS max_ver
                        FROM layer_versions
                        WHERE status = 'ACTIVE'
                        GROUP BY layer_id
                    ) latest
                    ON lv.layer_id = latest.layer_id AND lv.version = latest.max_ver
                    ORDER BY lv.layer_id ASC
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT lv.*
                    FROM layer_versions lv
                    INNER JOIN (
                        SELECT layer_id, MAX(version) AS max_ver
                        FROM layer_versions
                        WHERE status = 'ACTIVE'
                          AND effective_from <= ? AND ? < effective_to
                        GROUP BY layer_id
                    ) latest
                    ON lv.layer_id = latest.layer_id AND lv.version = latest.max_ver
                    ORDER BY lv.layer_id ASC
                    """,
                    (now_ts, now_ts),
                ).fetchall()
            return [row_to_layer_version(r) for r in rows]

    def fetch_version_history(self, layer_id: str) -> list[LayerConfigVersion]:
        """Return all historical versions for a layer ordered from oldest to newest."""
        with self._db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM layer_versions WHERE layer_id = ? ORDER BY version ASC",
                (layer_id,),
            ).fetchall()
            return [row_to_layer_version(r) for r in rows]
