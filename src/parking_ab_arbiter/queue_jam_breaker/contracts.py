"""Data contracts for garage entry queue congestion monitoring and circuit breaking."""

from __future__ import annotations

from dataclasses import dataclass, field

# Whole-garage baseline fallback blast-radius scope.
BREAKER_SCOPE_GARAGE_WIDE = "GARAGE_WIDE"
# Only the attributed orthogonal layer and its transitive dependents are sealed.
BREAKER_SCOPE_LAYER = "LAYER_SCOPED"
BREAKER_SCOPES = (BREAKER_SCOPE_LAYER, BREAKER_SCOPE_GARAGE_WIDE)

# Hysteresis breaker states.
BREAKER_STATE_CLOSED = "CLOSED"
BREAKER_STATE_OPEN = "OPEN"
BREAKER_STATE_HALF_OPEN = "HALF_OPEN"


@dataclass(frozen=True)
class GateTelemetryEvent:
    """Single garage entry gate queue observation."""

    garage_id: str
    ts: int
    dwell_ms: float
    timed_out: bool
    active_variant: str


@dataclass(frozen=True)
class BreakerThresholds:
    """Hysteresis thresholds for queue-jam circuit breaking."""

    timeout_rate_trip: float = 0.18
    timeout_rate_recover: float = 0.07
    queue_z_trip: float = 2.5
    min_observations: int = 8
    cooldown_seconds: int = 300
    baseline_dwell_mean_ms: float = 4500.0
    baseline_dwell_std_ms: float = 900.0
    variance_eps: float = 1e-9


@dataclass(frozen=True)
class GarageQueueStats:
    """Welford online summary of queue dwell latency and timeout rate."""

    garage_id: str
    sample_count: int
    timeout_count: int
    timeout_rate: float
    mean_dwell_ms: float
    variance_dwell_ms2: float
    std_dwell_ms: float
    dwell_z_score: float


@dataclass(frozen=True)
class TimeoutAttribution:
    """Layer attribution result for the timeout events observed inside one garage."""

    garage_id: str
    timeout_events: int
    attributed_layers: tuple[str, ...]
    unattributed_variants: tuple[str, ...]
    breaker_scope: str
    reason_code: str
    origin_layer: str | None = None
    sealed_layers: tuple[str, ...] = ()


@dataclass(frozen=True)
class GarageBreakerRuntime:
    """Per-garage persisted hysteresis breaker runtime state."""

    garage_id: str
    state: str
    tripped_at: int
    breaker_scope: str
    origin_layer: str | None
    sealed_layers: tuple[str, ...]
    attributed_layers: tuple[str, ...] = ()
    unattributed_variants: tuple[str, ...] = ()
    reason: str = ""
    updated_ts: int = 0


@dataclass(frozen=True)
class CacheInvalidationDirective:
    """Cross-module cache invalidation directive emitted upon breaker state transition."""

    edition_id: str
    config_hash: str
    trigger_reason: str
    affected_garages: tuple[str, ...]
    forced_baseline: str
    invalidation_targets: tuple[str, ...] = (
        "lot_layer_router",
        "driver_salt_bucketer",
        "occupancy_cuped_eval",
    )


@dataclass(frozen=True)
class BreakerEvaluationResult:
    """Complete queue-jam breaker evaluation across monitored garages."""

    edition_id: str
    state: str
    tripped_garages: tuple[str, ...]
    recovered_garages: tuple[str, ...]
    status_code: str
    garage_stats: dict[str, GarageQueueStats] = field(default_factory=dict)
    invalidation_directive: CacheInvalidationDirective | None = None
    garage_attributions: dict[str, TimeoutAttribution] = field(default_factory=dict)
    garage_runtimes: dict[str, GarageBreakerRuntime] = field(default_factory=dict)
    transitioned_garages: tuple[str, ...] = ()
