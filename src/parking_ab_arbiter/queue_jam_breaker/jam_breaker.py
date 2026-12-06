"""Welford online queue telemetry accumulator and hysteresis circuit breaker."""

from __future__ import annotations

import math
from typing import Mapping

from parking_ab_arbiter.core import ParkingArbiterError

from .contracts import (
    BREAKER_SCOPE_GARAGE_WIDE,
    BREAKER_SCOPE_LAYER,
    BreakerThresholds,
    GarageQueueStats,
    GateTelemetryEvent,
    TimeoutAttribution,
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


def compute_downstream_closure(
    origin_layer: str,
    layer_depends_on: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """Return the origin layer plus every layer transitively depending on it.

    Layer dependency edges are declared as ``layer -> depends_on``; the blast
    radius of sealing a layer is that layer itself plus all transitive reverse
    dependents, because every downstream layer may still consume its outputs.
    """
    if origin_layer not in layer_depends_on:
        raise ParkingArbiterError(
            "UNKNOWN_LAYER_DEPENDENCY",
            f"Origin layer '{origin_layer}' is not defined in the policy DAG.",
        )
    reverse_adj: dict[str, list[str]] = {layer: [] for layer in layer_depends_on}
    for layer, deps in layer_depends_on.items():
        for dep in deps:
            if dep not in reverse_adj:
                raise ParkingArbiterError(
                    "UNKNOWN_LAYER_DEPENDENCY",
                    f"Layer '{layer}' depends on undefined layer '{dep}'.",
                )
            reverse_adj[dep].append(layer)

    sealed: set[str] = set()
    stack = [origin_layer]
    while stack:
        current = stack.pop()
        if current in sealed:
            continue
        sealed.add(current)
        stack.extend(reverse_adj.get(current, ()))
    return tuple(sorted(sealed))


def attribute_timeout_surge(
    garage_id: str,
    events: list[GateTelemetryEvent],
    variant_to_layer: Mapping[str, str],
    layer_depends_on: Mapping[str, tuple[str, ...]],
) -> TimeoutAttribution:
    """Attribute garage timeouts to orthogonal layers and decide the breaker scope.

    - Every timeout event must map to exactly one known policy layer.
    - A single attributed layer allows a precise LAYER_SCOPED seal covering the
      origin layer and its transitive downstream closure.
    - Multiple attributed layers, unmapped timeout variants, or no timeout
      evidence at all force a conservative GARAGE_WIDE baseline rollback so no
      stale experiment conclusion can survive an ambiguous jam.
    """
    timeout_variants = sorted({ev.active_variant for ev in events if ev.timed_out})
    if not timeout_variants:
        return TimeoutAttribution(
            garage_id=garage_id,
            timeout_events=0,
            attributed_layers=(),
            unattributed_variants=(),
            breaker_scope=BREAKER_SCOPE_GARAGE_WIDE,
            reason_code="TIMEOUT_SURGE_UNATTRIBUTED",
        )

    attributed: set[str] = set()
    unattributed: list[str] = []
    for variant in timeout_variants:
        layer = variant_to_layer.get(variant)
        if layer is None or layer not in layer_depends_on:
            unattributed.append(variant)
        else:
            attributed.add(layer)

    if unattributed or len(attributed) != 1:
        return TimeoutAttribution(
            garage_id=garage_id,
            timeout_events=sum(1 for ev in events if ev.timed_out),
            attributed_layers=tuple(sorted(attributed)),
            unattributed_variants=tuple(unattributed),
            breaker_scope=BREAKER_SCOPE_GARAGE_WIDE,
            reason_code=(
                "TIMEOUT_SURGE_MULTI_LAYER"
                if len(attributed) > 1
                else "TIMEOUT_SURGE_UNATTRIBUTED"
            ),
        )

    origin_layer = next(iter(attributed))
    sealed_layers = compute_downstream_closure(origin_layer, layer_depends_on)
    return TimeoutAttribution(
        garage_id=garage_id,
        timeout_events=sum(1 for ev in events if ev.timed_out),
        attributed_layers=(origin_layer,),
        unattributed_variants=(),
        breaker_scope=BREAKER_SCOPE_LAYER,
        reason_code="TIMEOUT_SURGE_LAYER_ATTRIBUTED",
        origin_layer=origin_layer,
        sealed_layers=sealed_layers,
    )
