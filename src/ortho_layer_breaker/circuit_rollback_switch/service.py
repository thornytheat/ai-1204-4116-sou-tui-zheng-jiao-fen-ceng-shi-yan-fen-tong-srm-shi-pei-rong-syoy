"""Service coordinating SRM detection, registry rollback, and audit ledger propagation."""

from __future__ import annotations

import time

from ortho_layer_breaker.circuit_rollback_switch.breaker_state_machine import (
    STATE_CLOSED,
    STATE_TRIPPED_FALLBACK,
    BreakerStateMachine,
)
from ortho_layer_breaker.circuit_rollback_switch.contracts import (
    CircuitBreakerPolicy,
    CircuitResetCommand,
    CircuitStateSnapshot,
    CircuitTripOutcome,
)
from ortho_layer_breaker.core.exp_state_db import ExpStateDatabase
from ortho_layer_breaker.exp_verdict_ledger.service import ExpVerdictLedgerService
from ortho_layer_breaker.layer_config_registry.contracts import RollbackLayerCommand
from ortho_layer_breaker.layer_config_registry.service import LayerConfigRegistryService
from ortho_layer_breaker.srm_chisq_monitor.contracts import (
    SrmEvaluationReport,
    SrmThresholdPolicy,
)
from ortho_layer_breaker.srm_chisq_monitor.service import SrmChisqMonitorService


class CircuitRollbackSwitchService:
    """Propagates SRM circuit-trips across registry config state and audit ledger."""

    def __init__(
        self,
        db: ExpStateDatabase,
        registry: LayerConfigRegistryService,
        srm_monitor: SrmChisqMonitorService,
        ledger: ExpVerdictLedgerService,
        policy: CircuitBreakerPolicy | None = None,
    ) -> None:
        self._machine = BreakerStateMachine(db)
        self._registry = registry
        self._srm_monitor = srm_monitor
        self._ledger = ledger
        self._policy = policy or CircuitBreakerPolicy()
        self._policy.validate()

    def get_state(self, layer_id: str) -> CircuitStateSnapshot:
        """Inspect persisted circuit breaker state for a layer."""
        return self._machine.get_state(layer_id)

    def list_states(self) -> list[CircuitStateSnapshot]:
        """List all persisted layer circuit breaker states."""
        return self._machine.list_states()

    def evaluate_srm_and_enforce(
        self,
        layer_id: str,
        observed_counts: dict[str, int],
        srm_policy: SrmThresholdPolicy | None = None,
        breaker_policy: CircuitBreakerPolicy | None = None,
        evaluated_ts: int = 0,
    ) -> tuple[SrmEvaluationReport, CircuitTripOutcome]:
        """Run SRM test using active layer expected ratios and automatically trip on anomaly."""
        active_layer = self._registry.require_active_layer(layer_id)
        expected_ratios = active_layer.expected_ratios()
        report = self._srm_monitor.evaluate_counts(
            layer_id=layer_id,
            expected_ratios=expected_ratios,
            observed_counts=observed_counts,
            policy=srm_policy,
            evaluated_ts=evaluated_ts,
        )
        outcome = self.process_srm_report(report, breaker_policy=breaker_policy)
        return report, outcome

    def process_srm_report(
        self,
        report: SrmEvaluationReport,
        breaker_policy: CircuitBreakerPolicy | None = None,
    ) -> CircuitTripOutcome:
        """Process an SrmEvaluationReport and trip the layer fallback if thresholds are breached."""
        policy = breaker_policy or self._policy
        policy.validate()
        ts = report.evaluated_ts if report.evaluated_ts > 0 else int(time.time())

        if not report.srm_detected:
            snapshot = self._machine.record_healthy_observation(
                layer_id=report.layer_id,
                chi2_stat=report.chi2_stat,
                p_value=report.p_value,
                now_ts=ts,
            )
            return CircuitTripOutcome(
                layer_id=report.layer_id,
                tripped_now=False,
                already_tripped=(snapshot.state == STATE_TRIPPED_FALLBACK),
                state_snapshot=snapshot,
                previous_version=None,
                new_version=None,
                new_config_hash=None,
                trip_id=None,
                action="NOOP_HEALTHY",
            )

        should_trip, snapshot = self._machine.record_breach_and_check_trip(
            layer_id=report.layer_id,
            chi2_stat=report.chi2_stat,
            p_value=report.p_value,
            report_status=report.status,
            reason=report.summary_reason,
            policy=policy,
            now_ts=ts,
        )
        if snapshot.state == STATE_TRIPPED_FALLBACK:
            return CircuitTripOutcome(
                layer_id=report.layer_id,
                tripped_now=False,
                already_tripped=True,
                state_snapshot=snapshot,
                previous_version=None,
                new_version=None,
                new_config_hash=None,
                trip_id=None,
                action="ALREADY_TRIPPED",
            )

        if not should_trip:
            return CircuitTripOutcome(
                layer_id=report.layer_id,
                tripped_now=False,
                already_tripped=False,
                state_snapshot=snapshot,
                previous_version=None,
                new_version=None,
                new_config_hash=None,
                trip_id=None,
                action="BREACH_RECORDED_PENDING_TRIP",
            )

        prev_cfg, new_cfg = self._registry.apply_circuit_fallback(
            RollbackLayerCommand(
                layer_id=report.layer_id,
                reason=report.summary_reason,
                tripped_ts=ts,
            )
        )
        tripped_snapshot = self._machine.mark_tripped(
            layer_id=report.layer_id,
            fallback_arm_id=new_cfg.fallback_arm_id,
            reason=report.summary_reason,
            chi2_stat=report.chi2_stat,
            p_value=report.p_value,
            cooldown_seconds=policy.cooldown_seconds,
            now_ts=ts,
        )
        trip_id = f"trip:{report.layer_id}:v{prev_cfg.version}->v{new_cfg.version}:{ts}"
        self._ledger.record_circuit_transition(
            trip_id=trip_id,
            layer_id=report.layer_id,
            action="TRIP_FALLBACK",
            prev_version=prev_cfg.version,
            new_version=new_cfg.version,
            fallback_arm_id=new_cfg.fallback_arm_id,
            chi2_stat=report.chi2_stat,
            p_value=report.p_value,
            trigger_reason=f"{report.status}: {report.summary_reason}",
            created_ts=ts,
        )
        return CircuitTripOutcome(
            layer_id=report.layer_id,
            tripped_now=True,
            already_tripped=False,
            state_snapshot=tripped_snapshot,
            previous_version=prev_cfg.version,
            new_version=new_cfg.version,
            new_config_hash=new_cfg.config_hash,
            trip_id=trip_id,
            action="TRIPPED_TO_FALLBACK",
        )

    def reset_circuit(self, cmd: CircuitResetCommand) -> CircuitTripOutcome:
        """Recover a tripped layer back to a verified historical version after cooldown."""
        ts = cmd.now_ts if cmd.now_ts > 0 else int(time.time())
        recovered_state = self._machine.mark_recovered(
            layer_id=cmd.layer_id,
            now_ts=ts,
            force=cmd.force,
            target_state=STATE_CLOSED,
        )
        restored = self._registry.restore_version(
            layer_id=cmd.layer_id,
            target_version=cmd.restore_version,
            restore_ts=ts,
        )
        trip_id = f"reset:{cmd.layer_id}:v{restored.previous_version}->v{restored.published.version}:{ts}"
        self._ledger.record_circuit_transition(
            trip_id=trip_id,
            layer_id=cmd.layer_id,
            action="RESET_RECOVERED",
            prev_version=restored.previous_version,
            new_version=restored.published.version,
            fallback_arm_id=restored.published.fallback_arm_id,
            chi2_stat=0.0,
            p_value=1.0,
            trigger_reason=cmd.reason,
            created_ts=ts,
        )
        return CircuitTripOutcome(
            layer_id=cmd.layer_id,
            tripped_now=False,
            already_tripped=False,
            state_snapshot=recovered_state,
            previous_version=restored.previous_version,
            new_version=restored.published.version,
            new_config_hash=restored.published.config_hash,
            trip_id=trip_id,
            action="RESET_TO_ACTIVE",
        )
