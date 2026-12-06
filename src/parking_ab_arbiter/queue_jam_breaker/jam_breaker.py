"""Welford online queue telemetry accumulator and hysteresis circuit breaker."""

from __future__ import annotations

import math

from parking_ab_arbiter.core import ParkingArbiterError

from .contracts import (
    BreakerThresholds,
    GarageQueueStats,
    GateTelemetryEvent,
)


class WelfordDwellAccumulator:
    """Single-pass Welford accumulator preventing catastrophic cancellation."""

    def __init__(self) -> None:
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0
        self.timeouts = 0

    def update(self, dwell_ms: float, timed_out: bool) -> None:
        """Update running mean, M2 sum of squares, and timeout counter."""
        if not math.isfinite(dwell_ms) or dwell_ms < 0.0:
            raise ParkingArbiterError(
                "INVALID_DWELL_MS",
                f"Queue dwell_ms must be finite and >= 0, got {dwell_ms}.",
            )
        self.count += 1
        delta = dwell_ms - self.mean
        self.mean += delta / self.count
        delta2 = dwell_ms - self.mean
        self.m2 += delta * delta2
        if timed_out:
            self.timeouts += 1

    def finalize(self, garage_id: str, thresholds: BreakerThresholds) -> GarageQueueStats:
        """Finalize sample statistics with eps placed inside sqrt(var + eps)."""
        if self.count == 0:
            return GarageQueueStats(
                garage_id=garage_id,
                sample_count=0,
                timeout_count=0,
                timeout_rate=0.0,
                mean_dwell_ms=0.0,
                variance_dwell_ms2=0.0,
                std_dwell_ms=0.0,
                dwell_z_score=0.0,
            )
        variance = max(0.0, self.m2 / (self.count - 1)) if self.count > 1 else 0.0
        std_dev = math.sqrt(variance + thresholds.variance_eps)
        timeout_rate = self.timeouts / self.count
        denom = math.sqrt(
            (thresholds.baseline_dwell_std_ms ** 2) + thresholds.variance_eps
        )
        z_score = (self.mean - thresholds.baseline_dwell_mean_ms) / denom
        return GarageQueueStats(
            garage_id=garage_id,
            sample_count=self.count,
            timeout_count=self.timeouts,
            timeout_rate=timeout_rate,
            mean_dwell_ms=self.mean,
            variance_dwell_ms2=variance,
            std_dwell_ms=std_dev,
            dwell_z_score=z_score,
        )


def compute_garage_stats(
    events: list[GateTelemetryEvent],
    thresholds: BreakerThresholds,
) -> dict[str, GarageQueueStats]:
    """Group gate telemetry events by garage and compute Welford stats."""
    accumulators: dict[str, WelfordDwellAccumulator] = {}
    for ev in events:
        acc = accumulators.setdefault(ev.garage_id, WelfordDwellAccumulator())
        acc.update(ev.dwell_ms, ev.timed_out)
    return {
        garage_id: acc.finalize(garage_id, thresholds)
        for garage_id, acc in sorted(accumulators.items())
    }


def evaluate_garage_transition(
    previous_state: str,
    tripped_at: int,
    stats: GarageQueueStats,
    now_ts: int,
    thresholds: BreakerThresholds,
) -> tuple[str, int, bool]:
    """Run hysteresis trip/cooldown/recovery transition for one garage."""
    if stats.sample_count < thresholds.min_observations:
        return previous_state, tripped_at, False

    trip_condition = (
        stats.timeout_rate >= thresholds.timeout_rate_trip
        or stats.dwell_z_score >= thresholds.queue_z_trip
    )
    recover_condition = (
        stats.timeout_rate <= thresholds.timeout_rate_recover
        and stats.dwell_z_score < thresholds.queue_z_trip * 0.5
    )

    if previous_state == "CLOSED":
        if trip_condition:
            return "OPEN", now_ts, True
        return "CLOSED", 0, False

    if previous_state == "OPEN":
        if now_ts - tripped_at < thresholds.cooldown_seconds:
            return "OPEN", tripped_at, False
        if recover_condition:
            return "CLOSED", 0, True
        return "HALF_OPEN", tripped_at, False

    # HALF_OPEN
    if trip_condition:
        return "OPEN", now_ts, True
    if recover_condition:
        return "CLOSED", 0, True
    return "HALF_OPEN", tripped_at, False
