"""Public service facade for queue-jam congestion circuit breaking."""

from __future__ import annotations

from .contracts import (
    BreakerEvaluationResult,
    BreakerThresholds,
    CacheInvalidationDirective,
    GateTelemetryEvent,
)
from .jam_breaker import compute_garage_stats, evaluate_garage_transition


class QueueJamBreakerService:
    """Monitors per-garage queue timeouts/dwell latency and emits baseline fallback directives."""

    def __init__(self, thresholds: BreakerThresholds | None = None) -> None:
        self.thresholds = thresholds or BreakerThresholds()
        self._garage_states: dict[str, str] = {}
        self._tripped_at: dict[str, int] = {}

    def get_garage_state(self, garage_id: str) -> str:
        """Return current circuit-breaker state for a garage."""
        return self._garage_states.get(garage_id, "CLOSED")

    def tripped_garages(self) -> tuple[str, ...]:
        """Return all garages currently in OPEN or HALF_OPEN breaker states."""
        return tuple(
            sorted(
                gid for gid, st in self._garage_states.items() if st in {"OPEN", "HALF_OPEN"}
            )
        )

    def evaluate_telemetry(
        self,
        events: list[GateTelemetryEvent],
        edition_id: str,
        config_hash: str,
        forced_baseline: str = "baseline_nearest_bay",
        now_ts: int | None = None,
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
            )

        eval_ts = now_ts if now_ts is not None else max(ev.ts for ev in events)
        stats_map = compute_garage_stats(events, self.thresholds)
        newly_tripped: list[str] = []
        newly_recovered: list[str] = []

        for garage_id, gstats in stats_map.items():
            prev = self._garage_states.get(garage_id, "CLOSED")
            prev_ts = self._tripped_at.get(garage_id, 0)
            nxt, nxt_ts, changed = evaluate_garage_transition(
                previous_state=prev,
                tripped_at=prev_ts,
                stats=gstats,
                now_ts=eval_ts,
                thresholds=self.thresholds,
            )
            self._garage_states[garage_id] = nxt
            self._tripped_at[garage_id] = nxt_ts
            if changed and nxt == "OPEN":
                newly_tripped.append(garage_id)
            elif changed and nxt == "CLOSED":
                newly_recovered.append(garage_id)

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
        elif newly_recovered and not all_tripped:
            status = "BREAKER_RECOVERED_CLOSED"
            directive = CacheInvalidationDirective(
                edition_id=edition_id,
                config_hash=config_hash,
                trigger_reason=f"queue_jam_recovered:{','.join(sorted(newly_recovered))}",
                affected_garages=(),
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
        )
