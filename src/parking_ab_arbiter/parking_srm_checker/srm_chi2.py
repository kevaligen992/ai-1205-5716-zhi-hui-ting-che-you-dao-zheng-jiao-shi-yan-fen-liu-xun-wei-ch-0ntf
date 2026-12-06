"""Numerically stable LogSumExp, chi-square upper incomplete gamma, and SRM statistics."""

from __future__ import annotations

import math

from parking_ab_arbiter.core import ParkingArbiterError

from .contracts import BucketObservation, SrmAuditReport, VariantSrmDetail


def stable_logsumexp(values: list[float] | tuple[float, ...]) -> float:
    """Compute log(sum(exp(x))) via max-shift to prevent ±500 overflow/underflow."""
    if not values:
        raise ParkingArbiterError("EMPTY_LOGITS", "Cannot compute logsumexp on empty sequence.")
    for val in values:
        if not math.isfinite(val):
            raise ParkingArbiterError("NON_FINITE_LOGIT", f"Non-finite logit value: {val}")
    max_val = max(values)
    shifted_sum = math.fsum(math.exp(val - max_val) for val in values)
    return max_val + math.log(shifted_sum)


def stable_softmax(logits: list[float] | tuple[float, ...]) -> tuple[float, ...]:
    """Compute numerically stable softmax probabilities via logsumexp subtraction."""
    lse = stable_logsumexp(logits)
    probs = [math.exp(val - lse) for val in logits]
    total = math.fsum(probs)
    if total <= 0.0 or not math.isfinite(total):
        raise ParkingArbiterError("SOFTMAX_DEGENERATE", "Softmax normalization produced non-finite sum.")
    return tuple(p / total for p in probs)


def regularized_gamma_q(a: float, x: float) -> float:
    """Compute upper incomplete gamma Q(a, x) = 1 - P(a, x) in pure stdlib math."""
    if a <= 0.0 or x < 0.0:
        raise ParkingArbiterError("INVALID_GAMMA_ARGS", f"Invalid gamma args a={a}, x={x}")
    if x == 0.0:
        return 1.0
    if x < a + 1.0:
        # Series expansion for P(a, x)
        ap = a
        term = 1.0 / a
        total = term
        for _ in range(500):
            ap += 1.0
            term *= x / ap
            total += term
            if abs(term) <= abs(total) * 1e-14:
                break
        log_pref = -x + a * math.log(x) - math.lgamma(a)
        p_val = total * math.exp(log_pref) if log_pref > -745.0 else 0.0
        return max(0.0, min(1.0, 1.0 - p_val))

    # Modified Lentz continued fraction for Q(a, x)
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for idx in range(1, 500):
        an = -idx * (idx - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= 1e-14:
            break
    log_pref = -x + a * math.log(x) - math.lgamma(a)
    if log_pref <= -745.0:
        return 0.0
    return max(0.0, min(1.0, math.exp(log_pref) * h))


def chi2_survival_p_value(chi2_stat: float, df: int) -> float:
    """Compute survival p-value P(Chi2_df >= chi2_stat)."""
    if df <= 0:
        return 1.0
    if chi2_stat <= 0.0:
        return 1.0
    return regularized_gamma_q(df / 2.0, chi2_stat / 2.0)


def log_space_binomial_pmf(k: int, n: int, p: float) -> float:
    """Evaluate Binomial(k; n, p) safely in log space without factorial overflow."""
    if p <= 0.0:
        return 1.0 if k == 0 else 0.0
    if p >= 1.0:
        return 1.0 if k == n else 0.0
    log_coeff = math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
    log_prob = log_coeff + k * math.log(p) + (n - k) * math.log1p(-p)
    return math.exp(log_prob) if log_prob > -745.0 else 0.0


def resolve_expected_shares(observations: list[BucketObservation]) -> tuple[float, ...]:
    """Normalize expected allocation shares from either explicit weights or extreme logits."""
    if not observations:
        raise ParkingArbiterError("EMPTY_SRM_BUCKETS", "At least two variants required for SRM check.")
    has_logits = any(obs.expected_logit is not None for obs in observations)
    if has_logits:
        logits = [
            float(obs.expected_logit if obs.expected_logit is not None else 0.0)
            for obs in observations
        ]
        return stable_softmax(logits)
    weights = [
        float(obs.expected_weight if obs.expected_weight is not None else 1.0)
        for obs in observations
    ]
    if any(not math.isfinite(w) or w <= 0.0 for w in weights):
        raise ParkingArbiterError(
            "INVALID_EXPECTED_WEIGHT",
            "All expected variant weights must be finite and positive.",
        )
    weight_sum = math.fsum(weights)
    return tuple(w / weight_sum for w in weights)


def evaluate_srm_chi2(
    layer_id: str,
    edition_id: str,
    observations: list[BucketObservation],
    alpha: float = 0.001,
    min_expected_count: float = 5.0,
) -> SrmAuditReport:
    """Compute Pearson Chi-Square, G-test, and standardized residuals for SRM detection."""
    if len(observations) < 2:
        return SrmAuditReport(
            layer_id=layer_id,
            edition_id=edition_id,
            total_observed=sum(o.observed_count for o in observations),
            degrees_of_freedom=0,
            chi2_statistic=0.0,
            g_statistic=0.0,
            p_value=1.0,
            alpha=alpha,
            srm_detected=False,
            status_code="SINGLE_VARIANT_BYPASS",
            details=(),
            max_abs_residual=0.0,
        )

    for obs in observations:
        if obs.observed_count < 0:
            raise ParkingArbiterError(
                "NEGATIVE_OBSERVED_COUNT",
                f"Variant '{obs.variant_id}' observed_count cannot be negative.",
            )

    shares = resolve_expected_shares(observations)
    total_obs = sum(obs.observed_count for obs in observations)
    if total_obs == 0:
        return SrmAuditReport(
            layer_id=layer_id,
            edition_id=edition_id,
            total_observed=0,
            degrees_of_freedom=len(observations) - 1,
            chi2_statistic=0.0,
            g_statistic=0.0,
            p_value=1.0,
            alpha=alpha,
            srm_detected=False,
            status_code="ZERO_TRAFFIC_OBSERVATIONS",
            details=(),
            max_abs_residual=0.0,
        )

    chi2_terms: list[float] = []
    g_terms: list[float] = []
    details: list[VariantSrmDetail] = []
    low_expected = False

    for obs, share in zip(observations, shares):
        expected = total_obs * share
        if expected < min_expected_count:
            low_expected = True
        if expected <= 0.0:
            raise ParkingArbiterError(
                "ZERO_EXPECTED_COUNT",
                f"Expected traffic share underflowed to 0 for variant '{obs.variant_id}'.",
            )
        diff = obs.observed_count - expected
        chi2_terms.append((diff * diff) / expected)
        if obs.observed_count > 0:
            g_terms.append(2.0 * obs.observed_count * math.log(obs.observed_count / expected))
        std_res = diff / math.sqrt(expected * max(1e-12, 1.0 - share))
        details.append(
            VariantSrmDetail(
                variant_id=obs.variant_id,
                observed_count=obs.observed_count,
                expected_count=expected,
                expected_share=share,
                observed_share=obs.observed_count / total_obs,
                standardized_residual=std_res,
            )
        )

    chi2_stat = math.fsum(chi2_terms)
    g_stat = math.fsum(g_terms)
    df = len(observations) - 1
    p_value = chi2_survival_p_value(chi2_stat, df)
    srm_detected = p_value < alpha
    max_res = max(abs(d.standardized_residual) for d in details)

    if srm_detected:
        status = "SRM_ALERT_DETECTED"
    elif low_expected:
        status = "LOW_EXPECTED_SAMPLE_PASS"
    else:
        status = "SRM_BALANCED_OK"

    return SrmAuditReport(
        layer_id=layer_id,
        edition_id=edition_id,
        total_observed=total_obs,
        degrees_of_freedom=df,
        chi2_statistic=chi2_stat,
        g_statistic=g_stat,
        p_value=p_value,
        alpha=alpha,
        srm_detected=srm_detected,
        status_code=status,
        details=tuple(details),
        max_abs_residual=max_res,
    )
