"""Public service facade for queue-jam congestion circuit breaking."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

from .breaker_state_store import BreakerStateStore
from .contracts import (
    BREAKER_SCOPE_GARAGE_WIDE,
    BREAKER_STATE_CLOSED,
    BreakerEvaluationResult,
    BreakerThresholds,
    CacheInvalidationDirective,
    GarageBreakerRuntime,
    GateTelemetryEvent,
    TimeoutAttribution,
)
from .jam_breaker import (
    attribute_timeout_surge,
    compute_garage_stats,
    evaluate_garage_transition,
)


class QueueJamBreakerService:
    """Monitors per-garage queue timeouts/dwell latency and emits baseline fallback directives.

    Breaker runtimes are isolated per garage and, when a database path is
    provided, checkpointed to SQLite WAL. Re-constructing the service against
    the same database hydrates OPEN/HALF_OPEN states and their absolute cooldown
    anchors, so a service interruption neither loses an active seal nor latches
    a garage into a permanent breaker lock.
    """

    def __init__(
        self,
        thresholds: BreakerThresholds | None = None,
        db_path: str | Path | None = None,
    ) -> None:
        self.thresholds = thresholds or BreakerThresholds()
        self._state_store = BreakerStateStore(db_path=db_path)
        self._runtimes: dict[str, GarageBreakerRuntime] = self._state_store.load_all()

    # ------------------------------------------------------------------ state
    def get_garage_state(self, garage_id: str) -> str:
        """Return current circuit-breaker state for a garage."""
        runtime = self._runtimes.get(garage_id)
        return runtime.state if runtime is not None else BREAKER_STATE_CLOSED

    def get_garage_runtime(self, garage_id: str) -> GarageBreakerRuntime:
        """Return the full persisted breaker runtime, including scope and sealed layers."""
        return self._runtimes.get(
            garage_id, self._state_store.default_runtime(garage_id)
        )

    def all_runtimes(self) -> dict[str, GarageBreakerRuntime]:
        """Return a snapshot of every garage breaker runtime keyed by garage."""
        return dict(self._runtimes)

    def hydrate(self, runtimes: Mapping[str, GarageBreakerRuntime]) -> None:
        """Restore in-memory runtimes (used when rebuilding state from durable overlays)."""
        self._runtimes = dict(runtimes)

    def tripped_garages(self) -> tuple[str, ...]:
        """Return all garages currently in OPEN or HALF_OPEN breaker states."""
        return tuple(
            sorted(
                gid
                for gid, runtime in self._runtimes.items()
                if runtime.state in {"OPEN", "HALF_OPEN"}
            )
        )

    def _persist_runtime(self, runtime: GarageBreakerRuntime) -> None:
        if runtime.state == BREAKER_STATE_CLOSED:
            self._state_store.delete(runtime.garage_id)
        else:
            self._state_store.upsert(runtime)

    # -------------------------------------------------------------- evaluation
    def evaluate_telemetry(
        self,
        events: list[GateTelemetryEvent],
        edition_id: str,
        config_hash: str,
        forced_baseline: str = "baseline_nearest_bay",
        now_ts: int | None = None,
        variant_to_layer: Mapping[str, str] | None = None,
        layer_depends_on: Mapping[str, tuple[str, ...]] | None = None,
    ) -> BreakerEvaluationResult:
        """Evaluate incoming gate telemetry and determine circuit-breaker transitions."""
        if not events:
            active_tripped = self.tripped_garages()
            return BreakerEvaluationResult(
                edition_id=edition_id,
                state="OPEN" if active_tripped else "CLOSED",
                tripped_garages=active_tripped,
                recovered_garages=(),
                status_code="EMPTY_TELEMETRY_HOLD",
                garage_stats={},
                invalidation_directive=None,
                garage_attributions={},
                garage_runtimes=self.all_runtimes(),
                transitioned_garages=(),
            )

        eval_ts = now_ts if now_ts is not None else max(ev.ts for ev in events)
        stats_map = compute_garage_stats(events, self.thresholds)
        variant_index = dict(variant_to_layer or {})
        dependency_index: dict[str, tuple[str, ...]] = dict(layer_depends_on or {})
        events_by_garage: dict[str, list[GateTelemetryEvent]] = {}
        for ev in events:
            events_by_garage.setdefault(ev.garage_id, []).append(ev)

        newly_tripped: list[str] = []
        newly_recovered: list[str] = []
        transitioned: list[str] = []
        attributions: dict[str, TimeoutAttribution] = {}

        for garage_id, gstats in stats_map.items():
            prev_runtime = self.get_garage_runtime(garage_id)
            nxt_state, nxt_tripped_at, changed = evaluate_garage_transition(
                previous_state=prev_runtime.state,
                tripped_at=prev_runtime.tripped_at,
                stats=gstats,
                now_ts=eval_ts,
                thresholds=self.thresholds,
            )

            if changed and nxt_state == "OPEN":
                attribution = attribute_timeout_surge(
                    garage_id=garage_id,
                    events=events_by_garage.get(garage_id, []),
                    variant_to_layer=variant_index,
                    layer_depends_on=dependency_index,
                )
                attributions[garage_id] = attribution
                runtime = GarageBreakerRuntime(
                    garage_id=garage_id,
                    state=nxt_state,
                    tripped_at=nxt_tripped_at,
                    breaker_scope=attribution.breaker_scope,
                    origin_layer=attribution.origin_layer,
                    sealed_layers=attribution.sealed_layers,
                    attributed_layers=attribution.attributed_layers,
                    unattributed_variants=attribution.unattributed_variants,
                    reason=attribution.reason_code,
                    updated_ts=eval_ts,
                )
                newly_tripped.append(garage_id)
                transitioned.append(garage_id)
            elif changed and nxt_state == BREAKER_STATE_CLOSED:
                runtime = GarageBreakerRuntime(
                    garage_id=garage_id,
                    state=BREAKER_STATE_CLOSED,
                    tripped_at=0,
                    breaker_scope=BREAKER_SCOPE_GARAGE_WIDE,
                    origin_layer=None,
                    sealed_layers=(),
                    reason="BREAKER_RECOVERED",
                    updated_ts=eval_ts,
                )
                newly_recovered.append(garage_id)
                transitioned.append(garage_id)
            else:
                # HALF_OPEN/OPEN hold: preserve the original attribution and
                # blast radius while refreshing the evaluation timestamp.
                runtime = GarageBreakerRuntime(
                    garage_id=garage_id,
                    state=nxt_state,
                    tripped_at=nxt_tripped_at,
                    breaker_scope=prev_runtime.breaker_scope,
                    origin_layer=prev_runtime.origin_layer,
                    sealed_layers=prev_runtime.sealed_layers,
                    attributed_layers=prev_runtime.attributed_layers,
                    unattributed_variants=prev_runtime.unattributed_variants,
                    reason=prev_runtime.reason,
                    updated_ts=eval_ts,
                )
                if nxt_state != prev_runtime.state:
                    transitioned.append(garage_id)

            self._runtimes[garage_id] = runtime
            self._persist_runtime(runtime)
            if runtime.state != BREAKER_STATE_CLOSED:
                attributions.setdefault(
                    garage_id,
                    TimeoutAttribution(
                        garage_id=garage_id,
                        timeout_events=gstats.timeout_count,
                        attributed_layers=runtime.attributed_layers,
                        unattributed_variants=runtime.unattributed_variants,
                        breaker_scope=runtime.breaker_scope,
                        reason_code=runtime.reason,
                        origin_layer=runtime.origin_layer,
                        sealed_layers=runtime.sealed_layers,
                    ),
                )

        all_tripped = self.tripped_garages()
        directive: CacheInvalidationDirective | None = None
        if newly_tripped:
            status = "BREAKER_TRIPPED_FALLBACK"
            directive = CacheInvalidationDirective(
                edition_id=edition_id,
                config_hash=config_hash,
                trigger_reason=f"queue_jam_surge:{','.join(sorted(newly_tripped))}",
                affected_garages=all_tripped,
                forced_baseline=forced_baseline,
            )
        elif newly_recovered:
            # Emit a directive even when sibling garages remain tripped so the
            # registry can perform a local un-seal without collective amnesty.
            status = (
                "BREAKER_RECOVERED_CLOSED"
                if not all_tripped
                else "BREAKER_PARTIAL_RECOVERY"
            )
            directive = CacheInvalidationDirective(
                edition_id=edition_id,
                config_hash=config_hash,
                trigger_reason=f"queue_jam_recovered:{','.join(sorted(newly_recovered))}",
                affected_garages=all_tripped,
                forced_baseline=forced_baseline,
            )
        elif all_tripped:
            status = "BREAKER_REMAINS_OPEN"
        else:
            status = "BREAKER_HEALTHY_CLOSED"

        overall_state = "OPEN" if all_tripped else "CLOSED"
        return BreakerEvaluationResult(
            edition_id=edition_id,
            state=overall_state,
            tripped_garages=all_tripped,
            recovered_garages=tuple(sorted(newly_recovered)),
            status_code=status,
            garage_stats=stats_map,
            invalidation_directive=directive,
            garage_attributions=attributions,
            garage_runtimes=self.all_runtimes(),
            transitioned_garages=tuple(sorted(transitioned)),
        )
