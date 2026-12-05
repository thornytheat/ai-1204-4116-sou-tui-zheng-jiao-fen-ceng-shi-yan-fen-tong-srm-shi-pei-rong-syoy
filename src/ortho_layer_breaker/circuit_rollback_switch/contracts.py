"""Contracts for automated SRM circuit-breaker state transitions and rollbacks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ortho_layer_breaker.core.exp_state_db import InvalidTrafficPayloadError


@dataclass(frozen=True)
class CircuitBreakerPolicy:
    """Configuration controlling SRM circuit tripping and cooldown recovery."""

    consecutive_breaches_to_trip: int = 1
    cooldown_seconds: int = 300
    zero_exposure_instant_trip: bool = True

    def validate(self) -> None:
        if self.consecutive_breaches_to_trip < 1:
            raise InvalidTrafficPayloadError("consecutive_breaches_to_trip must be >= 1")
        if self.cooldown_seconds < 0:
            raise InvalidTrafficPayloadError("cooldown_seconds cannot be negative")


@dataclass(frozen=True)
class CircuitStateSnapshot:
    """Persisted SQLite WAL state of one experiment layer's circuit breaker."""

    layer_id: str
    state: str
    consecutive_breaches: int
    last_chi2: float
    last_p_value: float
    tripped_ts: int
    cooldown_until: int
    active_fallback_arm: str
    trip_reason: str
    trip_count: int
    updated_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "state": self.state,
            "consecutive_breaches": self.consecutive_breaches,
            "last_chi2": round(self.last_chi2, 6),
            "last_p_value": self.last_p_value,
            "tripped_ts": self.tripped_ts,
            "cooldown_until": self.cooldown_until,
            "active_fallback_arm": self.active_fallback_arm,
            "trip_reason": self.trip_reason,
            "trip_count": self.trip_count,
            "updated_ts": self.updated_ts,
        }


@dataclass(frozen=True)
class CircuitTripOutcome:
    """Result of evaluating an SRM report against a layer's circuit breaker."""

    layer_id: str
    tripped_now: bool
    already_tripped: bool
    state_snapshot: CircuitStateSnapshot
    previous_version: int | None
    new_version: int | None
    new_config_hash: str | None
    trip_id: str | None
    action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "tripped_now": self.tripped_now,
            "already_tripped": self.already_tripped,
            "action": self.action,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "new_config_hash": self.new_config_hash,
            "trip_id": self.trip_id,
            "state_snapshot": self.state_snapshot.to_dict(),
        }


@dataclass(frozen=True)
class CircuitResetCommand:
    """Command to reset a tripped layer back to a prior clean experiment version."""

    layer_id: str
    restore_version: int
    now_ts: int = 0
    force: bool = False
    reason: str = "manual_verified_recovery"
