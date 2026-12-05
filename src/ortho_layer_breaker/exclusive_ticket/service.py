"""Service facade for mutually-exclusive multi-layer experiment decision tickets."""

from __future__ import annotations

from dataclasses import replace
import time
from typing import Any

from ortho_layer_breaker.core.exp_state_db import (
    ExpStateDatabase,
    InvalidTrafficPayloadError,
    ReplayIdentityConflictError,
    TicketNotFoundError,
)
from ortho_layer_breaker.exclusive_ticket.arbiter import (
    WithdrawalLedger,
    arbitrate_exclusive_ticket,
    compute_ticket_digest,
    compute_ticket_identity_digest,
    decide_late_observation,
)
from ortho_layer_breaker.exclusive_ticket.contracts import (
    SOURCE_BUCKET_ASSIGNED,
    SOURCE_LATE_RECORD_ACCEPTED,
    SOURCE_WITHDRAWN_TOMBSTONE,
    STATE_BACKFILLED,
    STATE_FINALIZED,
    STATUS_ACTIVE,
    STATUS_WITHDRAWN_EXCLUDED,
    ArbitrationPolicy,
    CandidateArm,
    ExclusiveDecisionTicket,
    ExclusivityRule,
    ExperimentRef,
    LateRecordCommand,
    LateRecordOutcome,
    TicketArmDecision,
    TicketBuildCommand,
    TicketOutcome,
    WithdrawalRecord,
    WithdrawExperimentCommand,
)
from ortho_layer_breaker.exclusive_ticket.ticket_store import ExclusiveTicketStore
from ortho_layer_breaker.layer_config_registry.contracts import LayerConfigVersion
from ortho_layer_breaker.layer_config_registry.service import LayerConfigRegistryService
from ortho_layer_breaker.ortho_hash_bucketer.contracts import (
    LayerAssignment,
    TrafficRoutingRequest,
)
from ortho_layer_breaker.ortho_hash_bucketer.salted_hash_allocator import (
    rank_arm_alternatives_by_fraction,
    salted_orthogonal_hash,
    select_arm_by_fraction,
)


class ExclusiveTicketService:
    """Assembles one mutually-exclusive decision ticket per request, with replay and tombstones.

    Responsibilities:
      * Evaluate each orthogonal layer independently, then arbitrate per-layer arms so
        experiments that cannot coexist never both land in one ticket.
      * Persist the ticket exactly once per ``request_id``; a retry returns the original
        ticket version and arm combination instead of a second ticket.
      * Screen late-arriving layer records against immutable withdrawal tombstones.
      * Provide a backfill entry point that can never restore a withdrawn experiment.
    """

    def __init__(
        self,
        db: ExpStateDatabase,
        registry: LayerConfigRegistryService,
        policy: ArbitrationPolicy | None = None,
    ) -> None:
        self._store = ExclusiveTicketStore(db)
        self._registry = registry
        self._policy = policy or ArbitrationPolicy()
        self._rules: tuple[ExclusivityRule, ...] = ()

    # ------------------------------------------------------------------ configuration
    def configure_exclusivity(
        self,
        rules: tuple[ExclusivityRule, ...] | list[ExclusivityRule],
    ) -> None:
        """Install the exclusivity rules that govern ticket arbitration.

        An experiment may belong to at most one rule. Disjoint membership keeps the
        per-rule capacity invariant decidable without cross-rule re-arbitration: a kept
        member of rule A can never silently consume or violate rule B's capacity.
        """
        validated = tuple(rules)
        seen_members: dict[tuple[str, str], str] = {}
        for rule in validated:
            rule.validate()
            for ref in rule.members:
                prior = seen_members.get(ref.key())
                if prior is not None and prior != rule.rule_id:
                    raise InvalidTrafficPayloadError(
                        f"experiment {ref.layer_id}:{ref.arm_id} belongs to both rule "
                        f"'{prior}' and '{rule.rule_id}'; memberships must be disjoint",
                        {"layer_id": ref.layer_id, "arm_id": ref.arm_id},
                    )
                seen_members[ref.key()] = rule.rule_id
        self._rules = validated

    def configure_policy(self, policy: ArbitrationPolicy) -> None:
        """Replace the arbitration policy used for subsequent ticket builds."""
        policy.validate()
        self._policy = policy

    def rules(self) -> tuple[ExclusivityRule, ...]:
        return self._rules

    # ------------------------------------------------------------------ withdrawals
    def withdraw_experiment(self, command: WithdrawExperimentCommand) -> WithdrawalRecord:
        """Tombstone an experiment permanently; later tickets can never select it."""
        return self._store.append_withdrawal(
            layer_id=command.layer_id,
            arm_id=command.arm_id,
            withdrawn_ts=command.withdrawn_ts,
            reason=command.reason,
            experiment_id=command.experiment_id,
        )

    def withdrawals(self, layer_id: str | None = None) -> list[WithdrawalRecord]:
        """List persisted experiment tombstones."""
        return self._store.list_withdrawals(layer_id=layer_id)

    def _withdrawal_ledger(self) -> WithdrawalLedger:
        return self._store.load_withdrawal_ledger()

    # ------------------------------------------------------------------ ticket assembly
    def build_ticket(
        self,
        request: TrafficRoutingRequest,
        exposed_refs: tuple[ExperimentRef, ...] = (),
        now_ts: int = 0,
    ) -> TicketOutcome:
        """Return the request's decision ticket, creating it exactly once."""
        command = TicketBuildCommand.from_routing_request(
            request, exposed_refs=exposed_refs, created_ts=now_ts
        )
        return self.build_ticket_from_command(command)

    def build_ticket_from_command(
        self,
        command: TicketBuildCommand,
    ) -> TicketOutcome:
        """Assemble and persist a decision ticket from a parsed build command."""
        if not command.request_id:
            raise ReplayIdentityConflictError("request_id must be non-empty")
        identity_digest = compute_ticket_identity_digest(command.identity_payload())

        existing = self._store.fetch_ticket_by_request(command.request_id)
        if existing is not None:
            if existing.identity_digest != identity_digest:
                raise ReplayIdentityConflictError(
                    f"request '{command.request_id}' replayed with a different traffic identity",
                    {
                        "request_id": command.request_id,
                        "existing_identity_digest": existing.identity_digest,
                        "incoming_identity_digest": identity_digest,
                    },
                )
            # Retry of the same request: reuse the original ticket version and combination.
            return TicketOutcome(ticket=existing, created=False, replay=True)

        now_ts = command.created_ts if command.created_ts > 0 else (
            command.request_ts if command.request_ts > 0 else int(time.time())
        )
        candidates, alternatives = self._evaluate_layers(command, now_ts)
        ledger = self._withdrawal_ledger()
        decisions, rule_ids, withdrawn_refs, coverage = arbitrate_exclusive_ticket(
            candidates=candidates,
            alternatives=alternatives,
            rules=self._rules,
            exposed_refs=command.exposed_refs,
            withdrawals=ledger,
            policy=self._policy,
        )

        ticket = self._compose_ticket(
            command=command,
            identity_digest=identity_digest,
            decisions=decisions,
            rule_ids=rule_ids,
            withdrawn_refs=withdrawn_refs,
            coverage_score=coverage,
            created_ts=now_ts,
            ticket_version=1,
            ticket_state=STATE_FINALIZED,
        )
        persisted, created = self._store.insert_ticket(ticket)
        return TicketOutcome(ticket=persisted, created=created, replay=not created)

    def _passthrough(
        self,
        candidate: CandidateArm,
        ledger: WithdrawalLedger,
    ) -> TicketArmDecision:
        base = TicketArmDecision(
            layer_id=candidate.layer_id,
            arm_id=candidate.arm_id,
            status=STATUS_ACTIVE,
            decision_source=SOURCE_BUCKET_ASSIGNED,
            coverage_value=1.0,
            rule_ids=(),
            config_version=candidate.config_version,
            config_hash=candidate.config_hash,
            bucket_slot=candidate.bucket_slot,
            hash_fraction=candidate.hash_fraction,
            arm_role=candidate.arm_role,
            eligible=candidate.eligible,
            circuit_state=candidate.circuit_state,
            reason_code=candidate.reason_code,
            params=dict(candidate.params),
        )
        if ledger.is_withdrawn(candidate.ref):
            record = ledger.withdrawal(candidate.ref)
            reason = (
                f"EXPERIMENT_WITHDRAWN@t{record.withdrawn_ts}" if record else "EXPERIMENT_WITHDRAWN"
            )
            return replace(
                base,
                status=STATUS_WITHDRAWN_EXCLUDED,
                decision_source=SOURCE_WITHDRAWN_TOMBSTONE,
                reason_code=reason,
                eligible=False,
                original_arm_id=candidate.arm_id,
            )
        return base

    def _compose_ticket(
        self,
        command: TicketBuildCommand,
        identity_digest: str,
        decisions: tuple[TicketArmDecision, ...],
        rule_ids: tuple[str, ...],
        withdrawn_refs: tuple[ExperimentRef, ...],
        coverage_score: float,
        created_ts: int,
        ticket_version: int,
        ticket_state: str,
        late_rejections: tuple[tuple[ExperimentRef, str], ...] = (),
        late_accepted: tuple[tuple[ExperimentRef, str], ...] = (),
    ) -> ExclusiveDecisionTicket:
        ticket_id = f"ticket:{command.request_id}"
        draft = ExclusiveDecisionTicket(
            ticket_id=ticket_id,
            request_id=command.request_id,
            unit_id=command.unit_id,
            request_ts=command.request_ts,
            ticket_version=ticket_version,
            ticket_state=ticket_state,
            assignments=decisions,
            conflict_rules=rule_ids,
            withdrawn_excluded=withdrawn_refs,
            coverage_score=coverage_score,
            created_ts=created_ts,
            updated_ts=created_ts,
            identity_digest=identity_digest,
            ticket_digest="",
            late_rejections=late_rejections,
            late_accepted=late_accepted,
        )
        digest = compute_ticket_digest(draft.persistable_payload())
        return ExclusiveDecisionTicket(
            ticket_id=ticket_id,
            request_id=command.request_id,
            unit_id=command.unit_id,
            request_ts=command.request_ts,
            ticket_version=ticket_version,
            ticket_state=ticket_state,
            assignments=decisions,
            conflict_rules=rule_ids,
            withdrawn_excluded=withdrawn_refs,
            coverage_score=coverage_score,
            created_ts=created_ts,
            updated_ts=created_ts,
            identity_digest=identity_digest,
            ticket_digest=digest,
            late_rejections=late_rejections,
            late_accepted=late_accepted,
        )

    def _evaluate_layers(
        self,
        command: TicketBuildCommand,
        now_ts: int,
    ) -> tuple[tuple[CandidateArm, ...], dict[str, tuple[CandidateArm, ...]]]:
        """Bucket each active layer independently, collecting candidates and same-layer alternatives."""
        active_layers = self._registry.list_active_layers(now_ts=now_ts if command.request_ts > 0 else None)
        if command.layer_ids:
            requested = set(command.layer_ids)
            active_layers = [layer for layer in active_layers if layer.layer_id in requested]

        ledger = self._withdrawal_ledger()
        candidates: list[CandidateArm] = []
        alternatives: dict[str, tuple[CandidateArm, ...]] = {}
        for layer in active_layers:
            slot, fraction = salted_orthogonal_hash(layer.layer_id, layer.layer_salt, command.unit_id)
            if layer.circuit_tripped:
                fallback = next(
                    (arm for arm in layer.arms if arm.arm_id == layer.fallback_arm_id),
                    layer.arms[0],
                )
                assignment = self._layer_assignment(
                    layer, fallback.arm_id, fallback.arm_role, fallback.params,
                    slot, fraction, eligible=True,
                    circuit_state="TRIPPED_FALLBACK",
                    reason_code="CIRCUIT_BREAKER_FALLBACK",
                )
                candidates.append(CandidateArm.from_layer_assignment(assignment))
                alternatives[layer.layer_id] = (CandidateArm.from_layer_assignment(assignment),)
                continue

            eligible, reason_code = self._evaluate_targeting(layer, command)
            if not eligible:
                fallback = next(
                    (arm for arm in layer.arms if arm.arm_id == layer.fallback_arm_id),
                    layer.arms[0],
                )
                assignment = self._layer_assignment(
                    layer, fallback.arm_id, "control", fallback.params,
                    slot, fraction, eligible=False,
                    circuit_state="CLOSED",
                    reason_code=reason_code,
                )
                candidates.append(CandidateArm.from_layer_assignment(assignment))
                alternatives[layer.layer_id] = tuple(
                    self._alternative_candidates(layer, slot, fraction, ledger)
                )
                continue

            ranked = rank_arm_alternatives_by_fraction(layer.arms, fraction)
            alternatives[layer.layer_id] = tuple(
                self._candidate_for_arm(layer, arm.arm_id, slot, fraction)
                for arm in ranked
            )
            chosen, _ = select_arm_by_fraction(layer.arms, fraction)
            assignment = self._layer_assignment(
                layer, chosen.arm_id, chosen.arm_role, chosen.params,
                slot, fraction, eligible=True,
                circuit_state="CLOSED",
                reason_code="HASH_BUCKET_ASSIGNED",
            )
            candidates.append(CandidateArm.from_layer_assignment(assignment))
        return tuple(candidates), alternatives

    def _alternative_candidates(
        self,
        layer: LayerConfigVersion,
        slot: int,
        fraction: float,
        ledger: WithdrawalLedger,
    ) -> list[CandidateArm]:
        return [
            self._candidate_for_arm(layer, arm.arm_id, slot, fraction, eligible=False)
            for arm in layer.arms
            if not ledger.is_withdrawn(ExperimentRef(layer.layer_id, arm.arm_id))
        ]

    def _candidate_for_arm(
        self,
        layer: LayerConfigVersion,
        arm_id: str,
        slot: int,
        fraction: float,
        eligible: bool = True,
    ) -> CandidateArm:
        arm = next((item for item in layer.arms if item.arm_id == arm_id), layer.arms[0])
        assignment = self._layer_assignment(
            layer, arm.arm_id, arm.arm_role, arm.params,
            slot, fraction, eligible=eligible,
            circuit_state="CLOSED",
            reason_code=(
                "HASH_BUCKET_ASSIGNED" if eligible else "ALTERNATIVE_COMPATIBLE_ARM"
            ),
        )
        return CandidateArm.from_layer_assignment(assignment)

    def _layer_assignment(
        self,
        layer: LayerConfigVersion,
        arm_id: str,
        arm_role: str,
        params: dict[str, Any],
        slot: int,
        fraction: float,
        eligible: bool,
        circuit_state: str,
        reason_code: str,
    ) -> LayerAssignment:
        return LayerAssignment(
            layer_id=layer.layer_id,
            config_version=layer.version,
            config_hash=layer.config_hash,
            assigned_arm=arm_id,
            arm_role=arm_role,
            bucket_slot=slot,
            hash_fraction=fraction,
            eligible=eligible,
            circuit_state=circuit_state,
            reason_code=reason_code,
            cache_hit=False,
            params=dict(params),
        )

    def _evaluate_targeting(
        self,
        layer: LayerConfigVersion,
        command: TicketBuildCommand,
    ) -> tuple[bool, str]:
        from ortho_layer_breaker.audience_targeting.contracts import TrafficContext

        if not layer.targeting:
            return True, "ELIGIBLE_OPEN"
        context = TrafficContext(
            unit_id=command.unit_id,
            platform=str(command.identity_attributes.get("platform", "")),
            region=str(command.identity_attributes.get("region", "")),
            scene=str(command.identity_attributes.get("scene", "")),
            app_version=str(command.identity_attributes.get("app_version", "")),
            user_segment=str(command.identity_attributes.get("user_segment", "")),
        )
        from ortho_layer_breaker.audience_targeting.predicate_evaluator import (
            evaluate_targeting_policy,
        )
        from ortho_layer_breaker.audience_targeting.contracts import TargetingPolicy

        verdict = evaluate_targeting_policy(TargetingPolicy.from_dict(layer.targeting), context)
        return verdict.eligible, verdict.reason_code

    # ------------------------------------------------------------------ late records
    def record_late_arrivals(self, command: LateRecordCommand) -> LateRecordOutcome:
        """Screen late-arriving layer records against immutable withdrawal tombstones.

        A late record never changes the ticket's arm combination: records are screened against
        tombstones and persisted for audit only. A record naming a withdrawn experiment -- even
        one logged before the withdrawal -- is rejected and can never enter the decision ticket.
        """
        ticket = self._store.fetch_ticket_by_request(command.request_id)
        if ticket is None:
            raise TicketNotFoundError(
                f"decision ticket for request '{command.request_id}' not found",
                {"request_id": command.request_id},
            )
        ledger = self._withdrawal_ledger()
        recorded_ts = command.recorded_ts if command.recorded_ts > 0 else int(time.time())
        accepted: list[TicketArmDecision] = []
        rejected_meta: list[tuple[ExperimentRef, str]] = []
        rows: list[tuple[str, str, int, bool, str]] = []
        for observation in command.observations:
            ok, reason = decide_late_observation(
                observation.ref, observation.observed_ts, ledger
            )
            rows.append(
                (observation.layer_id, observation.arm_id, observation.observed_ts, ok, reason)
            )
            if ok:
                accepted.append(
                    TicketArmDecision(
                        layer_id=observation.layer_id,
                        arm_id=observation.arm_id,
                        status=STATUS_ACTIVE,
                        decision_source=SOURCE_LATE_RECORD_ACCEPTED,
                        coverage_value=0.0,
                        rule_ids=(),
                        config_version=0,
                        config_hash="",
                        bucket_slot=0,
                        hash_fraction=0.0,
                        arm_role="",
                        eligible=False,
                        circuit_state="CLOSED",
                        reason_code=reason,
                        observed_ts=observation.observed_ts,
                    )
                )
            else:
                rejected_meta.append((observation.ref, reason))

        self._store.append_late_records(command.request_id, tuple(rows), recorded_ts)
        return LateRecordOutcome(
            ticket=ticket,
            accepted=tuple(accepted),
            rejected=tuple(rejected_meta),
            ticket_version_changed=False,
        )

    # ------------------------------------------------------------------ backfill
    def backfill_ticket(
        self,
        request: TrafficRoutingRequest,
        exposed_refs: tuple[ExperimentRef, ...] = (),
        now_ts: int = 0,
    ) -> TicketOutcome:
        """Recompute a ticket for a request; a withdrawn experiment is never restored."""
        command = TicketBuildCommand.from_routing_request(
            request, exposed_refs=exposed_refs, created_ts=now_ts
        )
        return self.backfill_from_command(command)

    def backfill_from_command(self, command: TicketBuildCommand) -> TicketOutcome:
        """Recompute a tombstone-safe ticket for a request that has none, without overwriting.

        Backfill never rewrites an already-persisted ticket: a request that already has one
        simply replays it. For a request with no ticket, backfill bucket-evaluates each layer
        *without* applying coexistence rules and with withdrawals still excluded, so it can explain
        the original split but can never revive a withdrawn experiment.
        """
        if not command.request_id:
            raise ReplayIdentityConflictError("request_id must be non-empty")
        identity_digest = compute_ticket_identity_digest(command.identity_payload())
        existing = self._store.fetch_ticket_by_request(command.request_id)
        if existing is not None:
            if existing.identity_digest != identity_digest:
                raise ReplayIdentityConflictError(
                    f"request '{command.request_id}' replayed with a different traffic identity",
                    {
                        "request_id": command.request_id,
                        "existing_identity_digest": existing.identity_digest,
                        "incoming_identity_digest": identity_digest,
                    },
                )
            return TicketOutcome(ticket=existing, created=False, replay=True)

        now_ts = command.created_ts if command.created_ts > 0 else (
            command.request_ts if command.request_ts > 0 else int(time.time())
        )
        candidates, _ = self._evaluate_layers(command, now_ts)
        ledger = self._withdrawal_ledger()
        decisions = tuple(self._passthrough(candidate, ledger) for candidate in candidates)
        withdrawn_refs = tuple(
            decision.ref
            for decision in decisions
            if decision.status == STATUS_WITHDRAWN_EXCLUDED
        )
        coverage = sum(
            decision.coverage_value
            for decision in decisions
            if decision.status == STATUS_ACTIVE
        )
        ticket = self._compose_ticket(
            command=command,
            identity_digest=identity_digest,
            decisions=decisions,
            rule_ids=tuple(rule.rule_id for rule in self._rules),
            withdrawn_refs=withdrawn_refs,
            coverage_score=coverage,
            created_ts=now_ts,
            ticket_version=1,
            ticket_state=STATE_BACKFILLED,
        )
        persisted, created = self._store.insert_ticket(ticket)
        return TicketOutcome(ticket=persisted, created=created, replay=not created)

    # ------------------------------------------------------------------ queries
    def get_ticket(self, request_id: str) -> ExclusiveDecisionTicket:
        ticket = self._store.fetch_ticket_by_request(request_id)
        if ticket is None:
            raise TicketNotFoundError(
                f"decision ticket for request '{request_id}' not found",
                {"request_id": request_id},
            )
        return ticket

    def list_tickets(self, request_id: str | None = None, limit: int = 200) -> list[ExclusiveDecisionTicket]:
        return self._store.list_tickets(request_id=request_id, limit=limit)

    def list_late_records(self, request_id: str) -> list[dict]:
        """Return audited late-record screening results for a request."""
        return self._store.list_late_records(request_id)

    def verify_ticket_integrity(self) -> tuple[bool, int]:
        return self._store.verify_all_ticket_digests()
