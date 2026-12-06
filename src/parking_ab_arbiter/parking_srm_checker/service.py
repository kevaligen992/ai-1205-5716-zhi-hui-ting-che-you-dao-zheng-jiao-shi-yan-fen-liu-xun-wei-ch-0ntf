"""Public facade service for parking A/B Sample Ratio Mismatch (SRM) checks."""

from __future__ import annotations

from .contracts import BucketObservation, SrmAuditReport
from .srm_chi2 import (
    evaluate_srm_chi2,
    log_space_binomial_pmf,
    stable_logsumexp,
    stable_softmax,
)


class ParkingSrmCheckerService:
    """Evaluates observed traffic distribution against scheduled layer weights or logits."""

    def __init__(self, default_alpha: float = 0.001, min_expected_count: float = 5.0) -> None:
        self.default_alpha = default_alpha
        self.min_expected_count = min_expected_count

    def check_layer_srm(
        self,
        layer_id: str,
        edition_id: str,
        observations: list[BucketObservation],
        alpha: float | None = None,
    ) -> SrmAuditReport:
        """Run Pearson Chi-Square and G-test SRM audit on observed variant counts."""
        return evaluate_srm_chi2(
            layer_id=layer_id,
            edition_id=edition_id,
            observations=observations,
            alpha=self.default_alpha if alpha is None else alpha,
            min_expected_count=self.min_expected_count,
        )

    def normalize_logits(self, logits: list[float] | tuple[float, ...]) -> tuple[float, ...]:
        """Convert extreme variant log-odds into stable allocation probabilities."""
        return stable_softmax(logits)

    def compute_logsumexp(self, values: list[float] | tuple[float, ...]) -> float:
        """Expose LogSumExp helper for log-likelihood normalization checks."""
        return stable_logsumexp(values)

    def exact_binomial_tail_two_sided(self, observed_k: int, total_n: int, p: float) -> float:
        """Compute exact two-sided binomial p-value in log space for small-N 2-arm audits."""
        if total_n <= 0:
            return 1.0
        obs_prob = log_space_binomial_pmf(observed_k, total_n, p)
        tail = 0.0
        for k in range(total_n + 1):
            pk = log_space_binomial_pmf(k, total_n, p)
            if pk <= obs_prob * (1.0 + 1e-12):
                tail += pk
        return min(1.0, tail)
