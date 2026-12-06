"""Public data contracts for experiment edition registry and WAL checkpoints."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LayerDependencyNode:
    """Directed layer dependency node used for DAG validation."""

    layer_id: str
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class BreakerOverlayState:
    """Active congestion circuit-breaker override tracked inside an edition."""

    tripped: bool
    affected_garages: tuple[str, ...] = ()
    forced_baseline: str = "baseline_nearest_bay"
    reason: str = ""
    tripped_at: int = 0


@dataclass(frozen=True)
class ExperimentEditionSnapshot:
    """Immutable published experiment configuration edition with content hash."""

    edition_id: str
    version: int
    config_hash: str
    total_slots: int
    baseline_variant: str
    policy_payload: dict[str, Any]
    breaker_overlay: BreakerOverlayState = field(
        default_factory=lambda: BreakerOverlayState(tripped=False)
    )
    created_ts: int = 0

    def cache_key(self) -> tuple[str, str]:
        """Return the composite (edition_id, config_hash) invalidation key."""
        return (self.edition_id, self.config_hash)


@dataclass(frozen=True)
class EditionCommitResult:
    """Outcome of publishing or mutating an experiment edition in WAL storage."""

    accepted: bool
    status_code: str
    edition: ExperimentEditionSnapshot
    previous_hash: str | None = None
    invalidated_targets: tuple[str, ...] = ()
