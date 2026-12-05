"""Salted SHA-256 orthogonal hashing, log-sum-exp weights (TRAP-31), and config-hash cache (TRAP-54)."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import math

from ortho_layer_breaker.core.exp_state_db import InvalidTrafficPayloadError
from ortho_layer_breaker.layer_config_registry.contracts import BucketArmSpec
from ortho_layer_breaker.ortho_hash_bucketer.contracts import (
    BucketCacheEntry,
    BucketerStats,
    LayerAssignment,
)

BUCKET_SLOT_MODULUS = 10_000


def salted_orthogonal_hash(layer_id: str, layer_salt: str, unit_id: str) -> tuple[int, float]:
    """Compute an independent salted SHA-256 bucket slot in [0, 10000) and fraction in [0, 1)."""
    material = f"ortho:{layer_id}:{layer_salt}:{unit_id}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    raw_int = int.from_bytes(digest[:8], byteorder="big", signed=False)
    fraction = raw_int / float(1 << 64)
    slot = int(fraction * BUCKET_SLOT_MODULUS)
    if slot >= BUCKET_SLOT_MODULUS:
        slot = BUCKET_SLOT_MODULUS - 1
    return slot, fraction


def compute_stable_arm_probabilities(arms: tuple[BucketArmSpec, ...]) -> list[tuple[BucketArmSpec, float]]:
    """TRAP-31: Compute numerically stable arm probabilities via log-sum-exp stabilization.

    Shifting log_weights by max_log_weight prevents float overflow for large positive logits
    (e.g. +1200.0) and prevents complete underflow to 0/NaN for extreme negative logits
    (e.g. -1200.0).
    """
    if not arms:
        raise InvalidTrafficPayloadError("cannot allocate probabilities for empty arm list")
    log_weights = [float(arm.log_weight) for arm in arms]
    for arm, lw in zip(arms, log_weights):
        if not math.isfinite(lw):
            raise InvalidTrafficPayloadError(f"non-finite log_weight for arm '{arm.arm_id}'")

    max_lw = max(log_weights)
    shifted_exp = [math.exp(lw - max_lw) for lw in log_weights]
    sum_shifted = sum(shifted_exp)
    if sum_shifted <= 0.0 or not math.isfinite(sum_shifted):
        uniform = 1.0 / len(arms)
        return [(arm, uniform) for arm in arms]

    log_normalizer = max_lw + math.log(sum_shifted)
    raw_probs = [math.exp(lw - log_normalizer) for lw in log_weights]
    prob_sum = sum(raw_probs)
    normalized = [p / prob_sum for p in raw_probs]
    return list(zip(arms, normalized))


def select_arm_by_fraction(
    arms: tuple[BucketArmSpec, ...],
    hash_fraction: float,
) -> tuple[BucketArmSpec, list[tuple[str, float]]]:
    """Map a uniform hash fraction in [0, 1) to an arm using log-sum-exp cumulative intervals."""
    weighted = compute_stable_arm_probabilities(arms)
    cumulative = 0.0
    selected = weighted[-1][0]
    for arm, prob in weighted:
        cumulative += prob
        if hash_fraction < cumulative:
            selected = arm
            break
    distribution = [(arm.arm_id, prob) for arm, prob in weighted]
    return selected, distribution


def rank_arm_alternatives_by_fraction(
    arms: tuple[BucketArmSpec, ...],
    hash_fraction: float,
) -> tuple[BucketArmSpec, ...]:
    """Return every arm ranked starting from the natural bucket assignment.

    The head of the ranking is exactly what ``select_arm_by_fraction`` would choose, so a
    caller that takes the head never diverges from deterministic bucketing. The tail supplies
    the compatible replacement arms an exclusivity arbiter may fall back to for this unit
    without re-hashing or re-salting the layer.
    """
    selected, _ = select_arm_by_fraction(arms, hash_fraction)
    index = next((i for i, arm in enumerate(arms) if arm.arm_id == selected.arm_id), 0)
    return tuple(arms[(index + offset) % len(arms)] for offset in range(len(arms)))


class ConfigHashBucketCache:
    """TRAP-54: LRU cache strictly partitioned and invalidated by layer config_hash."""

    def __init__(self, max_entries: int = 8192) -> None:
        self._max_entries = max(64, int(max_entries))
        self._entries: OrderedDict[tuple[str, str, str], BucketCacheEntry] = OrderedDict()
        self._active_layer_hashes: dict[str, str] = {}
        self._hits = 0
        self._misses = 0
        self._config_invalidations = 0

    def sync_layer_hash(self, layer_id: str, config_hash: str) -> int:
        """Invalidate all cached entries for layer_id whenever its config_hash changes."""
        previous_hash = self._active_layer_hashes.get(layer_id)
        if previous_hash is not None and previous_hash != config_hash:
            evicted = self.invalidate_layer(layer_id)
            self._active_layer_hashes[layer_id] = config_hash
            self._config_invalidations += 1
            return evicted
        self._active_layer_hashes[layer_id] = config_hash
        return 0

    def invalidate_layer(self, layer_id: str) -> int:
        """Purge all cached assignments belonging to a specific layer."""
        stale_keys = [key for key in self._entries if key[0] == layer_id]
        for key in stale_keys:
            del self._entries[key]
        return len(stale_keys)

    def get(self, layer_id: str, unit_id: str, config_hash: str) -> LayerAssignment | None:
        """Look up a cached assignment strictly matching the current config_hash."""
        self.sync_layer_hash(layer_id, config_hash)
        key = (layer_id, unit_id, config_hash)
        entry = self._entries.get(key)
        if entry is None:
            self._misses += 1
            return None
        self._entries.move_to_end(key)
        self._hits += 1
        return entry.assignment

    def put(self, layer_id: str, unit_id: str, config_hash: str, assignment: LayerAssignment) -> None:
        """Store an assignment bound to (layer_id, unit_id, config_hash)."""
        self.sync_layer_hash(layer_id, config_hash)
        key = (layer_id, unit_id, config_hash)
        self._entries[key] = BucketCacheEntry(
            layer_id=layer_id,
            unit_id=unit_id,
            config_hash=config_hash,
            assignment=assignment,
        )
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def stats(self) -> BucketerStats:
        """Return cache utilization and config-invalidation telemetry."""
        return BucketerStats(
            cache_size=len(self._entries),
            cache_hits=self._hits,
            cache_misses=self._misses,
            config_invalidations=self._config_invalidations,
            tracked_layer_hashes=dict(self._active_layer_hashes),
        )
