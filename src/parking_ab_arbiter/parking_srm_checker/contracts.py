"""Data contracts for Sample Ratio Mismatch (SRM) statistical diagnostics."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BucketObservation:
    """Observed traffic count and expected allocation weight or log-odds for one variant."""

    variant_id: str
    observed_count: int
    expected_weight: float | None = None
    expected_logit: float | None = None


@dataclass(frozen=True)
class VariantSrmDetail:
    """Per-variant expected count, residual, and Pearson contribution."""

    variant_id: str
    observed_count: int
    expected_count: float
    expected_share: float
    observed_share: float
    standardized_residual: float


@dataclass(frozen=True)
class SrmAuditReport:
    """Aggregated SRM test outcome with Pearson Chi-Square and G-test p-values."""

    layer_id: str
    edition_id: str
    total_observed: int
    degrees_of_freedom: int
    chi2_statistic: float
    g_statistic: float
    p_value: float
    alpha: float
    srm_detected: bool
    status_code: str
    details: tuple[VariantSrmDetail, ...]
    max_abs_residual: float
