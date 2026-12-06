"""Public service facade for orthogonal layer routing with edition-keyed cache invalidation."""

from __future__ import annotations

from typing import Any

from parking_ab_arbiter.core import ParkingArbiterError

from .contracts import (
    GarageLayerBreaker,
    GarageOverrideRule,
    LayerRouteDecision,
    LayerScheduleWindow,
    OrthogonalLayerSpec,
    ParkingTrafficRequest,
    RouteArbitrationPlan,
    VariantAllocationWeight,
)
from .orthogonal_router import resolve_layer_decision


def _parse_policy_layers(
    policy_payload: dict[str, Any],
) -> tuple[dict[str, OrthogonalLayerSpec], tuple[GarageOverrideRule, ...]]:
    layers_map: dict[str, OrthogonalLayerSpec] = {}
    for raw_layer in policy_payload.get("layers", []):
        windows = tuple(
            LayerScheduleWindow(
                window_id=str(w["window_id"]),
                start_ts=int(w["start_ts"]),
                end_ts=int(w["end_ts"]),
                variants=tuple(
                    VariantAllocationWeight(
                        variant_id=str(v["variant_id"]),
                        weight=float(v["weight"]),
                    )
                    for v in w.get("variants", [])
                ),
            )
            for w in raw_layer.get("windows", [])
        )
        spec = OrthogonalLayerSpec(
            layer_id=str(raw_layer["layer_id"]),
            salt=str(raw_layer["salt"]),
            baseline_variant=str(raw_layer.get("baseline_variant", "baseline_nearest_bay")),
            windows=windows,
            depends_on=tuple(str(d) for d in raw_layer.get("depends_on", ())),
        )
        layers_map[spec.layer_id] = spec

    rules = tuple(
        GarageOverrideRule(
            rule_id=str(r["rule_id"]),
            layer_id=str(r["layer_id"]),
            forced_variant=str(r["forced_variant"]),
            priority_tier=int(r.get("priority_tier", 0)),
            district_id=r.get("district_id"),
            garage_id=r.get("garage_id"),
            ev_only=bool(r.get("ev_only", False)),
            reason=str(r.get("reason", "")),
        )
        for r in policy_payload.get("override_rules", [])
    )
    return layers_map, rules


class LotLayerRouterService:
    """Routes traffic requests across orthogonal layers with edition/hash cache guards."""

    def __init__(self) -> None:
        self._route_cache: dict[tuple[str, str, str, str, str, bool, int], LayerRouteDecision] = {}
        self._active_edition_key: tuple[str, str] | None = None
        self.invalidation_events: list[dict[str, str]] = []

    def invalidate_cache(self, new_edition_id: str, new_config_hash: str, reason: str) -> int:
        """Evict cached layer decisions when (edition_id, config_hash) changes."""
        evicted = len(self._route_cache)
        self._route_cache.clear()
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
        """Return current number of cached routing entries."""
        return len(self._route_cache)

    def route_request(
        self,
        request: ParkingTrafficRequest,
        policy_payload: dict[str, Any],
        edition_id: str,
        config_hash: str,
        breaker_tripped: bool = False,
        breaker_garages: tuple[str, ...] = (),
        breaker_baseline: str | None = None,
        garage_breaker_scopes: dict[str, GarageLayerBreaker] | None = None,
    ) -> RouteArbitrationPlan:
        """Compute deterministic orthogonal layer decisions for one request."""
        requested_key = (edition_id, config_hash)
        if self._active_edition_key != requested_key:
            self.invalidate_cache(edition_id, config_hash, "edition_hash_mismatch")

        layers_map, rules = _parse_policy_layers(policy_payload)
        decisions: dict[str, LayerRouteDecision] = {}
        garage_breaker = (
            garage_breaker_scopes.get(request.garage_id)
            if garage_breaker_scopes
            else None
        )
        # Cache keys include the breaker scope signature so a layer-scoped seal
        # can never be served from a pre-breaker cached experiment decision.
        breaker_cache_sig = (
            (garage_breaker.breaker_scope, garage_breaker.sealed_layers)
            if garage_breaker is not None
            else (None, ())
        )

        for layer_id in request.requested_layers:
            if layer_id not in layers_map:
                raise ParkingArbiterError(
                    "UNKNOWN_EXPERIMENT_LAYER",
                    f"Requested experiment layer '{layer_id}' is not defined in policy.",
                )
            cache_key = (
                edition_id,
                config_hash,
                layer_id,
                request.district_id,
                request.garage_id,
                request.is_ev,
                request.request_ts,
                breaker_cache_sig,
            )
            cached = self._route_cache.get(cache_key)
            if cached is not None:
                decisions[layer_id] = LayerRouteDecision(
                    layer_id=cached.layer_id,
                    salt=cached.salt,
                    edition_id=cached.edition_id,
                    config_hash=cached.config_hash,
                    window_id=cached.window_id,
                    status_code=cached.status_code,
                    candidate_variants=cached.candidate_variants,
                    forced_variant=cached.forced_variant,
                    winning_rule_id=cached.winning_rule_id,
                    superseded_rule_ids=cached.superseded_rule_ids,
                    cache_hit=True,
                    breaker_scope=cached.breaker_scope,
                    sealed_origin_layer=cached.sealed_origin_layer,
                )
                continue

            decision = resolve_layer_decision(
                layer=layers_map[layer_id],
                rules=rules,
                request=request,
                edition_id=edition_id,
                config_hash=config_hash,
                breaker_tripped=breaker_tripped,
                breaker_garages=breaker_garages,
                breaker_baseline=breaker_baseline,
                garage_breaker=garage_breaker,
            )
            self._route_cache[cache_key] = decision
            decisions[layer_id] = decision

        breaker_active = (
            garage_breaker is not None
            or (
                breaker_tripped
                and (not breaker_garages or request.garage_id in breaker_garages)
            )
        )
        return RouteArbitrationPlan(
            request_id=request.request_id,
            driver_id=request.driver_id,
            edition_id=edition_id,
            config_hash=config_hash,
            breaker_active=breaker_active,
            layer_decisions=decisions,
        )
