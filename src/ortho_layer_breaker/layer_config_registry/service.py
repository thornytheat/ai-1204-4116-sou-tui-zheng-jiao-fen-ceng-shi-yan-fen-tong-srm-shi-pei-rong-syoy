"""Service layer for managing orthogonal experiment layer configurations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ortho_layer_breaker.core.exp_state_db import (
    ExpStateDatabase,
    LayerNotFoundError,
    read_json_file,
)
from ortho_layer_breaker.layer_config_registry.contracts import (
    BucketArmSpec,
    LayerConfigVersion,
    PublishLayerCommand,
    PublishLayerResult,
    RollbackLayerCommand,
)
from ortho_layer_breaker.layer_config_registry.version_schedule_guard import (
    VersionScheduleGuard,
)


class LayerConfigRegistryService:
    """High-level registry service for versioned orthogonal experiment layers."""

    def __init__(self, db: ExpStateDatabase) -> None:
        self._guard = VersionScheduleGuard(db)

    def publish_layer(self, command: PublishLayerCommand) -> PublishLayerResult:
        """Publish a new layer version with optimistic lock and schedule overlap checks."""
        return self._guard.publish_with_guards(command)

    def publish_from_dict(self, payload: dict[str, Any]) -> PublishLayerResult:
        """Build a PublishLayerCommand from raw JSON dictionary and persist it."""
        arms = tuple(BucketArmSpec.from_dict(item) for item in payload.get("arms", []))
        cmd = PublishLayerCommand(
            layer_id=str(payload["layer_id"]),
            layer_name=str(payload.get("layer_name", payload["layer_id"])),
            layer_salt=str(payload["layer_salt"]),
            expected_version=int(payload.get("expected_version", 0)),
            effective_from=int(payload["effective_from"]),
            effective_to=int(payload["effective_to"]),
            fallback_arm_id=str(payload["fallback_arm_id"]),
            arms=arms,
            targeting=dict(payload.get("targeting") or {}),
            supersede_active=bool(payload.get("supersede_active", False)),
            publish_ts=int(payload.get("publish_ts", 0)),
        )
        return self.publish_layer(cmd)

    def bootstrap_from_config_file(self, config_path: str | Path) -> list[LayerConfigVersion]:
        """Load initial layer definitions from a JSON config file if not yet present."""
        raw = read_json_file(config_path)
        published: list[LayerConfigVersion] = []
        for item in raw.get("layers", []):
            layer_id = str(item["layer_id"])
            existing = self.get_active_layer(layer_id)
            if existing is not None:
                published.append(existing)
                continue
            payload = dict(item)
            payload["expected_version"] = 0
            result = self.publish_from_dict(payload)
            published.append(result.published)
        return published

    def get_active_layer(self, layer_id: str, now_ts: int | None = None) -> LayerConfigVersion | None:
        """Fetch active layer version for a given timestamp or latest active version."""
        return self._guard.fetch_active_for_timestamp(layer_id, now_ts=now_ts)

    def require_active_layer(self, layer_id: str, now_ts: int | None = None) -> LayerConfigVersion:
        """Fetch active layer version or raise LayerNotFoundError."""
        found = self.get_active_layer(layer_id, now_ts=now_ts)
        if found is None:
            raise LayerNotFoundError(f"active layer '{layer_id}' not found", {"layer_id": layer_id})
        return found

    def list_active_layers(self, now_ts: int | None = None) -> list[LayerConfigVersion]:
        """List all active orthogonal layers sorted by layer_id."""
        return self._guard.fetch_all_active(now_ts=now_ts)

    def get_version_history(self, layer_id: str) -> list[LayerConfigVersion]:
        """Return full version history for a layer."""
        return self._guard.fetch_version_history(layer_id)

    def apply_circuit_fallback(self, command: RollbackLayerCommand) -> tuple[LayerConfigVersion, LayerConfigVersion]:
        """Atomically transition an active layer to its fallback control arm."""
        return self._guard.apply_fallback_rollback(command)

    def restore_version(self, layer_id: str, target_version: int, restore_ts: int = 0) -> PublishLayerResult:
        """Restore a historical version as a new active version via superseding publish."""
        history = self.get_version_history(layer_id)
        if not history:
            raise LayerNotFoundError(f"layer '{layer_id}' does not exist")
        source = next((v for v in history if v.version == target_version), None)
        if source is None:
            raise LayerNotFoundError(
                f"version {target_version} not found for layer '{layer_id}'",
                {"layer_id": layer_id, "target_version": target_version},
            )
        latest_version = history[-1].version
        cmd = PublishLayerCommand(
            layer_id=source.layer_id,
            layer_name=source.layer_name,
            layer_salt=source.layer_salt,
            expected_version=latest_version,
            effective_from=source.effective_from,
            effective_to=source.effective_to,
            fallback_arm_id=source.fallback_arm_id,
            arms=source.arms,
            targeting=dict(source.targeting),
            supersede_active=True,
            publish_ts=restore_ts,
        )
        return self.publish_layer(cmd)
