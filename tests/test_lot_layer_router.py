"""Independent unit tests for lot_layer_router."""

from __future__ import annotations

import unittest

from parking_ab_arbiter.core import ParkingArbiterError
from parking_ab_arbiter.lot_layer_router import (
    GarageOverrideRule,
    LayerScheduleWindow,
    LotLayerRouterService,
    ParkingTrafficRequest,
    VariantAllocationWeight,
)
from parking_ab_arbiter.lot_layer_router.orthogonal_router import (
    arbitrate_override_rules,
    select_half_open_window,
)


class TestLotLayerRouter(unittest.TestCase):
    """Contract and boundary tests for orthogonal parking layer routing."""

    def _base_policy(self, rules: list[dict] | None = None) -> dict:
        return {
            "total_slots": 1000,
            "baseline_variant": "baseline_nearest_bay",
            "layers": [
                {
                    "layer_id": "lot_ranking_layer",
                    "salt": "salt_rank",
                    "baseline_variant": "baseline_nearest_bay",
                    "windows": [
                        {
                            "window_id": "win_morning",
                            "start_ts": 1000,
                            "end_ts": 2000,
                            "variants": [
                                {"variant_id": "baseline_nearest_bay", "weight": 0.5},
                                {"variant_id": "rank_v2", "weight": 0.5},
                            ],
                        },
                        {
                            "window_id": "win_peak",
                            "start_ts": 2000,
                            "end_ts": 3000,
                            "variants": [
                                {"variant_id": "baseline_nearest_bay", "weight": 0.2},
                                {"variant_id": "rank_v3", "weight": 0.8},
                            ],
                        },
                    ],
                },
                {
                    "layer_id": "guidance_price_layer",
                    "salt": "salt_price",
                    "baseline_variant": "price_static",
                    "windows": [
                        {
                            "window_id": "win_price",
                            "start_ts": 1000,
                            "end_ts": 3000,
                            "variants": [
                                {"variant_id": "price_static", "weight": 0.5},
                                {"variant_id": "price_dynamic", "weight": 0.5},
                            ],
                        }
                    ],
                },
            ],
            "override_rules": rules or [],
        }

    def test_half_open_window_boundary_exclusive_end(self) -> None:
        """Adjacent [1000, 2000) and [2000, 3000) windows assign ts=2000 only to win_peak."""
        win_a = LayerScheduleWindow(
            window_id="win_morning",
            start_ts=1000,
            end_ts=2000,
            variants=(VariantAllocationWeight("baseline_nearest_bay", 1.0),),
        )
        win_b = LayerScheduleWindow(
            window_id="win_peak",
            start_ts=2000,
            end_ts=3000,
            variants=(VariantAllocationWeight("rank_v3", 1.0),),
        )
        before_end = select_half_open_window((win_a, win_b), 1999, "lot_ranking_layer")
        at_boundary = select_half_open_window((win_a, win_b), 2000, "lot_ranking_layer")
        at_upper_end = select_half_open_window((win_a, win_b), 3000, "lot_ranking_layer")
        self.assertEqual(before_end.window_id, "win_morning")
        self.assertEqual(at_boundary.window_id, "win_peak")
        self.assertIsNone(at_upper_end)

    def test_overlapping_schedule_windows_rejected(self) -> None:
        """Overlapping windows on the same layer must fail explicitly instead of guessing."""
        win_a = LayerScheduleWindow("w1", 1000, 2200, (VariantAllocationWeight("a", 1.0),))
        win_b = LayerScheduleWindow("w2", 2000, 3000, (VariantAllocationWeight("b", 1.0),))
        with self.assertRaises(ParkingArbiterError) as ctx:
            select_half_open_window((win_a, win_b), 2100, "lot_ranking_layer")
        self.assertEqual(ctx.exception.code, "OVERLAPPING_SCHEDULE_WINDOWS")

    def test_override_priority_order_invariant(self) -> None:
        """Reordering overlapping override rules yields identical winner and superseded list."""
        rule_garage = GarageOverrideRule(
            rule_id="r_garage",
            layer_id="lot_ranking_layer",
            district_id="cbd_core",
            garage_id="garage_a",
            priority_tier=100,
            forced_variant="baseline_nearest_bay",
        )
        rule_district = GarageOverrideRule(
            rule_id="r_district",
            layer_id="lot_ranking_layer",
            district_id="cbd_core",
            garage_id=None,
            priority_tier=50,
            forced_variant="rank_v3",
        )
        rule_tie = GarageOverrideRule(
            rule_id="r_alpha_tie",
            layer_id="lot_ranking_layer",
            district_id="cbd_core",
            garage_id="garage_a",
            priority_tier=100,
            forced_variant="rank_v2",
        )
        req = ParkingTrafficRequest("rq1", "drv1", "cbd_core", "garage_a", 1500)
        w1, sup1 = arbitrate_override_rules((rule_district, rule_garage, rule_tie), req, "lot_ranking_layer")
        w2, sup2 = arbitrate_override_rules((rule_tie, rule_district, rule_garage), req, "lot_ranking_layer")
        self.assertEqual(w1.rule_id, "r_alpha_tie")
        self.assertEqual(w2.rule_id, "r_alpha_tie")
        self.assertEqual(sup1, ("r_garage", "r_district"))
        self.assertEqual(sup1, sup2)

    def test_route_cache_invalidation_on_breaker_and_edition_change(self) -> None:
        """Changing (edition_id, config_hash) or tripping breaker evicts stale cached plans."""
        svc = LotLayerRouterService()
        policy = self._base_policy()
        req = ParkingTrafficRequest(
            request_id="rq2",
            driver_id="drv2",
            district_id="cbd_core",
            garage_id="garage_plaza_b",
            request_ts=2500,
            requested_layers=("lot_ranking_layer", "guidance_price_layer"),
        )
        plan1 = svc.route_request(req, policy, edition_id="ed-1", config_hash="hash-a")
        self.assertFalse(plan1.layer_decisions["lot_ranking_layer"].cache_hit)
        plan2 = svc.route_request(req, policy, edition_id="ed-1", config_hash="hash-a")
        self.assertTrue(plan2.layer_decisions["lot_ranking_layer"].cache_hit)
        self.assertEqual(svc.cache_size(), 2)

        evicted = svc.invalidate_cache("ed-2", "hash-b", "queue_jam_trip")
        self.assertEqual(evicted, 2)
        self.assertEqual(svc.cache_size(), 0)
        plan3 = svc.route_request(
            req,
            policy,
            edition_id="ed-2",
            config_hash="hash-b",
            breaker_tripped=True,
            breaker_garages=("garage_plaza_b",),
            breaker_baseline="baseline_nearest_bay",
        )
        self.assertTrue(plan3.breaker_active)
        self.assertEqual(plan3.layer_decisions["lot_ranking_layer"].status_code, "CIRCUIT_BREAKER_BASELINE")
        self.assertEqual(plan3.layer_decisions["lot_ranking_layer"].forced_variant, "baseline_nearest_bay")

    def test_out_of_window_falls_back_to_baseline(self) -> None:
        """Requests outside all scheduled windows fall back safely to layer baseline."""
        svc = LotLayerRouterService()
        policy = self._base_policy()
        req = ParkingTrafficRequest(
            request_id="rq3",
            driver_id="drv3",
            district_id="rail_hub",
            garage_id="garage_w1",
            request_ts=9999,
            requested_layers=("lot_ranking_layer",),
        )
        plan = svc.route_request(req, policy, edition_id="ed-1", config_hash="hash-a")
        dec = plan.layer_decisions["lot_ranking_layer"]
        self.assertEqual(dec.status_code, "NO_ACTIVE_WINDOW_BASELINE")
        self.assertEqual(dec.forced_variant, "baseline_nearest_bay")

    def test_unknown_layer_raises_explicit_error(self) -> None:
        """Requesting an undefined layer raises UNKNOWN_EXPERIMENT_LAYER."""
        svc = LotLayerRouterService()
        req = ParkingTrafficRequest(
            request_id="rq4",
            driver_id="drv4",
            district_id="rail_hub",
            garage_id="garage_w1",
            request_ts=1500,
            requested_layers=("nonexistent_layer",),
        )
        with self.assertRaises(ParkingArbiterError) as ctx:
            svc.route_request(req, self._base_policy(), edition_id="ed-1", config_hash="hash-a")
        self.assertEqual(ctx.exception.code, "UNKNOWN_EXPERIMENT_LAYER")


if __name__ == "__main__":
    unittest.main()
