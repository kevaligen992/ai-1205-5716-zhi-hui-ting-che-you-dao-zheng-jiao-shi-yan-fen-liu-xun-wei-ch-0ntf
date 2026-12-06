"""Garage entry queue congestion circuit-breaker subpackage."""

from .breaker_state_store import BreakerStateStore
from .contracts import (
    BREAKER_SCOPE_GARAGE_WIDE,
    BREAKER_SCOPE_LAYER,
    BREAKER_STATE_CLOSED,
    BREAKER_STATE_HALF_OPEN,
    BREAKER_STATE_OPEN,
    BreakerEvaluationResult,
    BreakerThresholds,
    CacheInvalidationDirective,
    GarageBreakerRuntime,
    GarageQueueStats,
    GateTelemetryEvent,
    TimeoutAttribution,
)
from .jam_breaker import attribute_timeout_surge, compute_downstream_closure
from .service import QueueJamBreakerService

__all__ = [
    "BREAKER_SCOPE_GARAGE_WIDE",
    "BREAKER_SCOPE_LAYER",
    "BREAKER_STATE_CLOSED",
    "BREAKER_STATE_HALF_OPEN",
    "BREAKER_STATE_OPEN",
    "BreakerEvaluationResult",
    "BreakerStateStore",
    "BreakerThresholds",
    "CacheInvalidationDirective",
    "GarageBreakerRuntime",
    "GarageQueueStats",
    "GateTelemetryEvent",
    "QueueJamBreakerService",
    "TimeoutAttribution",
    "attribute_timeout_surge",
    "compute_downstream_closure",
]
