"""Public facade service for CUPED parking metric evaluation and baseline caching."""

from __future__ import annotations

from .contracts import (
    CupedBaselineParams,
    CupedComparisonResult,
    CupedObservationRecord,
)
from .cuped_evaluator import compare_variants_cuped, fit_pre_period_cuped_params


class OccupancyCupedEvalService:
    """Evaluates parking experiment lift with Welford CUPED and edition-keyed baseline cache."""

    def __init__(self, min_pre_samples: int = 4, variance_eps: float = 1e-9) -> None:
        self.min_pre_samples = min_pre_samples
        self.variance_eps = variance_eps
        self._baseline_cache: dict[tuple[str, str, str, int], CupedBaselineParams] = {}
        self._active_edition_key: tuple[str, str] | None = None
        self.invalidation_events: list[dict[str, str]] = []

    def invalidate_cache(self, new_edition_id: str, new_config_hash: str, reason: str) -> int:
        """Evict cached pre-period CUPED parameters when edition/hash changes."""
        evicted = len(self._baseline_cache)
        self._baseline_cache.clear()
        self._active_edition_key = (new_edition_id, new_config_hash)
        self.invalidation_events.append(
            {
                "edition_id": new_edition_id,
                "config_hash": new_config_hash,
                "reason": reason,
                "evicted_entries": str(evicted),
            }
        )
        return evicted

    def cache_size(self) -> int:
        """Return number of cached pre-period CUPED baseline entries."""
        return len(self._baseline_cache)

    def fit_or_get_baseline(
        self,
        records: list[CupedObservationRecord],
        edition_id: str,
        config_hash: str,
        layer_id: str,
        experiment_start_ts: int,
    ) -> tuple[CupedBaselineParams, bool]:
        """Fit pre-period theta/mean strictly without post-period leakage, cached by edition."""
        if self._active_edition_key != (edition_id, config_hash):
            self.invalidate_cache(edition_id, config_hash, "edition_hash_mismatch")

        cache_key = (edition_id, config_hash, layer_id, experiment_start_ts)
        cached = self._baseline_cache.get(cache_key)
        if cached is not None:
            return cached, True

        params = fit_pre_period_cuped_params(
            records=records,
            edition_id=edition_id,
            config_hash=config_hash,
            layer_id=layer_id,
            experiment_start_ts=experiment_start_ts,
            min_pre_samples=self.min_pre_samples,
            variance_eps=self.variance_eps,
        )
        self._baseline_cache[cache_key] = params
        return params, False

    def evaluate_lift(
        self,
        records: list[CupedObservationRecord],
        edition_id: str,
        config_hash: str,
        layer_id: str,
        experiment_start_ts: int,
        control_variant: str,
        treatment_variant: str,
    ) -> CupedComparisonResult:
        """Run full pre-period fitting + post-period CUPED lift comparison."""
        params, cache_hit = self.fit_or_get_baseline(
            records=records,
            edition_id=edition_id,
            config_hash=config_hash,
            layer_id=layer_id,
            experiment_start_ts=experiment_start_ts,
        )
        return compare_variants_cuped(
            records=records,
            params=params,
            control_variant=control_variant,
            treatment_variant=treatment_variant,
            cache_hit=cache_hit,
            variance_eps=self.variance_eps,
        )
