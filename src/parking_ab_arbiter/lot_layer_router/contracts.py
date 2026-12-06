"""Data contracts for orthogonal parking experiment layer routing."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class VariantAllocationWeight:
    """Single variant weight inside a scheduled layer window."""

    variant_id: str
    weight: float


@dataclass(frozen=True)
class LayerScheduleWindow:
    """Half-open [start_ts, end_ts) experiment schedule window."""

    window_id: str
    start_ts: int
    end_ts: int
    variants: tuple[VariantAllocationWeight, ...]

    def contains(self, ts: int) -> bool:
        """Evaluate half-open interval membership [start_ts, end_ts)."""
        return self.start_ts <= ts < self.end_ts


@dataclass(frozen=True)
class OrthogonalLayerSpec:
    """Definition of one orthogonal parking experiment layer."""

    layer_id: str
    salt: str
    baseline_variant: str
    windows: tuple[LayerScheduleWindow, ...]
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class GarageOverrideRule:
    """Priority override rule pinning a garage/district/EV slice to a forced variant."""

    rule_id: str
    layer_id: str
    forced_variant: str
    priority_tier: int
    district_id: str | None = None
    garage_id: str | None = None
    ev_only: bool = False
    reason: str = ""

    def specificity_score(self) -> int:
        """Compute structural specificity for deterministic tie-breaking."""
        score = 0
        if self.garage_id is not None:
            score += 4
        if self.district_id is not None:
            score += 2
        if self.ev_only:
            score += 1
        return score


@dataclass(frozen=True)
class ParkingTrafficRequest:
    """Incoming driver parking guidance request entering orthogonal layer arbitration."""

    request_id: str
    driver_id: str
    district_id: str
    garage_id: str
    request_ts: int
    is_ev: bool = False
    requested_layers: tuple[str, ...] = (
        "lot_ranking_layer",
        "guidance_price_layer",
        "ev_bay_priority_layer",
    )


@dataclass(frozen=True)
class GarageLayerBreaker:
    """Per-garage breaker scope applied while resolving one orthogonal layer."""

    garage_id: str
    breaker_scope: str  # LAYER_SCOPED or GARAGE_WIDE
    sealed_layers: tuple[str, ...] = ()
    origin_layer: str | None = None
    forced_baseline: str | None = None
    reason: str = ""

    def seals_layer(self, layer_id: str) -> bool:
        """Return whether this garage's breaker forces the given layer to baseline."""
        if self.breaker_scope == "GARAGE_WIDE":
            return True
        return layer_id in self.sealed_layers


@dataclass(frozen=True)
class LayerRouteDecision:
    """Resolved layer schedule, override arbitration, and active variant weights."""

    layer_id: str
    salt: str
    edition_id: str
    config_hash: str
    window_id: str | None
    status_code: str
    candidate_variants: tuple[VariantAllocationWeight, ...]
    forced_variant: str | None = None
    winning_rule_id: str | None = None
    superseded_rule_ids: tuple[str, ...] = ()
    cache_hit: bool = False
    breaker_scope: str | None = None
    sealed_origin_layer: str | None = None


@dataclass(frozen=True)
class RouteArbitrationPlan:
    """Complete multi-layer routing plan for a parking guidance request."""

    request_id: str
    driver_id: str
    edition_id: str
    config_hash: str
    breaker_active: bool
    layer_decisions: dict[str, LayerRouteDecision] = field(default_factory=dict)
