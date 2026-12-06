"""Public facade service for experiment edition lifecycle and breaker propagation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from parking_ab_arbiter.core import ParkingArbiterError

from .contracts import BreakerOverlayState, EditionCommitResult, ExperimentEditionSnapshot
from .exp_wal import ExperimentWalStore


class ParkingExpRegistryService:
    """Manages active experiment editions, breaker overlays, and cache-key freshness."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._wal = ExperimentWalStore(db_path=db_path)

    def publish_edition(
        self,
        edition_id: str,
        policy_payload: dict[str, Any],
        expected_version: int | None = None,
        created_ts: int | None = None,
    ) -> EditionCommitResult:
        """Validate DAG dependencies and commit a new experiment edition."""
        return self._wal.commit_edition(
            edition_id=edition_id,
            policy_payload=policy_payload,
            expected_version=expected_version,
            created_ts=created_ts,
        )

    def get_active_edition(self) -> ExperimentEditionSnapshot | None:
        """Return the currently active experiment edition snapshot."""
        return self._wal.get_active_edition()

    def list_editions(self) -> list[ExperimentEditionSnapshot]:
        """List all historical and active editions in version order."""
        return self._wal.list_editions()

    def apply_breaker_override(
        self,
        affected_garages: tuple[str, ...],
        reason: str,
        forced_baseline: str | None = None,
        tripped_at: int = 0,
    ) -> EditionCommitResult:
        """Commit a new fallback edition with congestion breaker overlay active."""
        active = self._wal.get_active_edition()
        if active is None:
            raise ParkingArbiterError(
                "NO_ACTIVE_EDITION",
                "Cannot apply circuit-breaker override without an active edition.",
            )
        baseline = forced_baseline or active.baseline_variant
        overlay = BreakerOverlayState(
            tripped=True,
            affected_garages=tuple(sorted(set(affected_garages))),
            forced_baseline=baseline,
            reason=reason,
            tripped_at=tripped_at,
        )
        next_edition_id = f"{active.edition_id}-brk-v{active.version + 1}"
        return self._wal.commit_edition(
            edition_id=next_edition_id,
            policy_payload=active.policy_payload,
            expected_version=active.version,
            breaker_overlay=overlay,
            created_ts=tripped_at or active.created_ts,
        )

    def clear_breaker_override(self, cleared_at: int = 0) -> EditionCommitResult:
        """Commit a recovered edition with breaker overlay cleared."""
        active = self._wal.get_active_edition()
        if active is None:
            raise ParkingArbiterError(
                "NO_ACTIVE_EDITION",
                "Cannot clear circuit-breaker override without an active edition.",
            )
        overlay = BreakerOverlayState(
            tripped=False,
            affected_garages=(),
            forced_baseline=active.baseline_variant,
            reason="breaker_recovered",
            tripped_at=0,
        )
        next_edition_id = f"{active.edition_id}-rec-v{active.version + 1}"
        return self._wal.commit_edition(
            edition_id=next_edition_id,
            policy_payload=active.policy_payload,
            expected_version=active.version,
            breaker_overlay=overlay,
            created_ts=cleared_at or active.created_ts,
        )

    def is_cache_key_current(self, edition_id: str, config_hash: str) -> bool:
        """Verify whether a downstream module's cached (edition_id, config_hash) is still fresh."""
        active = self._wal.get_active_edition()
        if active is None:
            return False
        return active.edition_id == edition_id and active.config_hash == config_hash
