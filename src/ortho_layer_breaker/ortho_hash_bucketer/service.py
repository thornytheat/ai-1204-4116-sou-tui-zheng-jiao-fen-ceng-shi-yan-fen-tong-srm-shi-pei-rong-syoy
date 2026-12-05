"""Service orchestrating orthogonal multi-layer hashing, targeting, and verdict logging."""

from __future__ import annotations

import time
from typing import Any

from ortho_layer_breaker.audience_targeting.contracts import TrafficContext
from ortho_layer_breaker.audience_targeting.service import AudienceTargetingService
from ortho_layer_breaker.exp_verdict_ledger.contracts import RoutingVerdictEntry
from ortho_layer_breaker.exp_verdict_ledger.service import ExpVerdictLedgerService
from ortho_layer_breaker.layer_config_registry.contracts import LayerConfigVersion
from ortho_layer_breaker.layer_config_registry.service import LayerConfigRegistryService
from ortho_layer_breaker.ortho_hash_bucketer.contracts import (
    BucketerStats,
    LayerAssignment,
    MultiLayerDecision,
    TrafficRoutingRequest,
)
from ortho_layer_breaker.ortho_hash_bucketer.salted_hash_allocator import (
    ConfigHashBucketCache,
    compute_stable_arm_probabilities,
    salted_orthogonal_hash,
    select_arm_by_fraction,
)


class OrthoHashBucketerService:
    """Routes traffic requests across orthogonal experiment layers with WAL-aware cache invalidation."""

    def __init__(
        self,
        registry: LayerConfigRegistryService,
        targeting: AudienceTargetingService,
        ledger: ExpVerdictLedgerService | None = None,
        cache_size: int = 8192,
    ) -> None:
        self._registry = registry
        self._targeting = targeting
        self._ledger = ledger
        self._cache = ConfigHashBucketCache(max_entries=cache_size)

    def cache_stats(self) -> BucketerStats:
        """Return live bucketer cache statistics."""
        return self._cache.stats()

    def preview_arm_probabilities(self, layer: LayerConfigVersion) -> dict[str, float]:
        """Compute normalized log-sum-exp arm probabilities for inspection."""
        pairs = compute_stable_arm_probabilities(layer.arms)
        return {arm.arm_id: prob for arm, prob in pairs}

    def _assign_single_layer(
        self,
        layer: LayerConfigVersion,
        request: TrafficRoutingRequest,
        context: TrafficContext,
    ) -> LayerAssignment:
        slot, fraction = salted_orthogonal_hash(layer.layer_id, layer.layer_salt, request.unit_id)

        if layer.circuit_tripped:
            self._cache.sync_layer_hash(layer.layer_id, layer.config_hash)
            fallback_spec = next(
                (arm for arm in layer.arms if arm.arm_id == layer.fallback_arm_id),
                layer.arms[0],
            )
            return LayerAssignment(
                layer_id=layer.layer_id,
                config_version=layer.version,
                config_hash=layer.config_hash,
                assigned_arm=fallback_spec.arm_id,
                arm_role="fallback",
                bucket_slot=slot,
                hash_fraction=fraction,
                eligible=True,
                circuit_state="TRIPPED_FALLBACK",
                reason_code="CIRCUIT_BREAKER_FALLBACK",
                cache_hit=False,
                params=dict(fallback_spec.params),
            )

        eligibility = self._targeting.evaluate(layer.targeting, context)
        if not eligibility.eligible:
            self._cache.sync_layer_hash(layer.layer_id, layer.config_hash)
            fallback_spec = next(
                (arm for arm in layer.arms if arm.arm_id == layer.fallback_arm_id),
                layer.arms[0],
            )
            return LayerAssignment(
                layer_id=layer.layer_id,
                config_version=layer.version,
                config_hash=layer.config_hash,
                assigned_arm=fallback_spec.arm_id,
                arm_role="control",
                bucket_slot=slot,
                hash_fraction=fraction,
                eligible=False,
                circuit_state="CLOSED",
                reason_code=eligibility.reason_code,
                cache_hit=False,
                params=dict(fallback_spec.params),
            )

        cached = self._cache.get(layer.layer_id, request.unit_id, layer.config_hash)
        if cached is not None:
            return LayerAssignment(
                layer_id=cached.layer_id,
                config_version=cached.config_version,
                config_hash=cached.config_hash,
                assigned_arm=cached.assigned_arm,
                arm_role=cached.arm_role,
                bucket_slot=cached.bucket_slot,
                hash_fraction=cached.hash_fraction,
                eligible=cached.eligible,
                circuit_state=cached.circuit_state,
                reason_code=cached.reason_code,
                cache_hit=True,
                params=dict(cached.params),
            )

        chosen_arm, _ = select_arm_by_fraction(layer.arms, fraction)
        assignment = LayerAssignment(
            layer_id=layer.layer_id,
            config_version=layer.version,
            config_hash=layer.config_hash,
            assigned_arm=chosen_arm.arm_id,
            arm_role=chosen_arm.arm_role,
            bucket_slot=slot,
            hash_fraction=fraction,
            eligible=True,
            circuit_state="CLOSED",
            reason_code="HASH_BUCKET_ASSIGNED",
            cache_hit=False,
            params=dict(chosen_arm.params),
        )
        self._cache.put(layer.layer_id, request.unit_id, layer.config_hash, assignment)
        return assignment

    def route_request(
        self,
        request: TrafficRoutingRequest,
        record_verdict: bool = True,
    ) -> MultiLayerDecision:
        """Evaluate all active orthogonal layers for a request and optionally log verdicts."""
        now_ts = request.request_ts if request.request_ts > 0 else int(time.time())
        active_layers = self._registry.list_active_layers(now_ts=now_ts if request.request_ts > 0 else None)
        if request.layer_ids:
            requested = set(request.layer_ids)
            active_layers = [layer for layer in active_layers if layer.layer_id in requested]

        context = TrafficContext(
            unit_id=request.unit_id,
            platform=request.platform,
            region=request.region,
            scene=request.scene,
            app_version=request.app_version,
            user_segment=request.user_segment,
            attributes=dict(request.attributes),
        )

        assignments: list[LayerAssignment] = []
        merged_params: dict[str, Any] = {}
        verdict_entries: list[RoutingVerdictEntry] = []

        for layer in active_layers:
            assignment = self._assign_single_layer(layer, request, context)
            assignments.append(assignment)
            merged_params[layer.layer_id] = dict(assignment.params)
            if record_verdict and self._ledger is not None:
                verdict_entries.append(
                    RoutingVerdictEntry(
                        decision_id=f"{request.request_id}:{layer.layer_id}:v{layer.version}",
                        request_id=request.request_id,
                        unit_id=request.unit_id,
                        layer_id=layer.layer_id,
                        config_version=assignment.config_version,
                        config_hash=assignment.config_hash,
                        assigned_arm=assignment.assigned_arm,
                        bucket_slot=assignment.bucket_slot,
                        eligible=assignment.eligible,
                        circuit_state=assignment.circuit_state,
                        reason_code=assignment.reason_code,
                        created_ts=now_ts,
                    )
                )

        if record_verdict and self._ledger is not None and verdict_entries:
            self._ledger.record_routing_batch(verdict_entries)

        return MultiLayerDecision(
            request_id=request.request_id,
            unit_id=request.unit_id,
            request_ts=now_ts,
            assignments=tuple(assignments),
            merged_params=merged_params,
        )
