"""Independent unit tests for occupancy_cuped_eval."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal

from parking_ab_arbiter.occupancy_cuped_eval import (
    CupedObservationRecord,
    OccupancyCupedEvalService,
)
from parking_ab_arbiter.occupancy_cuped_eval.cuped_evaluator import WelfordBivariateAccumulator


class TestOccupancyCupedEval(unittest.TestCase):
    """Tests for Welford CUPED stability, anti-leakage invariant, and empty/zero-conversion safety."""

    def _sample_records(self) -> list[CupedObservationRecord]:
        return [
            CupedObservationRecord("p1", "d1", "ctrl", "pre", 900, 100001.0, 100000.8, True),
            CupedObservationRecord("p2", "d2", "ctrl", "pre", 910, 100002.0, 100001.7, True),
            CupedObservationRecord("p3", "d3", "trt", "pre", 920, 100003.0, 100002.6, True),
            CupedObservationRecord("p4", "d4", "trt", "pre", 930, 100004.0, 100003.5, True),
            CupedObservationRecord("q1", "d1", "ctrl", "post", 1100, 100001.0, 100001.1, True),
            CupedObservationRecord("q2", "d2", "ctrl", "post", 1110, 100002.0, 100002.1, True),
            CupedObservationRecord("q3", "d5", "ctrl", "post", 1120, 100003.0, 100003.1, False),
            CupedObservationRecord("q4", "d3", "trt", "post", 1130, 100003.0, 100002.2, True),
            CupedObservationRecord("q5", "d4", "trt", "post", 1140, 100004.0, 100003.2, True),
            CupedObservationRecord("q6", "d6", "trt", "post", 1150, 100002.0, 100001.3, True),
        ]

    def test_welford_bivariate_high_offset_vs_decimal_oracle(self) -> None:
        """High-offset 1e6 + delta metrics avoid catastrophic cancellation and match Decimal oracle."""
        pairs = [(1000000.0 + 0.01 * i, 1000000.0 + 0.008 * i + (0.002 if i % 2 else 0.0)) for i in range(1, 31)]
        # Demonstrate naive E[x^2] - E[x]^2 loses precision compared to Welford
        n = len(pairs)
        naive_mean_x = sum(x for x, _ in pairs) / n
        naive_ex2 = sum(x * x for x, _ in pairs) / n
        naive_var = naive_ex2 - naive_mean_x * naive_mean_x

        acc = WelfordBivariateAccumulator()
        for x, y in pairs:
            acc.update(x, y)
        mx, _, vx, vy, cxy = acc.finalize()

        dec_x = [Decimal(str(x)) for x, _ in pairs]
        dec_y = [Decimal(str(y)) for _, y in pairs]
        d_mx = sum(dec_x) / Decimal(n)
        d_my = sum(dec_y) / Decimal(n)
        d_vx = sum((x - d_mx) ** 2 for x in dec_x) / Decimal(n - 1)
        d_cxy = sum((x - d_mx) * (y - d_my) for x, y in zip(dec_x, dec_y)) / Decimal(n - 1)

        self.assertLess(abs(mx - float(d_mx)), 1e-9)
        self.assertLess(abs(vx - float(d_vx)), 1e-9)
        self.assertLess(abs(cxy - float(d_cxy)), 1e-9)
        self.assertGreater(vy, 0.0)
        self.assertGreater(abs(naive_var - float(d_vx)), abs(vx - float(d_vx)))

    def test_cuped_no_post_treatment_or_future_leakage(self) -> None:
        """Mutating post-period or future-timestamp records never alters fitted pre-period theta."""
        svc = OccupancyCupedEvalService(min_pre_samples=4)
        base_records = self._sample_records()
        params_clean, _ = svc.fit_or_get_baseline(
            base_records, edition_id="ed-1", config_hash="h1", layer_id="lot_ranking_layer", experiment_start_ts=1000
        )

        # Mutate post-period outcomes dramatically and inject a mislabeled future record (ts=1050, period="pre")
        mutated = [
            (
                CupedObservationRecord(r.record_id, r.driver_id, r.variant_id, r.period, r.ts, r.pre_covariate_ms + 999.0, r.outcome_dwell_ms - 500.0, r.converted)
                if r.period == "post"
                else r
            )
            for r in base_records
        ]
        mutated.append(
            CupedObservationRecord("leak-probe", "d99", "trt", "pre", 1050, 500000.0, 10.0, True)
        )
        svc_other = OccupancyCupedEvalService(min_pre_samples=4)
        params_mutated, _ = svc_other.fit_or_get_baseline(
            mutated, edition_id="ed-1", config_hash="h1", layer_id="lot_ranking_layer", experiment_start_ts=1000
        )
        self.assertEqual(params_clean.theta, params_mutated.theta)
        self.assertEqual(params_clean.pre_mean_x, params_mutated.pre_mean_x)
        self.assertEqual(params_clean.fitted_pre_count, 4)

    def test_cuped_reduces_variance_on_correlated_pre_period(self) -> None:
        """CUPED adjustment lowers variance and SE relative to unadjusted outcome."""
        svc = OccupancyCupedEvalService(min_pre_samples=4)
        res = svc.evaluate_lift(
            records=self._sample_records(),
            edition_id="ed-1",
            config_hash="h1",
            layer_id="lot_ranking_layer",
            experiment_start_ts=1000,
            control_variant="ctrl",
            treatment_variant="trt",
        )
        self.assertEqual(res.status_code, "CUPED_VARIANCE_REDUCED")
        self.assertGreater(res.theta_used, 0.8)
        self.assertLess(res.cuped_se, res.raw_se)
        self.assertGreater(res.control_summary.variance_reduction_ratio, 0.5)

    def test_empty_bucket_returns_explicit_status_without_zero_division(self) -> None:
        """Empty treatment or control post-period bucket returns EMPTY_CONTROL_OR_TREATMENT."""
        svc = OccupancyCupedEvalService(min_pre_samples=4)
        ctrl_only = [r for r in self._sample_records() if not (r.period == "post" and r.variant_id == "trt")]
        res = svc.evaluate_lift(
            records=ctrl_only,
            edition_id="ed-1",
            config_hash="h1",
            layer_id="lot_ranking_layer",
            experiment_start_ts=1000,
            control_variant="ctrl",
            treatment_variant="trt",
        )
        self.assertEqual(res.status_code, "EMPTY_CONTROL_OR_TREATMENT")
        self.assertEqual(res.treatment_summary.bucket_status, "EMPTY_BUCKET")
        self.assertEqual(res.cuped_lift, 0.0)

    def test_zero_conversion_and_constant_covariate_safe_degradation(self) -> None:
        """ & Zero conversions and zero pre-variance degrade cleanly without NaN."""
        svc = OccupancyCupedEvalService(min_pre_samples=4)
        zero_conv = [
            CupedObservationRecord(f"pre-{i}", f"d{i}", "ctrl" if i < 2 else "trt", "pre", 900 + i, 100000.0, 100000.0, False)
            for i in range(4)
        ] + [
            CupedObservationRecord(f"post-{i}", f"d{i}", "ctrl" if i < 2 else "trt", "post", 1100 + i, 100000.0, 100000.0, False)
            for i in range(4)
        ]
        res = svc.evaluate_lift(
            records=zero_conv,
            edition_id="ed-1",
            config_hash="h1",
            layer_id="lot_ranking_layer",
            experiment_start_ts=1000,
            control_variant="ctrl",
            treatment_variant="trt",
        )
        self.assertEqual(res.status_code, "ZERO_CONVERSION_BUCKET")
        self.assertEqual(res.theta_used, 0.0)
        self.assertTrue(math.isfinite(res.z_score))
        self.assertEqual(res.control_summary.conversion_rate, 0.0)

    def test_insufficient_pre_samples_falls_back_unadjusted(self) -> None:
        """Fewer pre-period samples than min_pre_samples sets theta=0 and reports status."""
        svc = OccupancyCupedEvalService(min_pre_samples=4)
        records = [r for r in self._sample_records() if r.period == "post"]
        res = svc.evaluate_lift(
            records=records,
            edition_id="ed-1",
            config_hash="h1",
            layer_id="lot_ranking_layer",
            experiment_start_ts=1000,
            control_variant="ctrl",
            treatment_variant="trt",
        )
        self.assertEqual(res.status_code, "INSUFFICIENT_PRE_PERIOD_SAMPLES")
        self.assertEqual(res.theta_used, 0.0)

    def test_cuped_baseline_cache_invalidation_on_edition_change(self) -> None:
        """Changing (edition_id, config_hash) evicts cached pre-period CUPED baselines."""
        svc = OccupancyCupedEvalService(min_pre_samples=4)
        recs = self._sample_records()
        r1 = svc.evaluate_lift(recs, "ed-1", "h1", "lot_ranking_layer", 1000, "ctrl", "trt")
        self.assertFalse(r1.cache_hit)
        r2 = svc.evaluate_lift(recs, "ed-1", "h1", "lot_ranking_layer", 1000, "ctrl", "trt")
        self.assertTrue(r2.cache_hit)

        evicted = svc.invalidate_cache("ed-2", "h2", "breaker_trip")
        self.assertEqual(evicted, 1)
        self.assertEqual(svc.cache_size(), 0)
        r3 = svc.evaluate_lift(recs, "ed-2", "h2", "lot_ranking_layer", 1000, "ctrl", "trt")
        self.assertFalse(r3.cache_hit)


if __name__ == "__main__":
    unittest.main()
