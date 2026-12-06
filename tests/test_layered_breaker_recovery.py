"""Regression tests for layered breaker attribution, durable recovery, and multi-garage isolation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from parking_ab_arbiter.lot_layer_router import ParkingTrafficRequest
from parking_ab_arbiter.parking_exp_registry import (
    build_variant_layer_index,
    extract_layer_dependency_index,
)
from parking_ab_arbiter.pipeline import ParkingAbPipeline
from parking_ab_arbiter.queue_jam_breaker import (
    BREAKER_SCOPE_GARAGE_WIDE,
    BREAKER_SCOPE_LAYER,
    BreakerStateStore,
    BreakerThresholds,
    GateTelemetryEvent,
    QueueJamBreakerService,
    attribute_timeout_surge,
    compute_downstream_closure,
)

DEPENDENCY_INDEX = {
    "lot_ranking_layer": (),
    "guidance_price_layer": ("lot_ranking_layer",),
    "ev_bay_priority_layer": ("lot_ranking_layer",),
}
VARIANT_INDEX = {
    "baseline_nearest_bay": "lot_ranking_layer",
    "rank_walking_time_v2": "lot_ranking_layer",
    "rank_turnover_aware_v3": "lot_ranking_layer",
    "price_static_tariff": "guidance_price_layer",
    "price_congestion_nudge": "guidance_price_layer",
    "ev_fifo_standard": "ev_bay_priority_layer",
    "ev_fastcharge_reserve": "ev_bay_priority_layer",
}


def surge_events(garage_id: str, variants: list[str], base_ts: int = 1_764_932_000) -> list[GateTelemetryEvent]:
    """Build a deterministic all-timeout telemetry burst for the given variants."""
    return [
        GateTelemetryEvent(
            garage_id=garage_id,
            ts=base_ts + idx,
            dwell_ms=14_000.0,
            timed_out=True,
            active_variant=variant,
        )
        for idx, variant in enumerate(variants)
    ]


class TestLayerAttributionAndBlastRadius(unittest.TestCase):
    """Pure unit tests for timeout attribution and dependency-closure logic."""

    def test_downstream_closure_covers_origin_and_transitive_dependents(self) -> None:
        """Sealing the ranking layer also seals every layer depending on it."""
        closure = compute_downstream_closure("lot_ranking_layer", DEPENDENCY_INDEX)
        self.assertEqual(
            closure,
            ("ev_bay_priority_layer", "guidance_price_layer", "lot_ranking_layer"),
        )
        # A leaf layer's blast radius is only itself.
        self.assertEqual(
            compute_downstream_closure("ev_bay_priority_layer", DEPENDENCY_INDEX),
            ("ev_bay_priority_layer",),
        )

    def test_single_layer_timeout_gets_layer_scoped_attribution(self) -> None:
        """All timeouts mapping to one known layer produce a precise LAYER_SCOPED seal."""
        events = surge_events("g1", ["rank_turnover_aware_v3"] * 9)
        attribution = attribute_timeout_surge(
            "g1", events, VARIANT_INDEX, DEPENDENCY_INDEX
        )
        self.assertEqual(attribution.breaker_scope, BREAKER_SCOPE_LAYER)
        self.assertEqual(attribution.origin_layer, "lot_ranking_layer")
        self.assertEqual(attribution.timeout_events, 9)
        self.assertEqual(
            attribution.sealed_layers,
            ("ev_bay_priority_layer", "guidance_price_layer", "lot_ranking_layer"),
        )
        self.assertEqual(attribution.reason_code, "TIMEOUT_SURGE_LAYER_ATTRIBUTED")

    def test_multi_layer_timeout_forces_garage_wide_fallback(self) -> None:
        """Timeouts spanning two layers cannot be independently attributed -> whole garage."""
        events = surge_events(
            "g1",
            ["rank_turnover_aware_v3"] * 5 + ["price_congestion_nudge"] * 4,
        )
        attribution = attribute_timeout_surge(
            "g1", events, VARIANT_INDEX, DEPENDENCY_INDEX
        )
        self.assertEqual(attribution.breaker_scope, BREAKER_SCOPE_GARAGE_WIDE)
        self.assertEqual(
            sorted(attribution.attributed_layers),
            ["guidance_price_layer", "lot_ranking_layer"],
        )
        self.assertEqual(attribution.reason_code, "TIMEOUT_SURGE_MULTI_LAYER")

    def test_unknown_variant_timeout_forces_garage_wide_fallback(self) -> None:
        """An unmapped timeout variant denies precise attribution and seals the whole garage."""
        events = surge_events(
            "g1", ["rank_turnover_aware_v3"] * 5 + ["shadow_canary_unknown"] * 3
        )
        attribution = attribute_timeout_surge(
            "g1", events, VARIANT_INDEX, DEPENDENCY_INDEX
        )
        self.assertEqual(attribution.breaker_scope, BREAKER_SCOPE_GARAGE_WIDE)
        self.assertEqual(attribution.unattributed_variants, ("shadow_canary_unknown",))
        self.assertEqual(attribution.reason_code, "TIMEOUT_SURGE_UNATTRIBUTED")

    def test_no_timeout_event_never_claims_layer_attribution(self) -> None:
        """Healthy telemetry without any timeout cannot justify a layer-scoped conclusion."""
        events = [
            GateTelemetryEvent("g1", 1, 4000.0, timed_out=False, active_variant="rank_walking_time_v2")
            for _ in range(8)
        ]
        attribution = attribute_timeout_surge(
            "g1", events, VARIANT_INDEX, DEPENDENCY_INDEX
        )
        self.assertEqual(attribution.breaker_scope, BREAKER_SCOPE_GARAGE_WIDE)
        self.assertEqual(attribution.timeout_events, 0)


class TestLayerScopedRoutingSparesOrthogonalExperiments(unittest.TestCase):
    """Pipeline-level tests proving precise seals suppress stack-overlap fallout."""

    def _pipeline(self, tmp: Path) -> ParkingAbPipeline:
        return ParkingAbPipeline(db_path=tmp / "scoped.db")

    def test_layer_scoped_trip_seals_origin_and_downstream_with_garage_overlay(self) -> None:
        """Ranking-layer timeout seals ranking + downstream layers in the tripped garage only."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            pipe = self._pipeline(tmp)
            events = surge_events("garage_plaza_b", ["rank_turnover_aware_v3"] * 9)
            outcome = pipe.ingest_telemetry_and_propagate(events)

            self.assertEqual(outcome["breaker_state"], "OPEN")
            scope = outcome["garage_breaker_scopes"]["garage_plaza_b"]
            self.assertEqual(scope["breaker_scope"], BREAKER_SCOPE_LAYER)
            self.assertEqual(scope["origin_layer"], "lot_ranking_layer")
            self.assertEqual(
                set(scope["sealed_layers"]),
                {"lot_ranking_layer", "guidance_price_layer", "ev_bay_priority_layer"},
            )

            edition = pipe.active_edition()
            overlay = edition.breaker_overlay.overlay_for("garage_plaza_b")
            self.assertIsNotNone(overlay)
            self.assertEqual(overlay.breaker_scope, BREAKER_SCOPE_LAYER)
            self.assertNotEqual(outcome["previous_edition_id"], outcome["active_edition_id"])

    def test_layer_scoped_route_does_not_touch_unrelated_garage(self) -> None:
        """A layer-scoped seal on one garage leaves another garage's experiments live."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            pipe = self._pipeline(tmp)
            pipe.ingest_telemetry_and_propagate(
                surge_events("garage_plaza_b", ["rank_turnover_aware_v3"] * 9)
            )

            sealed = pipe.dispatch_request(
                ParkingTrafficRequest("rq-sealed", "drv-1", "cbd_core", "garage_plaza_b", 1_764_933_000)
            )
            self.assertTrue(sealed["breaker_active"])
            for layer_id, layer in sealed["layers"].items():
                self.assertEqual(layer["decision_status"], "CIRCUIT_BREAKER_BASELINE")
                self.assertEqual(layer["breaker_scope"], BREAKER_SCOPE_LAYER)
            self.assertEqual(
                sealed["layers"]["lot_ranking_layer"]["assigned_variant"],
                "baseline_nearest_bay",
            )

            unaffected = pipe.dispatch_request(
                ParkingTrafficRequest("rq-live", "drv-2", "rail_hub", "garage_east_2", 1_764_933_000)
            )
            self.assertFalse(unaffected["breaker_active"])
            for layer in unaffected["layers"].values():
                self.assertIsNone(layer["breaker_scope"])
                self.assertNotEqual(layer["decision_status"], "CIRCUIT_BREAKER_BASELINE")

    def test_ambiguous_attribution_rolls_back_entire_garage_baseline(self) -> None:
        """Cross-layer timeouts trigger GARAGE_WIDE scope covering every layer."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            pipe = self._pipeline(tmp)
            events = surge_events(
                "garage_plaza_b",
                ["rank_turnover_aware_v3"] * 5 + ["price_congestion_nudge"] * 4,
            )
            outcome = pipe.ingest_telemetry_and_propagate(events)
            scope = outcome["garage_breaker_scopes"]["garage_plaza_b"]
            self.assertEqual(scope["breaker_scope"], BREAKER_SCOPE_GARAGE_WIDE)
            self.assertIsNone(scope["origin_layer"])
            self.assertEqual(scope["sealed_layers"], [])

            edition = pipe.active_edition()
            overlay = edition.breaker_overlay.overlay_for("garage_plaza_b")
            self.assertTrue(overlay.is_layer_sealed("ev_bay_priority_layer"))


class TestDurableRecoveryAndMultiGarageIsolation(unittest.TestCase):
    """Crash recovery, cooldown continuation, and no collective punishment tests."""

    def test_breaker_runtime_persists_and_resumes_cooldown_after_restart(self) -> None:
        """A new service instance against the same DB resumes OPEN state and cooldown anchor."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "durable.db"
            pipe = ParkingAbPipeline(db_path=db_path)
            trip = pipe.ingest_telemetry_and_propagate(
                surge_events("garage_plaza_b", ["rank_turnover_aware_v3"] * 9, base_ts=1_000),
                now_ts=1_000,
            )
            self.assertEqual(trip["breaker_state"], "OPEN")
            tripped_edition = trip["active_edition_id"]

            # Simulate service interruption: brand new pipeline/service on the same DB.
            restored_pipe = ParkingAbPipeline(db_path=db_path)
            runtime = restored_pipe.jam_breaker.get_garage_runtime("garage_plaza_b")
            self.assertEqual(runtime.state, "OPEN")
            self.assertEqual(runtime.tripped_at, 1_000)
            self.assertEqual(runtime.breaker_scope, BREAKER_SCOPE_LAYER)
            self.assertIn("guidance_price_layer", runtime.sealed_layers)

            # Cooldown still applies after restart: healthy burst before t=1300 must hold OPEN.
            early_healthy = [
                GateTelemetryEvent("garage_plaza_b", 1_100 + i, 4_000.0, False, "baseline_nearest_bay")
                for i in range(9)
            ]
            held = restored_pipe.ingest_telemetry_and_propagate(early_healthy, now_ts=1_100)
            self.assertEqual(held["breaker_state"], "OPEN")
            self.assertEqual(held["status_code"], "BREAKER_REMAINS_OPEN")

            # Routing after restart still enforces the persisted seal (no amnesia unlock).
            routed = restored_pipe.dispatch_request(
                ParkingTrafficRequest("rq-after-restart", "drv-9", "cbd_core", "garage_plaza_b", 1_200)
            )
            self.assertTrue(routed["breaker_active"])
            self.assertEqual(
                routed["layers"]["lot_ranking_layer"]["decision_status"],
                "CIRCUIT_BREAKER_BASELINE",
            )

            # After cooldown elapses, strongly healthy telemetry recovers and un-seals.
            recovered_healthy = [
                GateTelemetryEvent("garage_plaza_b", 1_400 + i, 2_000.0, False, "baseline_nearest_bay")
                for i in range(9)
            ]
            recovered = restored_pipe.ingest_telemetry_and_propagate(
                recovered_healthy, now_ts=1_400
            )
            self.assertEqual(recovered["breaker_state"], "CLOSED")
            self.assertEqual(recovered["recovered_garages"], ["garage_plaza_b"])
            self.assertNotEqual(tripped_edition, recovered["active_edition_id"])
            self.assertFalse(
                restored_pipe.active_edition().breaker_overlay.overlay_for("garage_plaza_b")
            )
            self.assertEqual(
                restored_pipe.jam_breaker.get_garage_state("garage_plaza_b"), "CLOSED"
            )

    def test_state_store_round_trips_layer_scoped_runtime(self) -> None:
        """The SQLite breaker state store round-trips scope and sealed-layer metadata."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            store = BreakerStateStore(Path(tmp_dir) / "brk.db")
            pipe_service = QueueJamBreakerService(
                BreakerThresholds(min_observations=4), db_path=Path(tmp_dir) / "brk.db"
            )
            pipe_service.evaluate_telemetry(
                surge_events("garage_x", ["rank_turnover_aware_v3"] * 4),
                edition_id="ed-1",
                config_hash="h1",
                now_ts=500,
                variant_to_layer=VARIANT_INDEX,
                layer_depends_on=DEPENDENCY_INDEX,
            )
            reloaded = BreakerStateStore(Path(tmp_dir) / "brk.db").load_all()
            self.assertIn("garage_x", reloaded)
            runtime = reloaded["garage_x"]
            self.assertEqual(runtime.breaker_scope, BREAKER_SCOPE_LAYER)
            self.assertEqual(runtime.origin_layer, "lot_ranking_layer")
            self.assertEqual(runtime.tripped_at, 500)
            self.assertEqual(
                set(runtime.sealed_layers),
                {"lot_ranking_layer", "guidance_price_layer", "ev_bay_priority_layer"},
            )

    def test_half_open_runtime_survives_restart_without_losing_scope(self) -> None:
        """OPEN->HALF_OPEN transition is checkpointed; restart resumes HALF_OPEN, not CLOSED."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "halfopen.db"
            pipe = ParkingAbPipeline(db_path=db_path)
            pipe.ingest_telemetry_and_propagate(
                surge_events("garage_plaza_b", ["rank_turnover_aware_v3"] * 9, base_ts=1_000),
                now_ts=1_000,
            )
            # Post-cooldown but only mildly healthy: one timeout keeps the
            # timeout rate (1/9 ~= 0.11) above the recover threshold (0.07),
            # while it stays below the trip threshold (0.18), parking HALF_OPEN.
            mild = [
                GateTelemetryEvent(
                    "garage_plaza_b",
                    1_400 + i,
                    3_500.0,
                    timed_out=(i == 0),
                    active_variant="baseline_nearest_bay",
                )
                for i in range(9)
            ]
            half = pipe.ingest_telemetry_and_propagate(mild, now_ts=1_400)
            self.assertEqual(half["tripped_garages"], ["garage_plaza_b"])
            self.assertEqual(
                pipe.jam_breaker.get_garage_state("garage_plaza_b"), "HALF_OPEN"
            )

            restored = ParkingAbPipeline(db_path=db_path)
            runtime = restored.jam_breaker.get_garage_runtime("garage_plaza_b")
            self.assertEqual(runtime.state, "HALF_OPEN")
            self.assertEqual(runtime.breaker_scope, BREAKER_SCOPE_LAYER)
            self.assertEqual(runtime.tripped_at, 1_000)
            # Sealing must remain enforced while the garage is only half-open.
            routed = restored.dispatch_request(
                ParkingTrafficRequest("rq-ho", "drv-ho", "cbd_core", "garage_plaza_b", 1_500)
            )
            self.assertTrue(routed["breaker_active"])
            self.assertEqual(
                routed["layers"]["lot_ranking_layer"]["decision_status"],
                "CIRCUIT_BREAKER_BASELINE",
            )

    def test_recovering_one_garage_does_not_unseal_other_tripped_garages(self) -> None:
        """Concurrent breaker seals: local recovery must not grant collective amnesty."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "multi.db"
            pipe = ParkingAbPipeline(db_path=db_path)
            # Two garages trip concurrently with independent attributions.
            pipe.ingest_telemetry_and_propagate(
                surge_events("garage_plaza_b", ["rank_turnover_aware_v3"] * 9, base_ts=1_000),
                now_ts=1_000,
            )
            second = pipe.ingest_telemetry_and_propagate(
                surge_events("garage_west_1", ["rank_walking_time_v2"] * 9, base_ts=1_020),
                now_ts=1_020,
            )
            self.assertEqual(
                sorted(second["tripped_garages"]),
                ["garage_plaza_b", "garage_west_1"],
            )
            edition_two_open = pipe.active_edition()
            self.assertEqual(
                sorted(edition_two_open.breaker_overlay.affected_garages),
                ["garage_plaza_b", "garage_west_1"],
            )

            # Only garage_plaza_b reports healthy telemetry after the cooldown.
            healthy_b = [
                GateTelemetryEvent("garage_plaza_b", 1_400 + i, 2_000.0, False, "baseline_nearest_bay")
                for i in range(9)
            ]
            partial = pipe.ingest_telemetry_and_propagate(healthy_b, now_ts=1_400)
            self.assertEqual(partial["recovered_garages"], ["garage_plaza_b"])
            self.assertEqual(partial["tripped_garages"], ["garage_west_1"])

            edition_after = pipe.active_edition()
            self.assertTrue(edition_after.breaker_overlay.tripped)
            self.assertIsNone(
                edition_after.breaker_overlay.overlay_for("garage_plaza_b"),
                "Recovered garage overlay must be removed locally.",
            )
            still_sealed = edition_after.breaker_overlay.overlay_for("garage_west_1")
            self.assertIsNotNone(still_sealed)
            self.assertEqual(still_sealed.state, "OPEN")

            # garage_west_1 traffic remains baseline while garage_plaza_b is live again.
            still_break = pipe.dispatch_request(
                ParkingTrafficRequest("rq-west", "drv-w", "cbd_core", "garage_west_1", 1_500)
            )
            self.assertTrue(still_break["breaker_active"])
            live_again = pipe.dispatch_request(
                ParkingTrafficRequest("rq-b", "drv-b", "cbd_core", "garage_plaza_b", 1_500)
            )
            self.assertFalse(live_again["breaker_active"])


class TestLayerStrategyReadback(unittest.TestCase):
    """Readback must report per-layer effective strategy and breaker edition/version."""

    def test_readback_reports_scoped_layers_and_edition_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            pipe = ParkingAbPipeline(db_path=Path(tmp_dir) / "readback.db")
            pipe.ingest_telemetry_and_propagate(
                surge_events("garage_plaza_b", ["rank_turnover_aware_v3"] * 9)
            )
            readback = pipe.readback_layer_strategies()
            edition = pipe.active_edition()
            self.assertEqual(readback["edition_id"], edition.edition_id)
            self.assertEqual(readback["edition_version"], edition.version)
            self.assertEqual(readback["config_hash"], edition.config_hash)

            garage_view = readback["garages"]["garage_plaza_b"]
            self.assertEqual(garage_view["breaker_state"], "OPEN")
            self.assertEqual(garage_view["breaker_scope"], BREAKER_SCOPE_LAYER)
            ranking = garage_view["layers"]["lot_ranking_layer"]
            self.assertEqual(ranking["effective_mode"], "BASELINE_FALLBACK")
            self.assertFalse(ranking["sealed_via_dependency"])
            downstream = garage_view["layers"]["guidance_price_layer"]
            self.assertEqual(downstream["effective_mode"], "BASELINE_FALLBACK")
            self.assertTrue(downstream["sealed_via_dependency"])

            # A garage never tripped reads back as fully experiment-live.
            healthy_view = pipe.readback_layer_strategies("garage_east_2")["garages"]["garage_east_2"]
            self.assertEqual(healthy_view["breaker_state"], "CLOSED")
            self.assertTrue(
                all(layer["effective_mode"] == "EXPERIMENT_LIVE" for layer in healthy_view["layers"].values())
            )

    def test_policy_index_helpers_cover_all_scheduled_variants(self) -> None:
        """Registry index helpers expose variant->layer and layer dependency edges."""
        pipe_policy = ParkingAbPipeline.__new__(ParkingAbPipeline)
        from parking_ab_arbiter.pipeline import load_json_file, default_project_root

        policy = load_json_file(default_project_root() / "configs/parking_ab_policy.json")
        variant_index = build_variant_layer_index(policy)
        self.assertEqual(variant_index["price_congestion_nudge"], "guidance_price_layer")
        self.assertEqual(variant_index["ev_fastcharge_reserve"], "ev_bay_priority_layer")
        dependency_index = extract_layer_dependency_index(policy)
        self.assertEqual(dependency_index["guidance_price_layer"], ("lot_ranking_layer",))
        self.assertEqual(dependency_index["lot_ranking_layer"], ())


if __name__ == "__main__":
    unittest.main()
