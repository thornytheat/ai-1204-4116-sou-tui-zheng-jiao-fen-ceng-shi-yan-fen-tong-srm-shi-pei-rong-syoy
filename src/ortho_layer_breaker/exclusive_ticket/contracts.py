"""Contracts for mutually-exclusive multi-layer experiment decision tickets."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ortho_layer_breaker.core.exp_state_db import InvalidTrafficPayloadError
from ortho_layer_breaker.ortho_hash_bucketer.contracts import LayerAssignment

STATUS_ACTIVE = "ACTIVE"
STATUS_REPLACED = "REPLACED"
STATUS_SUPPRESSED = "SUPPRESSED"
STATUS_WITHDRAWN_EXCLUDED = "WITHDRAWN_EXCLUDED"

SOURCE_BUCKET_ASSIGNED = "BUCKET_ASSIGNED"
SOURCE_EXISTING_EXPOSURE_PRESERVED = "EXISTING_EXPOSURE_PRESERVED"
SOURCE_COMPATIBLE_REPLACEMENT = "COMPATIBLE_REPLACEMENT"
SOURCE_COVERAGE_ARBITRATION = "COVERAGE_ARBITRATION"
SOURCE_WITHDRAWN_TOMBSTONE = "WITHDRAWN_TOMBSTONE"
SOURCE_LATE_RECORD_ACCEPTED = "LATE_RECORD_ACCEPTED"

STATE_FINALIZED = "FINALIZED"
STATE_BACKFILLED = "BACKFILLED"


@dataclass(frozen=True, order=True)
class ExperimentRef:
    """Addressable (layer, arm) experiment identity shared across modules."""

    layer_id: str
    arm_id: str

    def key(self) -> tuple[str, str]:
        return (self.layer_id, self.arm_id)

    def to_dict(self) -> dict[str, str]:
        return {"layer_id": self.layer_id, "arm_id": self.arm_id}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ExperimentRef":
        layer_id = str(raw.get("layer_id", "")).strip()
        arm_id = str(raw.get("arm_id", "")).strip()
        if not layer_id or not arm_id:
            raise InvalidTrafficPayloadError(
                "experiment reference requires non-empty layer_id and arm_id",
                {"raw": raw},
            )
        return cls(layer_id=layer_id, arm_id=arm_id)


@dataclass(frozen=True)
class ExclusivityRule:
    """A set of experiments that cannot coexist beyond a configured capacity."""

    rule_id: str
    members: tuple[ExperimentRef, ...]
    max_coexisting: int = 1
    compatible_replacements: tuple[ExperimentRef, ...] = field(default_factory=tuple)
    coverage_values: tuple[tuple[ExperimentRef, float], ...] = field(default_factory=tuple)

    def validate(self) -> None:
        if not self.rule_id or not self.rule_id.strip():
            raise InvalidTrafficPayloadError("exclusivity rule_id must be non-empty")
        if not self.members:
            raise InvalidTrafficPayloadError(
                f"exclusivity rule '{self.rule_id}' requires at least one member"
            )
        if self.max_coexisting < 1:
            raise InvalidTrafficPayloadError(
                f"exclusivity rule '{self.rule_id}' max_coexisting must be >= 1"
            )
        seen: set[tuple[str, str]] = set()
        for ref in self.members:
            if ref.key() in seen:
                raise InvalidTrafficPayloadError(
                    f"duplicate member {ref.layer_id}:{ref.arm_id} in rule '{self.rule_id}'"
                )
            seen.add(ref.key())
        for ref in self.compatible_replacements:
            if ref.key() in seen:
                raise InvalidTrafficPayloadError(
                    f"replacement {ref.layer_id}:{ref.arm_id} cannot also be a member "
                    f"of rule '{self.rule_id}'"
                )
        for ref, value in self.coverage_values:
            if not isinstance(value, (int, float)) or value < 0:
                raise InvalidTrafficPayloadError(
                    f"coverage value for {ref.layer_id}:{ref.arm_id} must be >= 0"
                )

    def coverage_of(self, ref: ExperimentRef) -> float:
        for item, value in self.coverage_values:
            if item.key() == ref.key():
                return float(value)
        return 1.0

    def member_keys(self) -> frozenset[tuple[str, str]]:
        return frozenset(ref.key() for ref in self.members)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "members": [ref.to_dict() for ref in self.members],
            "max_coexisting": self.max_coexisting,
            "compatible_replacements": [ref.to_dict() for ref in self.compatible_replacements],
            "coverage_values": [
                {**ref.to_dict(), "value": float(value)}
                for ref, value in self.coverage_values
            ],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ExclusivityRule":
        coverage_raw = raw.get("coverage") or raw.get("coverage_values") or []
        coverage: list[tuple[ExperimentRef, float]] = []
        for item in coverage_raw:
            ref = ExperimentRef.from_dict(item)
            coverage.append((ref, float(item.get("value", 1.0))))
        rule = cls(
            rule_id=str(raw["rule_id"]),
            members=tuple(ExperimentRef.from_dict(item) for item in raw.get("members", [])),
            max_coexisting=int(raw.get("max_coexisting", 1)),
            compatible_replacements=tuple(
                ExperimentRef.from_dict(item)
                for item in raw.get("compatible_replacements", [])
            ),
            coverage_values=tuple(coverage),
        )
        rule.validate()
        return rule


@dataclass(frozen=True)
class ArbitrationPolicy:
    """Deterministic policy governing conflict resolution trade-offs.

    ``stick_to_existing_exposure`` (default True) means an already-exposed arm is never
    rewritten just to satisfy an exclusivity rule; exposure and result scopes stay consistent.
    Setting it False allows a compatible replacement to displace an exposed arm, retaining
    more experiments at the cost of rewriting the original split. Either way, a replacement
    is only used when ``allow_replacement_switch`` is set and its coverage clears
    ``min_replacement_coverage``.
    """

    stick_to_existing_exposure: bool = True
    allow_replacement_switch: bool = True
    min_replacement_coverage: float = 0.0

    def validate(self) -> None:
        if self.min_replacement_coverage < 0:
            raise InvalidTrafficPayloadError("min_replacement_coverage must be >= 0")

    def may_rewrite_exposure(self) -> bool:
        return self.allow_replacement_switch and not self.stick_to_existing_exposure

    def to_dict(self) -> dict[str, Any]:
        return {
            "stick_to_existing_exposure": self.stick_to_existing_exposure,
            "allow_replacement_switch": self.allow_replacement_switch,
            "min_replacement_coverage": float(self.min_replacement_coverage),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "ArbitrationPolicy":
        if not raw:
            return cls()
        policy = cls(
            stick_to_existing_exposure=bool(raw.get("stick_to_existing_exposure", True)),
            allow_replacement_switch=bool(raw.get("allow_replacement_switch", True)),
            min_replacement_coverage=float(raw.get("min_replacement_coverage", 0.0)),
        )
        policy.validate()
        return policy


@dataclass(frozen=True)
class CandidateArm:
    """One per-layer bucketing candidate fed into exclusivity arbitration."""

    layer_id: str
    arm_id: str
    config_version: int
    config_hash: str
    bucket_slot: int
    hash_fraction: float
    arm_role: str = "treatment"
    eligible: bool = True
    circuit_state: str = "CLOSED"
    reason_code: str = SOURCE_BUCKET_ASSIGNED
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def ref(self) -> ExperimentRef:
        return ExperimentRef(self.layer_id, self.arm_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "arm_id": self.arm_id,
            "config_version": self.config_version,
            "config_hash": self.config_hash,
            "bucket_slot": self.bucket_slot,
            "hash_fraction": round(self.hash_fraction, 6),
            "arm_role": self.arm_role,
            "eligible": self.eligible,
            "circuit_state": self.circuit_state,
            "reason_code": self.reason_code,
            "params": dict(self.params),
        }

    @classmethod
    def from_layer_assignment(cls, assignment: LayerAssignment) -> "CandidateArm":
        return cls(
            layer_id=assignment.layer_id,
            arm_id=assignment.assigned_arm,
            config_version=assignment.config_version,
            config_hash=assignment.config_hash,
            bucket_slot=assignment.bucket_slot,
            hash_fraction=assignment.hash_fraction,
            arm_role=assignment.arm_role,
            eligible=assignment.eligible,
            circuit_state=assignment.circuit_state,
            reason_code=assignment.reason_code,
            params=dict(assignment.params),
        )


@dataclass(frozen=True)
class TicketArmDecision:
    """Final disposition of one layer/arm inside an exclusive decision ticket."""

    layer_id: str
    arm_id: str
    status: str
    decision_source: str
    coverage_value: float
    rule_ids: tuple[str, ...]
    config_version: int
    config_hash: str
    bucket_slot: int
    hash_fraction: float
    arm_role: str
    eligible: bool
    circuit_state: str
    reason_code: str
    params: dict[str, Any] = field(default_factory=dict)
    original_arm_id: str | None = None
    observed_ts: int = 0

    @property
    def ref(self) -> ExperimentRef:
        return ExperimentRef(self.layer_id, self.arm_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "arm_id": self.arm_id,
            "original_arm_id": self.original_arm_id,
            "status": self.status,
            "decision_source": self.decision_source,
            "coverage_value": round(self.coverage_value, 6),
            "rule_ids": list(self.rule_ids),
            "config_version": self.config_version,
            "config_hash": self.config_hash,
            "bucket_slot": self.bucket_slot,
            "hash_fraction": round(self.hash_fraction, 6),
            "arm_role": self.arm_role,
            "eligible": self.eligible,
            "circuit_state": self.circuit_state,
            "reason_code": self.reason_code,
            "params": dict(self.params),
            "observed_ts": self.observed_ts,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TicketArmDecision":
        return cls(
            layer_id=str(raw["layer_id"]),
            arm_id=str(raw["arm_id"]),
            status=str(raw["status"]),
            decision_source=str(raw["decision_source"]),
            coverage_value=float(raw.get("coverage_value", 0.0)),
            rule_ids=tuple(str(item) for item in raw.get("rule_ids", ())),
            config_version=int(raw.get("config_version", 0)),
            config_hash=str(raw.get("config_hash", "")),
            bucket_slot=int(raw.get("bucket_slot", 0)),
            hash_fraction=float(raw.get("hash_fraction", 0.0)),
            arm_role=str(raw.get("arm_role", "treatment")),
            eligible=bool(raw.get("eligible", False)),
            circuit_state=str(raw.get("circuit_state", "CLOSED")),
            reason_code=str(raw.get("reason_code", SOURCE_BUCKET_ASSIGNED)),
            params=dict(raw.get("params") or {}),
            original_arm_id=(
                str(raw["original_arm_id"]) if raw.get("original_arm_id") is not None else None
            ),
            observed_ts=int(raw.get("observed_ts", 0)),
        )


@dataclass(frozen=True)
class ExclusiveDecisionTicket:
    """One immutable-by-request decision ticket covering all orthogonal layers."""

    ticket_id: str
    request_id: str
    unit_id: str
    request_ts: int
    ticket_version: int
    ticket_state: str
    assignments: tuple[TicketArmDecision, ...]
    conflict_rules: tuple[str, ...]
    withdrawn_excluded: tuple[ExperimentRef, ...]
    coverage_score: float
    created_ts: int
    updated_ts: int
    identity_digest: str
    ticket_digest: str
    late_rejections: tuple[tuple[ExperimentRef, str], ...] = field(default_factory=tuple)
    late_accepted: tuple[tuple[ExperimentRef, str], ...] = field(default_factory=tuple)

    def active_decisions(self) -> tuple[TicketArmDecision, ...]:
        return tuple(item for item in self.assignments if item.status == STATUS_ACTIVE)

    def arm_for_layer(self, layer_id: str) -> str | None:
        for item in self.active_decisions():
            if item.layer_id == layer_id:
                return item.arm_id
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "request_id": self.request_id,
            "unit_id": self.unit_id,
            "request_ts": self.request_ts,
            "ticket_version": self.ticket_version,
            "ticket_state": self.ticket_state,
            "identity_digest": self.identity_digest,
            "ticket_digest": self.ticket_digest,
            "coverage_score": round(self.coverage_score, 6),
            "conflict_rules": list(self.conflict_rules),
            "withdrawn_excluded": [ref.to_dict() for ref in self.withdrawn_excluded],
            "late_rejections": [
                {"ref": ref.to_dict(), "reason": reason}
                for ref, reason in self.late_rejections
            ],
            "late_accepted": [
                {"ref": ref.to_dict(), "reason": reason}
                for ref, reason in self.late_accepted
            ],
            "assignments": [item.to_dict() for item in self.assignments],
            "active_combinations": {
                item.layer_id: item.arm_id for item in self.active_decisions()
            },
            "created_ts": self.created_ts,
            "updated_ts": self.updated_ts,
        }

    def persistable_payload(self) -> dict[str, Any]:
        """Return the canonical payload covered by ``ticket_digest`` (derived fields excluded)."""
        payload = self.to_dict()
        payload.pop("ticket_digest", None)
        payload.pop("active_combinations", None)
        return payload


@dataclass(frozen=True)
class TicketBuildCommand:
    """Input required to assemble or replay one request decision ticket."""

    request_id: str
    unit_id: str
    request_ts: int
    layer_ids: tuple[str, ...] = field(default_factory=tuple)
    identity_attributes: dict[str, Any] = field(default_factory=dict)
    exposed_refs: tuple[ExperimentRef, ...] = field(default_factory=tuple)
    created_ts: int = 0

    def identity_payload(self) -> dict[str, Any]:
        """Identity of the traffic request for replay detection.

        ``request_ts`` is deliberately excluded: a retry may arrive with a fresh wall-clock
        timestamp yet must still reuse the original ticket version and arm combination. Only
        stable traffic identity (request id, unit, layer scope, targeting attributes) is
        compared, so a genuine retry replays while a same-id different-unit spoof conflicts.
        """
        return {
            "request_id": self.request_id,
            "unit_id": self.unit_id,
            "layer_ids": sorted(self.layer_ids),
            "attributes": {k: self.identity_attributes[k] for k in sorted(self.identity_attributes)},
        }

    @classmethod
    def from_routing_request(
        cls,
        request: Any,
        exposed_refs: tuple[ExperimentRef, ...] = (),
        created_ts: int = 0,
    ) -> "TicketBuildCommand":
        attributes = {
            "platform": getattr(request, "platform", ""),
            "region": getattr(request, "region", ""),
            "scene": getattr(request, "scene", ""),
            "app_version": getattr(request, "app_version", ""),
            "user_segment": getattr(request, "user_segment", ""),
        }
        return cls(
            request_id=str(request.request_id),
            unit_id=str(request.unit_id),
            request_ts=int(getattr(request, "request_ts", 0)),
            layer_ids=tuple(str(item) for item in getattr(request, "layer_ids", ())),
            identity_attributes=attributes,
            exposed_refs=tuple(exposed_refs),
            created_ts=created_ts,
        )


@dataclass(frozen=True)
class TicketOutcome:
    """Result of assembling, replaying, or backfilling a decision ticket."""

    ticket: ExclusiveDecisionTicket
    created: bool
    replay: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "created": self.created,
            "replay": self.replay,
            "ticket": self.ticket.to_dict(),
        }


@dataclass(frozen=True)
class LateObservation:
    """A late-arriving layer record that must be screened against tombstones."""

    layer_id: str
    arm_id: str
    observed_ts: int = 0

    @property
    def ref(self) -> ExperimentRef:
        return ExperimentRef(self.layer_id, self.arm_id)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "LateObservation":
        return cls(
            layer_id=str(raw["layer_id"]),
            arm_id=str(raw["arm_id"]),
            observed_ts=int(raw.get("observed_ts", 0)),
        )


@dataclass(frozen=True)
class LateRecordCommand:
    """Command carrying late-arriving layer records for an existing ticket."""

    request_id: str
    observations: tuple[LateObservation, ...]
    recorded_ts: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "LateRecordCommand":
        observations = tuple(
            LateObservation.from_dict(item) for item in raw.get("observations", [])
        )
        if not observations:
            raise InvalidTrafficPayloadError("late record command requires observations")
        return cls(
            request_id=str(raw["request_id"]),
            observations=observations,
            recorded_ts=int(raw.get("recorded_ts", 0)),
        )


@dataclass(frozen=True)
class LateRecordOutcome:
    """Outcome of screening and optionally amending a ticket with late records."""

    ticket: ExclusiveDecisionTicket
    accepted: tuple[TicketArmDecision, ...]
    rejected: tuple[tuple[ExperimentRef, str], ...]
    ticket_version_changed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_version_changed": self.ticket_version_changed,
            "accepted": [item.to_dict() for item in self.accepted],
            "rejected": [
                {"ref": ref.to_dict(), "reason": reason} for ref, reason in self.rejected
            ],
            "ticket": self.ticket.to_dict(),
        }


@dataclass(frozen=True)
class WithdrawExperimentCommand:
    """Command that permanently tombstones an experiment identity."""

    layer_id: str
    arm_id: str
    withdrawn_ts: int = 0
    reason: str = "manual_withdrawal"
    experiment_id: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WithdrawExperimentCommand":
        return cls(
            layer_id=str(raw["layer_id"]),
            arm_id=str(raw["arm_id"]),
            withdrawn_ts=int(raw.get("withdrawn_ts", 0)),
            reason=str(raw.get("reason", "manual_withdrawal")),
            experiment_id=str(raw.get("experiment_id", "")),
        )


@dataclass(frozen=True)
class WithdrawalRecord:
    """Persisted immutable tombstone for a withdrawn experiment."""

    experiment_id: str
    layer_id: str
    arm_id: str
    withdrawn_ts: int
    reason: str
    digest: str
    created_ts: int

    @property
    def ref(self) -> ExperimentRef:
        return ExperimentRef(self.layer_id, self.arm_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "layer_id": self.layer_id,
            "arm_id": self.arm_id,
            "withdrawn_ts": self.withdrawn_ts,
            "reason": self.reason,
            "digest": self.digest,
            "created_ts": self.created_ts,
        }
