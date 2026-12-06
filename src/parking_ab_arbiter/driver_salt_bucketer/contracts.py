"""Data contracts for deterministic salted driver bucketing and slot quotas."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class WeightedVariantInput:
    """Variant weight input for traffic slot quota allocation."""

    variant_id: str
    weight: float


@dataclass(frozen=True)
class VariantSlotRange:
    """Contiguous half-open slot range [start_slot, end_slot) assigned to a variant."""

    variant_id: str
    start_slot: int
    end_slot: int
    slot_count: int
    exact_quota: float


@dataclass(frozen=True)
class LayerSlotMap:
    """Conserved slot partition table for one experiment layer and edition."""

    edition_id: str
    config_hash: str
    layer_id: str
    salt: str
    total_slots: int
    ranges: tuple[VariantSlotRange, ...]


@dataclass(frozen=True)
class DriverBucketAssignment:
    """Deterministic salted bucketing verdict for one driver on one layer."""

    driver_id: str
    layer_id: str
    edition_id: str
    config_hash: str
    slot_index: int
    total_slots: int
    assigned_variant: str
    digest_prefix: str
    is_forced: bool = False
    cache_hit: bool = False
