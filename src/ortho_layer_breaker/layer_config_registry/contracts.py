"""Contracts for orthogonal experiment layer versioning and schedule windows."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from ortho_layer_breaker.core.exp_state_db import InvalidTrafficPayloadError


@dataclass(frozen=True)
class BucketArmSpec:
    """Single experiment arm definition inside an orthogonal layer."""

    arm_id: str
    arm_role: str
    log_weight: float
    target_ratio: float
    params: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if not self.arm_id or not self.arm_id.strip():
            raise InvalidTrafficPayloadError("arm_id must be a non-empty string")
        if self.arm_role not in {"control", "treatment", "fallback"}:
            raise InvalidTrafficPayloadError(f"unsupported arm_role: {self.arm_role}")
        if not math.isfinite(self.log_weight):
            raise InvalidTrafficPayloadError(f"arm {self.arm_id} log_weight must be finite")
        if not math.isfinite(self.target_ratio) or self.target_ratio < 0.0:
            raise InvalidTrafficPayloadError(f"arm {self.arm_id} target_ratio must be >= 0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "arm_role": self.arm_role,
            "log_weight": float(self.log_weight),
            "target_ratio": float(self.target_ratio),
            "params": dict(self.params),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BucketArmSpec":
        spec = cls(
            arm_id=str(raw["arm_id"]),
            arm_role=str(raw.get("arm_role", "treatment")),
            log_weight=float(raw.get("log_weight", 0.0)),
            target_ratio=float(raw.get("target_ratio", 0.0)),
            params=dict(raw.get("params") or {}),
        )
        spec.validate()
        return spec


@dataclass(frozen=True)
class LayerScheduleWindow:
    """Half-open effective schedule window [effective_from, effective_to)."""

    effective_from: int
    effective_to: int

    def validate(self) -> None:
        if self.effective_from >= self.effective_to:
            raise InvalidTrafficPayloadError(
                "effective_from must be strictly less than effective_to",
                {"effective_from": self.effective_from, "effective_to": self.effective_to},
            )

    def contains(self, timestamp: int) -> bool:
        return self.effective_from <= timestamp < self.effective_to

    def overlaps(self, other: "LayerScheduleWindow") -> bool:
        return self.effective_from < other.effective_to and other.effective_from < self.effective_to


@dataclass(frozen=True)
class LayerConfigVersion:
    """Immutable persisted version of an orthogonal experiment layer."""

    layer_id: str
    layer_name: str
    layer_salt: str
    version: int
    effective_from: int
    effective_to: int
    fallback_arm_id: str
    arms: tuple[BucketArmSpec, ...]
    targeting: dict[str, Any]
    config_hash: str
    status: str = "ACTIVE"
    circuit_tripped: bool = False
    rollback_source_version: int | None = None
    created_ts: int = 0

    def schedule_window(self) -> LayerScheduleWindow:
        return LayerScheduleWindow(self.effective_from, self.effective_to)

    def expected_ratios(self) -> dict[str, float]:
        total = sum(arm.target_ratio for arm in self.arms)
        if total <= 0.0:
            uniform = 1.0 / max(1, len(self.arms))
            return {arm.arm_id: uniform for arm in self.arms}
        return {arm.arm_id: arm.target_ratio / total for arm in self.arms}

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "layer_name": self.layer_name,
            "layer_salt": self.layer_salt,
            "version": self.version,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "fallback_arm_id": self.fallback_arm_id,
            "arms": [arm.to_dict() for arm in self.arms],
            "targeting": dict(self.targeting),
            "config_hash": self.config_hash,
            "status": self.status,
            "circuit_tripped": self.circuit_tripped,
            "rollback_source_version": self.rollback_source_version,
            "created_ts": self.created_ts,
        }


@dataclass(frozen=True)
class PublishLayerCommand:
    """Command to publish a new version of an experiment layer."""

    layer_id: str
    layer_name: str
    layer_salt: str
    expected_version: int
    effective_from: int
    effective_to: int
    fallback_arm_id: str
    arms: tuple[BucketArmSpec, ...]
    targeting: dict[str, Any] = field(default_factory=dict)
    supersede_active: bool = False
    publish_ts: int = 0


@dataclass(frozen=True)
class PublishLayerResult:
    """Outcome of a versioned layer publish transaction."""

    published: LayerConfigVersion
    superseded_version: int | None
    previous_version: int


@dataclass(frozen=True)
class RollbackLayerCommand:
    """Command triggered by SRM circuit breaker to fall back a layer."""

    layer_id: str
    reason: str
    fallback_arm_id: str | None = None
    tripped_ts: int = 0
