"""Independent unit tests for driver_salt_bucketer."""

from __future__ import annotations

import unittest

from parking_ab_arbiter.core import ParkingArbiterError
from parking_ab_arbiter.driver_salt_bucketer import (
    DriverSaltBucketerService,
    WeightedVariantInput,
)
from parking_ab_arbiter.driver_salt_bucketer.salt_bucketer import allocate_hamilton_slots


class TestDriverSaltBucketer(unittest.TestCase):
    """Tests for SHA-256 salted bucketing and Hamilton largest-remainder conservation."""

    def test_hamilton_largest_remainder_conserves_total_slots(self) -> None:
        """Equal 1/3 weights over 1000 slots conserve sum(slot_count) == 1000."""
        variants = (
            WeightedVariantInput("v_alpha", 1.0 / 3.0),
            WeightedVariantInput("v_beta", 1.0 / 3.0),
            WeightedVariantInput("v_gamma", 1.0 / 3.0),
        )
        ranges = allocate_hamilton_slots(variants, total_slots=1000)
        counts = [r.slot_count for r in ranges]
        self.assertEqual(sum(counts), 1000)
        self.assertEqual(counts, [334, 333, 333])
        self.assertEqual(ranges[0].start_slot, 0)
        self.assertEqual(ranges[-1].end_slot, 1000)

    def test_naive_rounding_vs_hamilton_on_uneven_prime_slots(self) -> None:
        """ counterexample: 3-way split on 97 slots loses slots under naive round(), Hamilton preserves 97."""
        variants = (
            WeightedVariantInput("arm_a", 0.333),
            WeightedVariantInput("arm_b", 0.333),
            WeightedVariantInput("arm_c", 0.334),
        )
        naive_rounded = sum(round(v.weight * 97) for v in variants)
        self.assertEqual(naive_rounded, 96)  # Naive rounding loses 1 slot out of 97
        ranges = allocate_hamilton_slots(variants, total_slots=97)
        self.assertEqual(sum(r.slot_count for r in ranges), 97)
        self.assertEqual(sum(r.slot_count for r in ranges), ranges[-1].end_slot)

    def test_sha256_salted_assignment_deterministic_and_orthogonal(self) -> None:
        """Same (driver, layer, salt) maps identically across repeated calls; distinct salts are orthogonal."""
        svc = DriverSaltBucketerService()
        variants_a = (
            WeightedVariantInput("ctrl_a", 0.5),
            WeightedVariantInput("trt_a", 0.5),
        )
        variants_b = (
            WeightedVariantInput("ctrl_b", 0.5),
            WeightedVariantInput("trt_b", 0.5),
        )
        assigns_a = [
            svc.assign_driver(f"drv_{i}", "ed-1", "h1", "layer_a", "salt_a_2026", variants_a, 1000)
            for i in range(120)
        ]
        assigns_a_repeat = [
            svc.assign_driver(f"drv_{i}", "ed-1", "h1", "layer_a", "salt_a_2026", variants_a, 1000)
            for i in range(120)
        ]
        self.assertEqual(
            [(a.slot_index, a.assigned_variant) for a in assigns_a],
            [(a.slot_index, a.assigned_variant) for a in assigns_a_repeat],
        )

        assigns_b = [
            svc.assign_driver(f"drv_{i}", "ed-1", "h1", "layer_b", "salt_b_2026", variants_b, 1000)
            for i in range(120)
        ]
        ortho = svc.verify_orthogonality(assigns_a, assigns_b)
        self.assertEqual(ortho["shared_drivers"], 120)
        self.assertEqual(ortho["unique_pairs"], 4)

    def test_slot_map_cache_invalidated_on_config_hash_change(self) -> None:
        """Salt or weight edition hash change evicts prior cached slot maps."""
        svc = DriverSaltBucketerService()
        variants = (
            WeightedVariantInput("ctrl", 0.5),
            WeightedVariantInput("trt", 0.5),
        )
        first = svc.assign_driver("drv_1", "ed-1", "hash-1", "layer_a", "salt_1", variants, 1000)
        self.assertFalse(first.cache_hit)
        second = svc.assign_driver("drv_2", "ed-1", "hash-1", "layer_a", "salt_1", variants, 1000)
        self.assertTrue(second.cache_hit)

        evicted = svc.invalidate_cache("ed-2", "hash-2", "breaker_trip")
        self.assertEqual(evicted, 1)
        self.assertEqual(svc.cache_size(), 0)
        third = svc.assign_driver("drv_2", "ed-2", "hash-2", "layer_a", "salt_1", variants, 1000)
        self.assertFalse(third.cache_hit)

    def test_forced_variant_bypasses_slot_lookup_preserving_slot_trace(self) -> None:
        """Circuit breaker or override forced_variant pins outcome while keeping slot audit trace."""
        svc = DriverSaltBucketerService()
        variants = (WeightedVariantInput("baseline_nearest_bay", 1.0),)
        res = svc.assign_driver(
            driver_id="drv_forced",
            edition_id="ed-1",
            config_hash="hash-1",
            layer_id="lot_ranking_layer",
            salt="salt_rank",
            variants=variants,
            total_slots=1000,
            forced_variant="baseline_nearest_bay",
        )
        self.assertTrue(res.is_forced)
        self.assertEqual(res.assigned_variant, "baseline_nearest_bay")
        self.assertTrue(0 <= res.slot_index < 1000)

    def test_invalid_weights_and_empty_driver_rejected(self) -> None:
        """Negative weight, zero sum, or empty driver_id raises explicit error codes."""
        svc = DriverSaltBucketerService()
        with self.assertRaises(ParkingArbiterError) as ctx1:
            allocate_hamilton_slots((WeightedVariantInput("a", 0.0), WeightedVariantInput("b", 0.0)), 100)
        self.assertEqual(ctx1.exception.code, "ZERO_WEIGHT_SUM")

        with self.assertRaises(ParkingArbiterError) as ctx2:
            svc.assign_driver("", "ed-1", "h1", "layer_a", "salt", (WeightedVariantInput("a", 1.0),), 100)
        self.assertEqual(ctx2.exception.code, "EMPTY_DRIVER_ID")


if __name__ == "__main__":
    unittest.main()
