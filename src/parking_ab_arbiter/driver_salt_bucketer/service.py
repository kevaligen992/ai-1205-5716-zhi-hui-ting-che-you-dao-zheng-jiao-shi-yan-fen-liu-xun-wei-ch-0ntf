"""Public service facade for deterministic salted bucketing and slot cache guards."""

from __future__ import annotations

from parking_ab_arbiter.core import compute_config_hash

from .contracts import (
    DriverBucketAssignment,
    LayerSlotMap,
    WeightedVariantInput,
)
from .salt_bucketer import allocate_hamilton_slots, assign_with_slot_map


class DriverSaltBucketerService:
    """Maintains edition-keyed slot maps and assigns drivers deterministically."""

    def __init__(self) -> None:
        self._slot_map_cache: dict[tuple[str, str, str, str], LayerSlotMap] = {}
        self._active_edition_key: tuple[str, str] | None = None
        self.invalidation_events: list[dict[str, str]] = []

    def invalidate_cache(self, new_edition_id: str, new_config_hash: str, reason: str) -> int:
        """Evict cached slot maps when (edition_id, config_hash) changes."""
        evicted = len(self._slot_map_cache)
        self._slot_map_cache.clear()
        self._active_edition_key = (new_edition_id, new_config_hash)
        self.invalidation_events.append(
            {
                "edition_id": new_edition_id,
                "config_hash": new_config_hash,
                "reason": reason,
                "evicted_entries": str(evicted),
            }
        )
        return evicted

    def cache_size(self) -> int:
        """Return number of cached layer slot maps."""
        return len(self._slot_map_cache)

    def build_slot_map(
        self,
        edition_id: str,
        config_hash: str,
        layer_id: str,
        salt: str,
        variants: tuple[WeightedVariantInput, ...],
        total_slots: int = 1000,
    ) -> tuple[LayerSlotMap, bool]:
        """Build or fetch a conserved slot map under the active (edition_id, config_hash)."""
        if self._active_edition_key != (edition_id, config_hash):
            self.invalidate_cache(edition_id, config_hash, "edition_hash_mismatch")

        variant_sig = compute_config_hash(
            [(v.variant_id, round(v.weight, 12)) for v in variants] + [salt, total_slots]
        )
        cache_key = (edition_id, config_hash, layer_id, variant_sig)
        cached = self._slot_map_cache.get(cache_key)
        if cached is not None:
            return cached, True

        ranges = allocate_hamilton_slots(variants, total_slots)
        slot_map = LayerSlotMap(
            edition_id=edition_id,
            config_hash=config_hash,
            layer_id=layer_id,
            salt=salt,
            total_slots=total_slots,
            ranges=ranges,
        )
        self._slot_map_cache[cache_key] = slot_map
        return slot_map, False

    def assign_driver(
        self,
        driver_id: str,
        edition_id: str,
        config_hash: str,
        layer_id: str,
        salt: str,
        variants: tuple[WeightedVariantInput, ...],
        total_slots: int = 1000,
        forced_variant: str | None = None,
    ) -> DriverBucketAssignment:
        """Assign a single driver to a variant in a conserved orthogonal slot table."""
        slot_map, cache_hit = self.build_slot_map(
            edition_id=edition_id,
            config_hash=config_hash,
            layer_id=layer_id,
            salt=salt,
            variants=variants,
            total_slots=total_slots,
        )
        return assign_with_slot_map(
            driver_id=driver_id,
            slot_map=slot_map,
            forced_variant=forced_variant,
            cache_hit=cache_hit,
        )

    def verify_orthogonality(
        self,
        assignments_a: list[DriverBucketAssignment],
        assignments_b: list[DriverBucketAssignment],
    ) -> dict[str, object]:
        """Verify two layers have independent joint bucket counts across shared drivers."""
        by_driver_a = {a.driver_id: a.assigned_variant for a in assignments_a}
        by_driver_b = {b.driver_id: b.assigned_variant for b in assignments_b}
        shared = sorted(set(by_driver_a) & set(by_driver_b))
        joint_counts: dict[str, int] = {}
        for driver_id in shared:
            pair_key = f"{by_driver_a[driver_id]}|{by_driver_b[driver_id]}"
            joint_counts[pair_key] = joint_counts.get(pair_key, 0) + 1
        return {
            "shared_drivers": len(shared),
            "unique_pairs": len(joint_counts),
            "joint_counts": joint_counts,
        }
