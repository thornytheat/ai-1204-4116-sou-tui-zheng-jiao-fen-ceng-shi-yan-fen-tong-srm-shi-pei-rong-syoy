"""Deterministic exclusivity arbitration, withdrawal tombstones, and digest helpers."""

from __future__ import annotations

from dataclasses import replace

from ortho_layer_breaker.core.exp_state_db import canonical_json_digest
from ortho_layer_breaker.exclusive_ticket.contracts import (
    SOURCE_BUCKET_ASSIGNED,
    SOURCE_COMPATIBLE_REPLACEMENT,
    SOURCE_COVERAGE_ARBITRATION,
    SOURCE_EXISTING_EXPOSURE_PRESERVED,
    SOURCE_WITHDRAWN_TOMBSTONE,
    STATUS_ACTIVE,
    STATUS_REPLACED,
    STATUS_SUPPRESSED,
    STATUS_WITHDRAWN_EXCLUDED,
    ArbitrationPolicy,
    CandidateArm,
    ExperimentRef,
    ExclusivityRule,
    TicketArmDecision,
    WithdrawalRecord,
)


class WithdrawalLedger:
    """In-memory view over persisted experiment tombstones keyed by (layer, arm).

    A withdrawn experiment can never be resurrected by a retry, a late record, or a
    backfill recomputation because every entry is an immutable timestamped tombstone.
    """

    def __init__(self, records: tuple[WithdrawalRecord, ...] = ()) -> None:
        self._records: dict[tuple[str, str], WithdrawalRecord] = {}
        for record in records:
            self._records[record.ref.key()] = record

    def __bool__(self) -> bool:
        return bool(self._records)

    def __len__(self) -> int:
        return len(self._records)

    def is_withdrawn(self, ref: ExperimentRef) -> bool:
        return ref.key() in self._records

    def withdrawal(self, ref: ExperimentRef) -> WithdrawalRecord | None:
        return self._records.get(ref.key())

    def withdrawn_refs(self) -> tuple[ExperimentRef, ...]:
        return tuple(record.ref for record in self._records.values())


def compute_ticket_identity_digest(command_payload: dict) -> str:
    """Stable digest over the traffic identity so retries can be distinguished from spoofing."""
    return canonical_json_digest(command_payload)


def compute_ticket_digest(ticket_payload: dict) -> str:
    """Digest over the persisted decision-ticket payload for tamper detection."""
    return canonical_json_digest(ticket_payload)


def _base_decision(
    candidate: CandidateArm,
    status: str = STATUS_ACTIVE,
    source: str = SOURCE_BUCKET_ASSIGNED,
) -> TicketArmDecision:
    return TicketArmDecision(
        layer_id=candidate.layer_id,
        arm_id=candidate.arm_id,
        status=status,
        decision_source=source,
        coverage_value=0.0,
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


def _active(
    candidate: CandidateArm,
    rule: ExclusivityRule,
    source: str,
    original_arm_id: str | None = None,
) -> TicketArmDecision:
    return replace(
        _base_decision(candidate),
        status=STATUS_ACTIVE,
        decision_source=source,
        coverage_value=rule.coverage_of(candidate.ref),
        rule_ids=(rule.rule_id,),
        original_arm_id=original_arm_id,
    )


def _inactive(
    candidate: CandidateArm,
    rule: ExclusivityRule,
    status: str,
    reason_code: str,
) -> TicketArmDecision:
    return replace(
        _base_decision(candidate),
        status=status,
        decision_source=reason_code,
        reason_code=reason_code,
        rule_ids=(rule.rule_id,),
        eligible=False,
        original_arm_id=candidate.arm_id,
    )


def _tombstone(candidate: CandidateArm, record: WithdrawalRecord | None) -> TicketArmDecision:
    reason = (
        f"EXPERIMENT_WITHDRAWN@t{record.withdrawn_ts}"
        if record is not None
        else "EXPERIMENT_WITHDRAWN"
    )
    return replace(
        _base_decision(candidate),
        status=STATUS_WITHDRAWN_EXCLUDED,
        decision_source=SOURCE_WITHDRAWN_TOMBSTONE,
        reason_code=reason,
        eligible=False,
        original_arm_id=candidate.arm_id,
    )


def _replacement_for(
    member: CandidateArm,
    rule: ExclusivityRule,
    alternatives: dict[str, tuple[CandidateArm, ...]],
    exposed_keys: frozenset[tuple[str, str]],
    withdrawals: WithdrawalLedger,
    policy: ArbitrationPolicy,
    governed_keys: frozenset[tuple[str, str]],
) -> CandidateArm | None:
    """Pick a same-layer, unexposed, non-withdrawn compatible arm for a suppressed member.

    A replacement keeps a layer's experiment alive without joining the exclusivity rule, so
    more experiments survive than a plain suppression -- but it rewrites that layer's original
    split. When ``stick_to_existing_exposure`` is set (the default), an existing exposure is
    never rewritten, so a member that is already exposed can only be preserved. Only the
    explicit policy ``stick_to_existing_exposure=False`` permits displacing an exposure.

    A replacement that is itself governed by another exclusivity rule is never chosen, so
    activating it can neither violate a second rule's capacity nor resurrect a withdrawn arm.
    """
    if not policy.allow_replacement_switch:
        return None
    if member.ref.key() in exposed_keys and not policy.may_rewrite_exposure():
        return None
    allowed = {
        ref.key()
        for ref in rule.compatible_replacements
        if ref.layer_id == member.layer_id
    }
    pool: list[CandidateArm] = []
    for candidate in alternatives.get(member.layer_id, ()):
        if candidate.ref.key() not in allowed:
            continue
        if withdrawals.is_withdrawn(candidate.ref):
            continue
        if candidate.ref.key() in exposed_keys:
            continue
        if candidate.ref.key() in governed_keys:
            continue
        if not candidate.eligible or candidate.circuit_state == "TRIPPED_FALLBACK":
            continue
        if rule.coverage_of(candidate.ref) < policy.min_replacement_coverage:
            continue
        pool.append(candidate)
    if not pool:
        return None
    return min(pool, key=lambda item: (-rule.coverage_of(item.ref), item.arm_id))


def arbitrate_exclusive_ticket(
    candidates: tuple[CandidateArm, ...],
    alternatives: dict[str, tuple[CandidateArm, ...]],
    rules: tuple[ExclusivityRule, ...],
    exposed_refs: tuple[ExperimentRef, ...],
    withdrawals: WithdrawalLedger,
    policy: ArbitrationPolicy | None = None,
) -> tuple[tuple[TicketArmDecision, ...], tuple[str, ...], tuple[ExperimentRef, ...], float]:
    """Resolve per-layer arm candidates so exclusive experiments never co-exist in one ticket.

    Arbitration priority per exclusivity rule, applied in a deterministic order:
      1. Withdrawn experiment -> permanent tombstone, excluded before any arbitration. A
         retry, a late record, or a backfill can never resurrect it.
      2. Existing exposure -> preserve the already-exposed arm so exposure and result scopes
         stay consistent; an exposed unit is never re-bucketed to satisfy a rule.
      3. Unexposed conflict -> switch the losing member to an unexposed compatible arm in
         the same layer when the policy permits and its coverage clears the floor: this
         retains more experiments at the cost of rewriting that layer's original split.
      4. Otherwise keep the highest-coverage originals up to capacity and suppress the rest.
    """
    active_policy = policy or ArbitrationPolicy()
    active_policy.validate()

    candidate_map: dict[tuple[str, str], CandidateArm] = {c.ref.key(): c for c in candidates}
    exposed_keys = frozenset(ref.key() for ref in exposed_refs)
    rule_ids = tuple(rule.rule_id for rule in rules)
    governed_keys = frozenset(
        ref.key() for rule in rules for ref in rule.members
    )

    decisions: dict[tuple[str, str], TicketArmDecision] = {}
    withdrawn_refs: list[ExperimentRef] = []

    # 1. Tombstones are absolute; they short-circuit all arbitration.
    for candidate in candidates:
        if withdrawals.is_withdrawn(candidate.ref):
            decisions[candidate.ref.key()] = _tombstone(
                candidate, withdrawals.withdrawal(candidate.ref)
            )
            withdrawn_refs.append(candidate.ref)

    def keep(candidate: CandidateArm, rule: ExclusivityRule, source: str) -> None:
        decisions[candidate.ref.key()] = _active(candidate, rule, source)

    def suppress(
        member: CandidateArm,
        rule: ExclusivityRule,
        exposed: bool,
    ) -> None:
        replacement = None
        if not exposed:
            replacement = _replacement_for(
                member, rule, alternatives, exposed_keys, withdrawals, active_policy, governed_keys
            )
        if replacement is not None and replacement.ref.key() in decisions:
            # The replacement is already decided by another rule; never double-activate.
            replacement = None
        if replacement is not None:
            keep(replacement, rule, SOURCE_COMPATIBLE_REPLACEMENT)
            decisions[replacement.ref.key()] = replace(
                decisions[replacement.ref.key()],
                original_arm_id=member.arm_id,
            )
            decisions[member.ref.key()] = _inactive(
                member, rule, STATUS_REPLACED, "REPLACED_BY_COMPATIBLE_ARM"
            )
            return
        decisions[member.ref.key()] = _inactive(
            member,
            rule,
            STATUS_SUPPRESSED,
            "SUPPRESSED_EXPOSURE_EXCESS" if exposed else "SUPPRESSED_EXCLUSIVE_CAPACITY",
        )

    for rule in rules:
        member_keys = rule.member_keys()
        members = [
            key for key in member_keys if key in candidate_map and key not in decisions
        ]
        if len(members) <= rule.max_coexisting:
            for key in members:
                keep(candidate_map[key], rule, SOURCE_BUCKET_ASSIGNED)
            continue

        # Rank members: existing exposures first (highest coverage), then unexposed by coverage.
        ranked = sorted(
            members,
            key=lambda key: (
                0 if key in exposed_keys else 1,
                -rule.coverage_of(candidate_map[key].ref),
                key[0],
                key[1],
            ),
        )
        survivors: list[tuple[str, str]] = []
        slots = rule.max_coexisting
        for key in ranked:
            candidate = candidate_map[key]
            exposed = key in exposed_keys
            if exposed:
                if slots > 0:
                    keep(candidate, rule, SOURCE_EXISTING_EXPOSURE_PRESERVED)
                    survivors.append(key)
                    slots -= 1
                else:
                    suppress(candidate, rule, exposed=True)
                continue
            if slots > 0:
                # Unexposed member may fill a free slot; peers beyond capacity are suppressed.
                keep(candidate, rule, SOURCE_COVERAGE_ARBITRATION)
                survivors.append(key)
                slots -= 1
                continue
            suppress(candidate, rule, exposed=False)

        if not survivors:  # pragma: no cover - defensive invariant guard
            raise AssertionError(f"rule {rule.rule_id} produced no survivor")

    # Candidates not governed by any rule keep their original bucket assignment.
    for key, candidate in candidate_map.items():
        if key in decisions:
            continue
        decisions[key] = _base_decision(candidate)

    ordered = tuple(decisions[key] for key in sorted(decisions))
    active = [item for item in ordered if item.status == STATUS_ACTIVE]
    coverage_score = sum(item.coverage_value for item in active)
    return ordered, rule_ids, tuple(withdrawn_refs), coverage_score


def decide_late_observation(
    observation_ref: ExperimentRef,
    observations_ts: int,
    withdrawals: WithdrawalLedger,
) -> tuple[bool, str]:
    """Screen a late record against permanent withdrawal tombstones.

    Once a layer/experiment is withdrawn -- including withdrawal that happens after the
    request already read its config -- no late-arriving record may enter the decision ticket,
    regardless of the record's own timestamp. A backfill cannot restore it either. The
    observation timestamp is carried only for the audit reason string.
    """
    record = withdrawals.withdrawal(observation_ref)
    if record is None:
        return True, "LATE_RECORD_ACCEPTED"
    return False, f"LATE_RECORD_WITHDRAWN@t{record.withdrawn_ts}(observed@{observations_ts})"
