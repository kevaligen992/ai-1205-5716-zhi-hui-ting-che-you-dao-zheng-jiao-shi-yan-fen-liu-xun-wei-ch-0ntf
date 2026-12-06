"""SHA-256 salted hashing and Hamilton largest-remainder slot conservation."""

from __future__ import annotations

import hashlib
import math
from decimal import Decimal

from parking_ab_arbiter.core import ParkingArbiterError

from .contracts import (
    DriverBucketAssignment,
    LayerSlotMap,
    VariantSlotRange,
    WeightedVariantInput,
)


def allocate_hamilton_slots(
    variants: tuple[WeightedVariantInput, ...],
    total_slots: int,
) -> tuple[VariantSlotRange, ...]:
    """Allocate integer traffic slots with Hamilton largest-remainder conservation."""
    if total_slots <= 0:
        raise ParkingArbiterError("INVALID_TOTAL_SLOTS", f"total_slots must be > 0, got {total_slots}.")
    if not variants:
        raise ParkingArbiterError("EMPTY_VARIANT_LIST", "At least one variant is required for bucketing.")

    cleaned: list[tuple[str, Decimal]] = []
    for item in variants:
        if not math.isfinite(item.weight) or item.weight < 0.0:
            raise ParkingArbiterError(
                "INVALID_VARIANT_WEIGHT",
                f"Variant '{item.variant_id}' has invalid weight {item.weight}.",
            )
        cleaned.append((item.variant_id, Decimal(str(item.weight))))

    weight_sum = sum(w for _, w in cleaned)
    if weight_sum <= Decimal("0"):
        raise ParkingArbiterError("ZERO_WEIGHT_SUM", "Sum of variant weights must be positive.")

    total_dec = Decimal(total_slots)
    quotas: list[tuple[str, int, Decimal, float]] = []
    assigned_floor = 0
    for variant_id, dec_weight in cleaned:
        exact = (dec_weight / weight_sum) * total_dec
        base = int(exact)
        remainder = exact - Decimal(base)
        quotas.append((variant_id, base, remainder, float(exact)))
        assigned_floor += base

    shortfall = total_slots - assigned_floor
    if shortfall > 0:
        ranked = sorted(quotas, key=lambda row: (-row[2], row[0]))
        bonus_ids = {row[0] for row in ranked[:shortfall]}
    else:
        bonus_ids = set()

    ranges: list[VariantSlotRange] = []
    cursor = 0
    for variant_id, base, _, exact_float in quotas:
        count = base + (1 if variant_id in bonus_ids else 0)
        end_slot = cursor + count
        ranges.append(
            VariantSlotRange(
                variant_id=variant_id,
                start_slot=cursor,
                end_slot=end_slot,
                slot_count=count,
                exact_quota=exact_float,
            )
        )
        cursor = end_slot

    if cursor != total_slots:
        raise ParkingArbiterError(
            "SLOT_CONSERVATION_VIOLATION",
            f"Allocated {cursor} slots instead of {total_slots}.",
        )
    return tuple(ranges)


def compute_salted_slot(
    driver_id: str,
    layer_id: str,
    salt: str,
    total_slots: int,
) -> tuple[int, str]:
    """Hash driver_id + layer_id + salt via SHA-256 into deterministic [0, total_slots)."""
    if not driver_id:
        raise ParkingArbiterError("EMPTY_DRIVER_ID", "driver_id must be non-empty.")
    if not salt:
        raise ParkingArbiterError("EMPTY_LAYER_SALT", f"Layer '{layer_id}' salt must be non-empty.")
    material = f"{driver_id}\x1f{layer_id}\x1f{salt}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    raw_u64 = int.from_bytes(digest[:8], byteorder="big", signed=False)
    return raw_u64 % total_slots, digest.hex()[:12]


def lookup_slot_variant(slot_map: LayerSlotMap, slot_index: int) -> str:
    """Map integer slot_index into its half-open [start_slot, end_slot) variant."""
    for seg in slot_map.ranges:
        if seg.start_slot <= slot_index < seg.end_slot:
            return seg.variant_id
    raise ParkingArbiterError(
        "SLOT_OUT_OF_RANGE",
        f"Slot index {slot_index} not covered by layer '{slot_map.layer_id}' ranges.",
    )


def assign_with_slot_map(
    driver_id: str,
    slot_map: LayerSlotMap,
    forced_variant: str | None = None,
    cache_hit: bool = False,
) -> DriverBucketAssignment:
    """Evaluate driver bucket assignment against an already-conserved LayerSlotMap."""
    slot_index, digest_prefix = compute_salted_slot(
        driver_id=driver_id,
        layer_id=slot_map.layer_id,
        salt=slot_map.salt,
        total_slots=slot_map.total_slots,
    )
    if forced_variant is not None:
        return DriverBucketAssignment(
            driver_id=driver_id,
            layer_id=slot_map.layer_id,
            edition_id=slot_map.edition_id,
            config_hash=slot_map.config_hash,
            slot_index=slot_index,
            total_slots=slot_map.total_slots,
            assigned_variant=forced_variant,
            digest_prefix=digest_prefix,
            is_forced=True,
            cache_hit=cache_hit,
        )
    assigned = lookup_slot_variant(slot_map, slot_index)
    return DriverBucketAssignment(
        driver_id=driver_id,
        layer_id=slot_map.layer_id,
        edition_id=slot_map.edition_id,
        config_hash=slot_map.config_hash,
        slot_index=slot_index,
        total_slots=slot_map.total_slots,
        assigned_variant=assigned,
        digest_prefix=digest_prefix,
        is_forced=False,
        cache_hit=cache_hit,
    )
