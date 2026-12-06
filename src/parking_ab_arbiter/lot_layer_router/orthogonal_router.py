"""Core orthogonal window selection and deterministic override arbitration logic."""

from __future__ import annotations

from parking_ab_arbiter.core import ParkingArbiterError

from .contracts import (
    GarageLayerBreaker,
    GarageOverrideRule,
    LayerRouteDecision,
    LayerScheduleWindow,
    OrthogonalLayerSpec,
    ParkingTrafficRequest,
    VariantAllocationWeight,
)


def select_half_open_window(
    windows: tuple[LayerScheduleWindow, ...],
    request_ts: int,
    layer_id: str,
) -> LayerScheduleWindow | None:
    """Select active window using strict half-open [start_ts, end_ts) bounds."""
    for win in windows:
        if win.end_ts <= win.start_ts:
            raise ParkingArbiterError(
                "INVALID_SCHEDULE_WINDOW",
                f"Layer '{layer_id}' window '{win.window_id}' has end_ts <= start_ts.",
            )
    sorted_wins = sorted(windows, key=lambda w: (w.start_ts, w.end_ts, w.window_id))
    for idx in range(len(sorted_wins) - 1):
        curr = sorted_wins[idx]
        nxt = sorted_wins[idx + 1]
        if curr.end_ts > nxt.start_ts:
            raise ParkingArbiterError(
                "OVERLAPPING_SCHEDULE_WINDOWS",
                f"Layer '{layer_id}' windows '{curr.window_id}' and '{nxt.window_id}' overlap.",
            )
    for win in sorted_wins:
        if win.contains(request_ts):
            return win
    return None


def rule_matches_request(
    rule: GarageOverrideRule,
    request: ParkingTrafficRequest,
    layer_id: str,
) -> bool:
    """Check whether an override rule predicates match the incoming parking request."""
    if rule.layer_id != layer_id:
        return False
    if rule.district_id is not None and rule.district_id != request.district_id:
        return False
    if rule.garage_id is not None and rule.garage_id != request.garage_id:
        return False
    if rule.ev_only and not request.is_ev:
        return False
    return True


def arbitrate_override_rules(
    rules: tuple[GarageOverrideRule, ...],
    request: ParkingTrafficRequest,
    layer_id: str,
) -> tuple[GarageOverrideRule | None, tuple[str, ...]]:
    """Arbitrate overlapping override rules deterministically regardless of input order."""
    matched = [r for r in rules if rule_matches_request(r, request, layer_id)]
    if not matched:
        return None, ()
    ordered = sorted(
        matched,
        key=lambda r: (-r.priority_tier, -r.specificity_score(), r.rule_id),
    )
    winner = ordered[0]
    superseded = tuple(r.rule_id for r in ordered[1:])
    return winner, superseded


def resolve_layer_decision(
    layer: OrthogonalLayerSpec,
    rules: tuple[GarageOverrideRule, ...],
    request: ParkingTrafficRequest,
    edition_id: str,
    config_hash: str,
    breaker_tripped: bool,
    breaker_garages: tuple[str, ...],
    breaker_baseline: str | None = None,
    garage_breaker: GarageLayerBreaker | None = None,
) -> LayerRouteDecision:
    """Resolve one orthogonal layer under breaker state, override rules, and schedule window."""
    layer_sealed = False
    breaker_scope: str | None = None
    sealed_origin: str | None = None
    if garage_breaker is not None and garage_breaker.seals_layer(layer.layer_id):
        layer_sealed = True
        breaker_scope = garage_breaker.breaker_scope
        sealed_origin = garage_breaker.origin_layer
    elif (
        garage_breaker is None
        and breaker_tripped
        and (not breaker_garages or request.garage_id in breaker_garages)
    ):
        layer_sealed = True
        breaker_scope = "GARAGE_WIDE"

    if layer_sealed:
        if breaker_scope == "LAYER_SCOPED":
            forced = layer.baseline_variant
        else:
            forced = (
                breaker_baseline
                if layer.layer_id == "lot_ranking_layer" and breaker_baseline
                else layer.baseline_variant
            )
        return LayerRouteDecision(
            layer_id=layer.layer_id,
            salt=layer.salt,
            edition_id=edition_id,
            config_hash=config_hash,
            window_id=None,
            status_code="CIRCUIT_BREAKER_BASELINE",
            candidate_variants=(VariantAllocationWeight(variant_id=forced, weight=1.0),),
            forced_variant=forced,
            winning_rule_id="circuit_breaker_guard",
            superseded_rule_ids=(),
            cache_hit=False,
            breaker_scope=breaker_scope,
            sealed_origin_layer=sealed_origin,
        )

    winner, superseded = arbitrate_override_rules(rules, request, layer.layer_id)
    if winner is not None:
        return LayerRouteDecision(
            layer_id=layer.layer_id,
            salt=layer.salt,
            edition_id=edition_id,
            config_hash=config_hash,
            window_id=None,
            status_code="OVERRIDE_RULE_MATCHED",
            candidate_variants=(VariantAllocationWeight(variant_id=winner.forced_variant, weight=1.0),),
            forced_variant=winner.forced_variant,
            winning_rule_id=winner.rule_id,
            superseded_rule_ids=superseded,
            cache_hit=False,
        )

    window = select_half_open_window(layer.windows, request.request_ts, layer.layer_id)
    if window is None:
        return LayerRouteDecision(
            layer_id=layer.layer_id,
            salt=layer.salt,
            edition_id=edition_id,
            config_hash=config_hash,
            window_id=None,
            status_code="NO_ACTIVE_WINDOW_BASELINE",
            candidate_variants=(VariantAllocationWeight(variant_id=layer.baseline_variant, weight=1.0),),
            forced_variant=layer.baseline_variant,
            winning_rule_id=None,
            superseded_rule_ids=(),
            cache_hit=False,
        )

    return LayerRouteDecision(
        layer_id=layer.layer_id,
        salt=layer.salt,
        edition_id=edition_id,
        config_hash=config_hash,
        window_id=window.window_id,
        status_code="SCHEDULED_EXPERIMENT_SPLIT",
        candidate_variants=window.variants,
        forced_variant=None,
        winning_rule_id=None,
        superseded_rule_ids=(),
        cache_hit=False,
    )
