"""Public facade for SQLite WAL automated SRM circuit-breaker rollback switch."""

from ortho_layer_breaker.circuit_rollback_switch.contracts import (
    CircuitBreakerPolicy,
    CircuitResetCommand,
    CircuitStateSnapshot,
    CircuitTripOutcome,
)
from ortho_layer_breaker.circuit_rollback_switch.service import CircuitRollbackSwitchService

__all__ = [
    "CircuitBreakerPolicy",
    "CircuitResetCommand",
    "CircuitRollbackSwitchService",
    "CircuitStateSnapshot",
    "CircuitTripOutcome",
]
