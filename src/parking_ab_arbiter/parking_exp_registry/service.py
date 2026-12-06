"""Public facade service for experiment edition lifecycle and breaker propagation."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from parking_ab_arbiter.core import ParkingArbiterError

from .contracts import (
    BreakerOverlayState,
    EditionCommitResult,
    ExperimentEditionSnapshot,
    GarageBreakerOverlay,
)
from .exp_wal import ExperimentWalStore

_BREAKER_SUFFIX_MARKERS = ("-brk-v", "-rec-v")


def _root_edition_id(edition_id: str) -> str:
    """Strip prior breaker/recovery suffixes so repeated trips keep short ids."""
    root = edition_id
    while True:
        stripped = root
        for marker in _BREAKER_SUFFIX_MARKERS:
            idx = stripped.find(marker)
            if idx != -1:
                stripped = stripped[:idx]
        if stripped == root:
            return root
        root = stripped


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

    # ------------------------------------------------------------- legacy shim
    def apply_breaker_override(
        self,
        affected_garages: tuple[str, ...],
        reason: str,
        forced_baseline: str | None = None,
        tripped_at: int = 0,
    ) -> EditionCommitResult:
        """Commit a garage-wide fallback edition (legacy whole-garage overlay path)."""
        active = self._require_active_edition()
        baseline = forced_baseline or active.baseline_variant
        overlays = tuple(
            GarageBreakerOverlay(
                garage_id=garage_id,
                state="OPEN",
                breaker_scope="GARAGE_WIDE",
                sealed_layers=(),
                origin_layer=None,
                forced_baseline=baseline,
                reason=reason,
                tripped_at=tripped_at,
            )
            for garage_id in sorted(set(affected_garages))
        )
        return self._commit_overlay(
            active=active,
            garage_overlays=overlays,
            reason=reason,
            tripped_at=tripped_at,
            edition_suffix="brk",
        )

    def clear_breaker_override(self, cleared_at: int = 0) -> EditionCommitResult:
        """Commit a fully recovered edition with every breaker overlay cleared."""
        active = self._require_active_edition()
        overlay = BreakerOverlayState(
            tripped=False,
            affected_garages=(),
            forced_baseline=active.baseline_variant,
            reason="breaker_recovered",
            tripped_at=0,
            garage_overlays=(),
        )
        next_edition_id = f"{_root_edition_id(active.edition_id)}-rec-v{active.version + 1}"
        return self._wal.commit_edition(
            edition_id=next_edition_id,
            policy_payload=active.policy_payload,
            expected_version=active.version,
            breaker_overlay=overlay,
            created_ts=cleared_at or active.created_ts,
        )

    # ----------------------------------------------------- multi-garage overlays
    def sync_garage_breaker_overlays(
        self,
        runtimes: Mapping[str, Any],
        reason: str,
        event_ts: int = 0,
    ) -> EditionCommitResult:
        """Rebuild the durable overlay set from per-garage breaker runtimes.

        Only garages still in OPEN/HALF_OPEN remain sealed; recovering one
        garage never clears overlays of other garages that remain tripped, so
        concurrent breaker handling never causes cross-garage collective
        punishment or accidental un-sealing.
        """
        active = self._require_active_edition()
        overlays: list[GarageBreakerOverlay] = []
        for garage_id in sorted(runtimes):
            runtime = runtimes[garage_id]
            if getattr(runtime, "state", "CLOSED") == "CLOSED":
                continue
            overlays.append(
                GarageBreakerOverlay(
                    garage_id=garage_id,
                    state=runtime.state,
                    breaker_scope=runtime.breaker_scope,
                    sealed_layers=tuple(runtime.sealed_layers),
                    origin_layer=runtime.origin_layer,
                    forced_baseline=active.baseline_variant,
                    reason=getattr(runtime, "reason", reason),
                    tripped_at=runtime.tripped_at,
                )
            )

        suffix = "brk" if overlays else "rec"
        return self._commit_overlay(
            active=active,
            garage_overlays=tuple(overlays),
            reason=reason,
            tripped_at=event_ts,
            edition_suffix=suffix,
        )

    def _commit_overlay(
        self,
        active: ExperimentEditionSnapshot,
        garage_overlays: tuple[GarageBreakerOverlay, ...],
        reason: str,
        tripped_at: int,
        edition_suffix: str,
    ) -> EditionCommitResult:
        affected = tuple(sorted(overlay.garage_id for overlay in garage_overlays))
        earliest_trip = min(
            (overlay.tripped_at for overlay in garage_overlays if overlay.tripped_at > 0),
            default=tripped_at,
        )
        overlay = BreakerOverlayState(
            tripped=bool(garage_overlays),
            affected_garages=affected,
            forced_baseline=active.baseline_variant,
            reason=reason,
            tripped_at=earliest_trip,
            garage_overlays=garage_overlays,
        )
        next_edition_id = (
            f"{_root_edition_id(active.edition_id)}-{edition_suffix}-v{active.version + 1}"
        )
        return self._wal.commit_edition(
            edition_id=next_edition_id,
            policy_payload=active.policy_payload,
            expected_version=active.version,
            breaker_overlay=overlay,
            created_ts=tripped_at or active.created_ts,
        )

    def _require_active_edition(self) -> ExperimentEditionSnapshot:
        active = self._wal.get_active_edition()
        if active is None:
            raise ParkingArbiterError(
                "NO_ACTIVE_EDITION",
                "Cannot apply circuit-breaker override without an active edition.",
            )
        return active

    def is_cache_key_current(self, edition_id: str, config_hash: str) -> bool:
        """Verify whether a downstream module's cached (edition_id, config_hash) is still fresh."""
        active = self._wal.get_active_edition()
        if active is None:
            return False
        return active.edition_id == edition_id and active.config_hash == config_hash
