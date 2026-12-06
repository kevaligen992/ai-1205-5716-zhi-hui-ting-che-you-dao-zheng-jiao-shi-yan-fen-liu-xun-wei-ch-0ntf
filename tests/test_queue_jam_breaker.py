"""Independent unit tests for queue_jam_breaker."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal

from parking_ab_arbiter.core import ParkingArbiterError
from parking_ab_arbiter.queue_jam_breaker import (
    BreakerThresholds,
    GateTelemetryEvent,
    QueueJamBreakerService,
)
from parking_ab_arbiter.queue_jam_breaker.jam_breaker import WelfordDwellAccumulator


class TestQueueJamBreaker(unittest.TestCase):
    """Tests for Welford queue latency variance and hysteresis circuit breaking."""

    def test_welford_high_offset_queue_dwell_precision(self) -> None:
        """High-offset dwell series 1e5 + delta matches Decimal oracle where naive E[x^2]-E[x]^2 drifts."""
        values = [100000.0 + 0.001 * i for i in range(1, 21)]
        acc = WelfordDwellAccumulator()
        for val in values:
            acc.update(val, timed_out=False)
        stats = acc.finalize("garage_test", BreakerThresholds())

        dec_vals = [Decimal(str(v)) for v in values]
        dec_mean = sum(dec_vals) / Decimal(len(dec_vals))
        dec_var = sum((v - dec_mean) ** 2 for v in dec_vals) / Decimal(len(dec_vals) - 1)
        self.assertLess(abs(stats.variance_dwell_ms2 - float(dec_var)), 1e-10)
        self.assertTrue(math.isfinite(stats.std_dwell_ms))
        self.assertGreater(stats.variance_dwell_ms2, 0.0)

    def test_constant_dwell_zero_variance_safe_sqrt_eps(self) -> None:
        """Constant dwell series yields variance=0 and finite std_dwell_ms via sqrt(var + eps)."""
        acc = WelfordDwellAccumulator()
        for _ in range(10):
            acc.update(5000.0, timed_out=False)
        stats = acc.finalize("garage_const", BreakerThresholds(variance_eps=1e-9))
        self.assertEqual(stats.variance_dwell_ms2, 0.0)
        self.assertTrue(math.isfinite(stats.std_dwell_ms))
        self.assertGreater(stats.std_dwell_ms, 0.0)

    def test_queue_timeout_surge_trips_breaker_and_emits_invalidation(self) -> None:
        """Timeout surge >= 0.18 trips garage to OPEN and emits cross-module invalidation directive."""
        svc = QueueJamBreakerService(BreakerThresholds(min_observations=5, timeout_rate_trip=0.2))
        events = [
            GateTelemetryEvent("garage_b", 1000 + i, 9500.0, timed_out=(i < 3), active_variant="rank_v3")
            for i in range(6)
        ]
        res = svc.evaluate_telemetry(events, edition_id="ed-1", config_hash="h1", forced_baseline="baseline_nearest_bay")
        self.assertEqual(res.state, "OPEN")
        self.assertEqual(res.status_code, "BREAKER_TRIPPED_FALLBACK")
        self.assertEqual(res.tripped_garages, ("garage_b",))
        self.assertIsNotNone(res.invalidation_directive)
        self.assertEqual(
            res.invalidation_directive.invalidation_targets,
            ("lot_layer_router", "driver_salt_bucketer", "occupancy_cuped_eval"),
        )

    def test_hysteresis_cooldown_prevents_premature_recovery(self) -> None:
        """During cooldown window, healthy telemetry keeps garage OPEN; recovery occurs after cooldown."""
        svc = QueueJamBreakerService(
            BreakerThresholds(
                min_observations=4,
                timeout_rate_trip=0.25,
                timeout_rate_recover=0.05,
                cooldown_seconds=300,
            )
        )
        trip_events = [
            GateTelemetryEvent("garage_c", 1000 + i, 9000.0, timed_out=(i < 2), active_variant="trt")
            for i in range(4)
        ]
        res_trip = svc.evaluate_telemetry(trip_events, "ed-1", "h1", now_ts=1000)
        self.assertEqual(res_trip.state, "OPEN")

        # Healthy events inside cooldown (t=1100 < 1000+300) must stay OPEN
        healthy_early = [
            GateTelemetryEvent("garage_c", 1100 + i, 4000.0, timed_out=False, active_variant="baseline_nearest_bay")
            for i in range(4)
        ]
        res_hold = svc.evaluate_telemetry(healthy_early, "ed-1", "h2", now_ts=1100)
        self.assertEqual(res_hold.state, "OPEN")
        self.assertEqual(res_hold.status_code, "BREAKER_REMAINS_OPEN")

        # Healthy events after cooldown (t=1350 >= 1000+300) recover to CLOSED
        res_rec = svc.evaluate_telemetry(healthy_early, "ed-1", "h2", now_ts=1350)
        self.assertEqual(res_rec.state, "CLOSED")
        self.assertEqual(res_rec.status_code, "BREAKER_RECOVERED_CLOSED")
        self.assertEqual(res_rec.recovered_garages, ("garage_c",))
        self.assertIsNotNone(res_rec.invalidation_directive)

    def test_min_observations_gate_blocks_noisy_single_timeout(self) -> None:
        """Small sample bursts below min_observations do not trip the circuit breaker."""
        svc = QueueJamBreakerService(BreakerThresholds(min_observations=8))
        small_burst = [
            GateTelemetryEvent("garage_d", 1000 + i, 12000.0, timed_out=True, active_variant="trt")
            for i in range(3)
        ]
        res = svc.evaluate_telemetry(small_burst, "ed-1", "h1")
        self.assertEqual(res.state, "CLOSED")
        self.assertEqual(res.tripped_garages, ())

    def test_negative_dwell_rejected(self) -> None:
        """Negative dwell latency raises explicit INVALID_DWELL_MS error."""
        svc = QueueJamBreakerService()
        with self.assertRaises(ParkingArbiterError) as ctx:
            svc.evaluate_telemetry(
                [GateTelemetryEvent("garage_e", 1000, -5.0, False, "ctrl")],
                "ed-1",
                "h1",
            )
        self.assertEqual(ctx.exception.code, "INVALID_DWELL_MS")


if __name__ == "__main__":
    unittest.main()
