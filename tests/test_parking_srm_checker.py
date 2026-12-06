"""Independent unit tests for parking_srm_checker."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal, getcontext

from parking_ab_arbiter.core import ParkingArbiterError
from parking_ab_arbiter.parking_srm_checker import (
    BucketObservation,
    ParkingSrmCheckerService,
)
from parking_ab_arbiter.parking_srm_checker.srm_chi2 import (
    chi2_survival_p_value,
    log_space_binomial_pmf,
    stable_logsumexp,
    stable_softmax,
)


class TestParkingSrmChecker(unittest.TestCase):
    """Tests for LogSumExp numerical stability and Chi-Square / Binomial SRM detection."""

    def test_logsumexp_and_softmax_extreme_logits_no_overflow(self) -> None:
        """Logits at +-800 trigger OverflowError in naive math.exp but remain <1e-9 accurate here."""
        with self.assertRaises(OverflowError):
            _ = sum(math.exp(v) for v in (800.0, 801.0))

        logits = (800.0, 801.0, -800.0)
        lse = stable_logsumexp(logits)
        probs = stable_softmax(logits)
        self.assertTrue(math.isfinite(lse))
        self.assertTrue(all(math.isfinite(p) for p in probs))

        # Verify against shifted Decimal oracle
        getcontext().prec = 50
        shifted = [Decimal(str(x)) - Decimal("801.0") for x in logits]
        exp_sum = sum(s.exp() for s in shifted)
        oracle_lse = float(Decimal("801.0") + exp_sum.ln())
        self.assertLess(abs(lse - oracle_lse), 1e-9)
        self.assertAlmostEqual(sum(probs), 1.0, places=12)
        self.assertAlmostEqual(probs[1] / probs[0], math.e, places=9)

    def test_srm_check_with_extreme_logits_balanced_and_skewed(self) -> None:
        """SRM evaluation with logit weights +-300 stays finite and flags real skew."""
        svc = ParkingSrmCheckerService(default_alpha=0.001)
        balanced_obs = [
            BucketObservation("ctrl", observed_count=502, expected_logit=300.0),
            BucketObservation("trt", observed_count=498, expected_logit=300.0),
        ]
        res_ok = svc.check_layer_srm("lot_ranking_layer", "ed-1", balanced_obs)
        self.assertFalse(res_ok.srm_detected)
        self.assertEqual(res_ok.status_code, "SRM_BALANCED_OK")
        self.assertGreater(res_ok.p_value, 0.8)

        skewed_obs = [
            BucketObservation("ctrl", observed_count=620, expected_logit=300.0),
            BucketObservation("trt", observed_count=380, expected_logit=300.0),
        ]
        res_bad = svc.check_layer_srm("lot_ranking_layer", "ed-1", skewed_obs)
        self.assertTrue(res_bad.srm_detected)
        self.assertEqual(res_bad.status_code, "SRM_ALERT_DETECTED")
        self.assertLess(res_bad.p_value, 1e-10)

    def test_chi2_survival_matches_closed_form_df2(self) -> None:
        """For df=2, Chi-Square survival Q(1, x/2) equals exp(-x/2) exactly."""
        for chi2_val in (0.5, 2.0, 6.0, 13.8155, 25.0):
            p_calc = chi2_survival_p_value(chi2_val, df=2)
            p_exact = math.exp(-chi2_val / 2.0)
            self.assertLess(abs(p_calc - p_exact), 1e-10)

    def test_log_space_binomial_exact_tail_large_n(self) -> None:
        """Binomial PMF and two-sided tail remain exact at N=1000 without factorial overflow."""
        svc = ParkingSrmCheckerService()
        pmf = log_space_binomial_pmf(500, 1000, 0.5)
        self.assertGreater(pmf, 0.025)
        self.assertLess(pmf, 0.026)
        p_tail = svc.exact_binomial_tail_two_sided(560, 1000, 0.5)
        self.assertLess(p_tail, 0.0002)

    def test_zero_traffic_observations_safe_status(self) -> None:
        """Zero observed traffic returns ZERO_TRAFFIC_OBSERVATIONS without ZeroDivisionError."""
        svc = ParkingSrmCheckerService()
        obs = [
            BucketObservation("ctrl", observed_count=0, expected_weight=0.5),
            BucketObservation("trt", observed_count=0, expected_weight=0.5),
        ]
        res = svc.check_layer_srm("lot_ranking_layer", "ed-1", obs)
        self.assertEqual(res.status_code, "ZERO_TRAFFIC_OBSERVATIONS")
        self.assertFalse(res.srm_detected)
        self.assertEqual(res.p_value, 1.0)

    def test_negative_count_and_nonfinite_logit_rejected(self) -> None:
        """Negative counts and NaN/Inf logits raise explicit ParkingArbiterError codes."""
        svc = ParkingSrmCheckerService()
        with self.assertRaises(ParkingArbiterError) as ctx1:
            svc.check_layer_srm(
                "lot_ranking_layer",
                "ed-1",
                [
                    BucketObservation("a", -1, expected_weight=0.5),
                    BucketObservation("b", 10, expected_weight=0.5),
                ],
            )
        self.assertEqual(ctx1.exception.code, "NEGATIVE_OBSERVED_COUNT")

        with self.assertRaises(ParkingArbiterError) as ctx2:
            svc.normalize_logits([float("nan"), 1.0])
        self.assertEqual(ctx2.exception.code, "NON_FINITE_LOGIT")


if __name__ == "__main__":
    unittest.main()
