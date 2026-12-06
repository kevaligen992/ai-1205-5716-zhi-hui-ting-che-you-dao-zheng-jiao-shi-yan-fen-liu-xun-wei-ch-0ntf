"""Data contracts for immutable parking A/B routing and circuit-breaker ledger."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RoutingVerdictEntry:
    """Single deterministic routing and bucketing verdict persisted to ledger."""

    request_id: str
    driver_id: str
    district_id: str
    garage_id: str
    edition_id: str
    config_hash: str
    layer_id: str
    assigned_variant: str
    slot_index: int
    decision_status: str
    breaker_active: bool
    ts: int


@dataclass(frozen=True)
class BreakerFallbackEntry:
    """Recorded queue-jam circuit-breaker trip or recovery audit event."""

    event_key: str
    edition_id: str
    config_hash: str
    breaker_state: str
    affected_garages: tuple[str, ...]
    forced_baseline: str
    trigger_reason: str
    invalidated_modules: tuple[str, ...]
    ts: int


@dataclass(frozen=True)
class EvaluationAuditEntry:
    """Recorded SRM or CUPED statistical evaluation summary."""

    audit_key: str
    audit_kind: str  # "SRM" or "CUPED"
    edition_id: str
    config_hash: str
    layer_id: str
    status_code: str
    primary_metric: float
    p_or_z_value: float
    payload: dict[str, object]
    ts: int


@dataclass(frozen=True)
class LedgerReconciliationSummary:
    """Aggregated integrity and reconciliation counts across ledger tables."""

    total_verdicts: int
    breaker_forced_verdicts: int
    breaker_events: int
    srm_audits: int
    cuped_audits: int
    distinct_editions: tuple[str, ...]
    variant_distribution: dict[str, int]
    snapshot_path: str
