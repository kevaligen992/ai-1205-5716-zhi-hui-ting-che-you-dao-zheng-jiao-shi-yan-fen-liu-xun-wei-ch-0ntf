"""Public facade service for parking A/B audit ledger operations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .ab_journal import ParkingAbJournal
from .contracts import (
    BreakerFallbackEntry,
    EvaluationAuditEntry,
    LedgerReconciliationSummary,
    RoutingVerdictEntry,
)


class ParkingAbLedgerService:
    """Persists deterministic routing verdicts, breaker fallback events, and eval audits."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._journal = ParkingAbJournal(db_path=db_path)

    def record_verdict(self, entry: RoutingVerdictEntry) -> str:
        """Persist a deterministic routing verdict entry idempotently."""
        return self._journal.append_verdict(entry)

    def record_breaker_event(self, entry: BreakerFallbackEntry) -> str:
        """Persist a congestion circuit-breaker transition event idempotently."""
        return self._journal.append_breaker_event(entry)

    def record_eval_audit(self, entry: EvaluationAuditEntry) -> str:
        """Persist an SRM or CUPED audit record idempotently."""
        return self._journal.append_eval_audit(entry)

    def list_recent(self, limit: int = 50) -> dict[str, list[dict[str, Any]]]:
        """Return recent ledger verdicts, breaker events, and evaluation audits."""
        return self._journal.fetch_recent_records(limit=limit)

    def reconcile(self) -> LedgerReconciliationSummary:
        """Reconcile ledger counts and persist atomic JSON audit snapshot."""
        return self._journal.reconcile_and_snapshot()
