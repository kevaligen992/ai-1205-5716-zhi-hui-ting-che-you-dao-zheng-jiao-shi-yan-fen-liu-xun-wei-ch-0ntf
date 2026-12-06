"""Welford bivariate online reduction and anti-leakage CUPED estimator."""

from __future__ import annotations

import math

from parking_ab_arbiter.core import ParkingArbiterError

from .contracts import (
    CupedBaselineParams,
    CupedComparisonResult,
    CupedObservationRecord,
    VariantCupedSummary,
)


class WelfordBivariateAccumulator:
    """Single-pass Welford mean, variance, and covariance estimator."""

    def __init__(self) -> None:
        self.count = 0
        self.mean_x = 0.0
        self.mean_y = 0.0
        self.m2_x = 0.0
        self.m2_y = 0.0
        self.c_xy = 0.0

    def update(self, x: float, y: float) -> None:
        """Accumulate one (x, y) sample using centered online deltas."""
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ParkingArbiterError(
                "NON_FINITE_CUPED_VALUE",
                f"CUPED values must be finite, got x={x}, y={y}.",
            )
        self.count += 1
        dx = x - self.mean_x
        dy = y - self.mean_y
        self.mean_x += dx / self.count
        self.mean_y += dy / self.count
        dx2 = x - self.mean_x
        dy2 = y - self.mean_y
        self.m2_x += dx * dx2
        self.m2_y += dy * dy2
        self.c_xy += dx * dy2

    def finalize(self) -> tuple[float, float, float, float, float]:
        """Return (mean_x, mean_y, var_x, var_y, cov_xy) using sample (n-1) denominator."""
        if self.count == 0:
            return 0.0, 0.0, 0.0, 0.0, 0.0
        if self.count == 1:
            return self.mean_x, self.mean_y, 0.0, 0.0, 0.0
        denom = self.count - 1
        var_x = max(0.0, self.m2_x / denom)
        var_y = max(0.0, self.m2_y / denom)
        cov_xy = self.c_xy / denom
        return self.mean_x, self.mean_y, var_x, var_y, cov_xy


def fit_pre_period_cuped_params(
    records: list[CupedObservationRecord],
    edition_id: str,
    config_hash: str,
    layer_id: str,
    experiment_start_ts: int,
    min_pre_samples: int = 4,
    variance_eps: float = 1e-9,
) -> CupedBaselineParams:
    """Fit CUPED theta strictly on pre-period records before experiment_start_ts."""
    acc = WelfordBivariateAccumulator()
    for rec in records:
        if rec.period != "pre" or rec.ts >= experiment_start_ts:
            continue
        acc.update(rec.pre_covariate_ms, rec.outcome_dwell_ms)

    mean_x, _, var_x, _, cov_xy = acc.finalize()
    if acc.count < min_pre_samples:
        return CupedBaselineParams(
            edition_id=edition_id,
            config_hash=config_hash,
            layer_id=layer_id,
            experiment_start_ts=experiment_start_ts,
            theta=0.0,
            pre_mean_x=mean_x,
            pre_var_x=var_x,
            pre_cov_xy=cov_xy,
            fitted_pre_count=acc.count,
            status_code="INSUFFICIENT_PRE_PERIOD_SAMPLES",
        )
    if var_x <= variance_eps:
        return CupedBaselineParams(
            edition_id=edition_id,
            config_hash=config_hash,
            layer_id=layer_id,
            experiment_start_ts=experiment_start_ts,
            theta=0.0,
            pre_mean_x=mean_x,
            pre_var_x=0.0,
            pre_cov_xy=0.0,
            fitted_pre_count=acc.count,
            status_code="ZERO_VARIANCE_UNADJUSTED",
        )
    theta = cov_xy / var_x
    return CupedBaselineParams(
        edition_id=edition_id,
        config_hash=config_hash,
        layer_id=layer_id,
        experiment_start_ts=experiment_start_ts,
        theta=theta,
        pre_mean_x=mean_x,
        pre_var_x=var_x,
        pre_cov_xy=cov_xy,
        fitted_pre_count=acc.count,
        status_code="CUPED_THETA_FITTED",
    )


def summarize_variant_cuped(
    variant_id: str,
    records: list[CupedObservationRecord],
    params: CupedBaselineParams,
) -> VariantCupedSummary:
    """Compute raw and CUPED-adjusted Welford statistics for one post-period variant."""
    if not records:
        return VariantCupedSummary(
            variant_id=variant_id,
            sample_count=0,
            conversion_count=0,
            conversion_rate=0.0,
            raw_mean=0.0,
            raw_variance=0.0,
            cuped_mean=0.0,
            cuped_variance=0.0,
            variance_reduction_ratio=0.0,
            bucket_status="EMPTY_BUCKET",
        )

    acc = WelfordBivariateAccumulator()
    conversions = 0
    for rec in records:
        y_adj = rec.outcome_dwell_ms - params.theta * (rec.pre_covariate_ms - params.pre_mean_x)
        acc.update(rec.outcome_dwell_ms, y_adj)
        if rec.converted:
            conversions += 1

    raw_mean, cuped_mean, raw_var, cuped_var, _ = acc.finalize()
    conv_rate = conversions / acc.count
    if raw_var > 1e-12:
        vr_ratio = (raw_var - cuped_var) / raw_var
    else:
        vr_ratio = 0.0

    if conversions == 0:
        bucket_status = "ZERO_CONVERSION_BUCKET"
    elif params.theta == 0.0:
        bucket_status = "UNADJUSTED_BASELINE_MODE"
    else:
        bucket_status = "CUPED_ADJUSTED_OK"

    return VariantCupedSummary(
        variant_id=variant_id,
        sample_count=acc.count,
        conversion_count=conversions,
        conversion_rate=conv_rate,
        raw_mean=raw_mean,
        raw_variance=raw_var,
        cuped_mean=cuped_mean,
        cuped_variance=cuped_var,
        variance_reduction_ratio=vr_ratio,
        bucket_status=bucket_status,
    )


def compare_variants_cuped(
    records: list[CupedObservationRecord],
    params: CupedBaselineParams,
    control_variant: str,
    treatment_variant: str,
    cache_hit: bool,
    variance_eps: float = 1e-9,
) -> CupedComparisonResult:
    """Compare treatment vs control post-period records using frozen pre-period params."""
    post_ctrl = [
        r for r in records
        if r.period == "post"
        and r.ts >= params.experiment_start_ts
        and r.variant_id == control_variant
    ]
    post_trt = [
        r for r in records
        if r.period == "post"
        and r.ts >= params.experiment_start_ts
        and r.variant_id == treatment_variant
    ]

    ctrl_sum = summarize_variant_cuped(control_variant, post_ctrl, params)
    trt_sum = summarize_variant_cuped(treatment_variant, post_trt, params)

    if ctrl_sum.sample_count == 0 or trt_sum.sample_count == 0:
        return CupedComparisonResult(
            edition_id=params.edition_id,
            config_hash=params.config_hash,
            layer_id=params.layer_id,
            control_variant=control_variant,
            treatment_variant=treatment_variant,
            status_code="EMPTY_CONTROL_OR_TREATMENT",
            theta_used=params.theta,
            pre_mean_x=params.pre_mean_x,
            raw_lift=0.0,
            cuped_lift=0.0,
            raw_se=0.0,
            cuped_se=0.0,
            z_score=0.0,
            cache_hit=cache_hit,
            control_summary=ctrl_sum,
            treatment_summary=trt_sum,
        )

    raw_lift = trt_sum.raw_mean - ctrl_sum.raw_mean
    cuped_lift = trt_sum.cuped_mean - ctrl_sum.cuped_mean
    raw_se = math.sqrt(
        (ctrl_sum.raw_variance / ctrl_sum.sample_count)
        + (trt_sum.raw_variance / trt_sum.sample_count)
        + variance_eps
    )
    cuped_se = math.sqrt(
        (ctrl_sum.cuped_variance / ctrl_sum.sample_count)
        + (trt_sum.cuped_variance / trt_sum.sample_count)
        + variance_eps
    )
    z_score = cuped_lift / cuped_se if cuped_se > 0.0 else 0.0

    if ctrl_sum.conversion_count == 0 and trt_sum.conversion_count == 0:
        status_code = "ZERO_CONVERSION_BUCKET"
    elif params.status_code != "CUPED_THETA_FITTED":
        status_code = params.status_code
    else:
        status_code = "CUPED_VARIANCE_REDUCED"

    return CupedComparisonResult(
        edition_id=params.edition_id,
        config_hash=params.config_hash,
        layer_id=params.layer_id,
        control_variant=control_variant,
        treatment_variant=treatment_variant,
        status_code=status_code,
        theta_used=params.theta,
        pre_mean_x=params.pre_mean_x,
        raw_lift=raw_lift,
        cuped_lift=cuped_lift,
        raw_se=raw_se,
        cuped_se=cuped_se,
        z_score=z_score,
        cache_hit=cache_hit,
        control_summary=ctrl_sum,
        treatment_summary=trt_sum,
    )
