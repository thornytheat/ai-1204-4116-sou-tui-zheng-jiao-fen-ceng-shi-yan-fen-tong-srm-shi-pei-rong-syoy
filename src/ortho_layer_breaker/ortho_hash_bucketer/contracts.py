"""Contracts for orthogonal multi-layer traffic bucketing and caching."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TrafficRoutingRequest:
    """Incoming online search or recommendation request for multi-layer assignment."""

    request_id: str
    unit_id: str
    request_ts: int
    platform: str = "ios"
    region: str = "cn-east"
    scene: str = "search_main"
    app_version: str = "7.5.0"
    user_segment: str = "general"
    attributes: dict[str, Any] = field(default_factory=dict)
    layer_ids: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TrafficRoutingRequest":
        layer_ids_raw = raw.get("layer_ids") or ()
        return cls(
            request_id=str(raw["request_id"]),
            unit_id=str(raw["unit_id"]),
            request_ts=int(raw.get("request_ts", 0)),
            platform=str(raw.get("platform", "ios")),
            region=str(raw.get("region", "cn-east")),
            scene=str(raw.get("scene", "search_main")),
            app_version=str(raw.get("app_version", "7.5.0")),
            user_segment=str(raw.get("user_segment", "general")),
            attributes=dict(raw.get("attributes") or {}),
            layer_ids=tuple(str(item) for item in layer_ids_raw),
        )


@dataclass(frozen=True)
class LayerAssignment:
    """Assignment result for a single orthogonal experiment layer."""

    layer_id: str
    config_version: int
    config_hash: str
    assigned_arm: str
    arm_role: str
    bucket_slot: int
    hash_fraction: float
    eligible: bool
    circuit_state: str
    reason_code: str
    cache_hit: bool
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "config_version": self.config_version,
            "config_hash": self.config_hash,
            "assigned_arm": self.assigned_arm,
            "arm_role": self.arm_role,
            "bucket_slot": self.bucket_slot,
            "hash_fraction": round(self.hash_fraction, 6),
            "eligible": self.eligible,
            "circuit_state": self.circuit_state,
            "reason_code": self.reason_code,
            "cache_hit": self.cache_hit,
            "params": dict(self.params),
        }


@dataclass(frozen=True)
class MultiLayerDecision:
    """Aggregated routing ticket across all evaluated orthogonal layers."""

    request_id: str
    unit_id: str
    request_ts: int
    assignments: tuple[LayerAssignment, ...]
    merged_params: dict[str, Any] = field(default_factory=dict)

    def arm_for_layer(self, layer_id: str) -> str | None:
        for item in self.assignments:
            if item.layer_id == layer_id:
                return item.assigned_arm
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "unit_id": self.unit_id,
            "request_ts": self.request_ts,
            "assignments": [item.to_dict() for item in self.assignments],
            "merged_params": dict(self.merged_params),
        }


@dataclass(frozen=True)
class BucketCacheEntry:
    """Cached deterministic layer assignment bound to a specific config_hash."""

    layer_id: str
    unit_id: str
    config_hash: str
    assignment: LayerAssignment


@dataclass(frozen=True)
class BucketerStats:
    """Operational telemetry for the orthogonal bucketer cache."""

    cache_size: int
    cache_hits: int
    cache_misses: int
    config_invalidations: int
    tracked_layer_hashes: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_size": self.cache_size,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "config_invalidations": self.config_invalidations,
            "tracked_layer_hashes": dict(self.tracked_layer_hashes),
        }
