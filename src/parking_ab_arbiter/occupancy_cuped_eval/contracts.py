"""Data contracts for Welford-stabilized CUPED parking experiment evaluation."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CupedObservationRecord:
    """Single pre-period or post-period parking outcome record with pre-covariate."""

    record_id: str
    driver_id: str
    variant_id: str
    period: str  # "pre" or "post"
    ts: int
    pre_covariate_ms: float
    outcome_dwell_ms: float
    converted: bool = False


@dataclass(frozen=True)
class CupedBaselineParams:
    """Frozen pre-period CUPED theta and covariate mean."""

    edition_id: str
    config_hash: str
    layer_id: str
    experiment_start_ts: int
    theta: float
    pre_mean_x: float
    pre_var_x: float
    pre_cov_xy: float
    fitted_pre_count: int
    status_code: str


@dataclass(frozen=True)
class VariantCupedSummary:
    """Per-variant raw and CUPED-adjusted metric summary."""

    variant_id: str
    sample_count: int
    conversion_count: int
    conversion_rate: float
    raw_mean: float
    raw_variance: float
    cuped_mean: float
    cuped_variance: float
    variance_reduction_ratio: float
    bucket_status: str


@dataclass(frozen=True)
class CupedComparisonResult:
    """Control-vs-treatment CUPED lift evaluation with explicit degradation codes."""

    edition_id: str
    config_hash: str
    layer_id: str
    control_variant: str
    treatment_variant: str
    status_code: str
    theta_used: float
    pre_mean_x: float
    raw_lift: float
    cuped_lift: float
    raw_se: float
    cuped_se: float
    z_score: float
    cache_hit: bool
    control_summary: VariantCupedSummary
    treatment_summary: VariantCupedSummary
