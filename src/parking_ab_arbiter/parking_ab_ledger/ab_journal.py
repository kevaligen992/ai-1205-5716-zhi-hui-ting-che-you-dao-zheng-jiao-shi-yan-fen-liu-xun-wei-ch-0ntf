"""SQLite WAL append-only ledger store with idempotent replay and atomic snapshots."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from parking_ab_arbiter.core import (
    ParkingArbiterError,
    ParkingSQLiteStore,
    atomic_write_json,
    compute_config_hash,
)

from .contracts import (
    BreakerFallbackEntry,
    EvaluationAuditEntry,
    LedgerReconciliationSummary,
    RoutingVerdictEntry,
)


class ParkingAbJournal:
    """WAL-backed append-only ledger for routing verdicts, breaker trips, and audits."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.store = ParkingSQLiteStore(db_path=db_path, db_name="parking_ab.db")
        self.snapshot_path = self.store.db_path.parent / "ab_ledger_snapshot.json"
        self._init_schema()

    def _init_schema(self) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ab_routing_verdicts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    verdict_key TEXT NOT NULL UNIQUE,
                    digest TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    driver_id TEXT NOT NULL,
                    district_id TEXT NOT NULL,
                    garage_id TEXT NOT NULL,
                    edition_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    layer_id TEXT NOT NULL,
                    assigned_variant TEXT NOT NULL,
                    slot_index INTEGER NOT NULL,
                    decision_status TEXT NOT NULL,
                    breaker_active INTEGER NOT NULL,
                    ts INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ab_breaker_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_key TEXT NOT NULL UNIQUE,
                    digest TEXT NOT NULL,
                    edition_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    breaker_state TEXT NOT NULL,
                    affected_garages_json TEXT NOT NULL,
                    forced_baseline TEXT NOT NULL,
                    trigger_reason TEXT NOT NULL,
                    invalidated_modules_json TEXT NOT NULL,
                    ts INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ab_eval_audits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    audit_key TEXT NOT NULL UNIQUE,
                    digest TEXT NOT NULL,
                    audit_kind TEXT NOT NULL,
                    edition_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    layer_id TEXT NOT NULL,
                    status_code TEXT NOT NULL,
                    primary_metric REAL NOT NULL,
                    p_or_z_value REAL NOT NULL,
                    payload_json TEXT NOT NULL,
                    ts INTEGER NOT NULL
                );
                """
            )

    def append_verdict(self, entry: RoutingVerdictEntry) -> str:
        """Append a routing verdict idempotently; reject conflicting mutation."""
        verdict_key = f"{entry.request_id}|{entry.layer_id}|{entry.edition_id}|{entry.config_hash}"
        digest = compute_config_hash(
            {
                "driver_id": entry.driver_id,
                "garage_id": entry.garage_id,
                "assigned_variant": entry.assigned_variant,
                "slot_index": entry.slot_index,
                "decision_status": entry.decision_status,
                "breaker_active": entry.breaker_active,
            }
        )
        with self.store.transaction() as conn:
            existing = conn.execute(
                "SELECT digest FROM ab_routing_verdicts WHERE verdict_key = ?",
                (verdict_key,),
            ).fetchone()
            if existing is not None:
                if existing["digest"] == digest:
                    return "REPLAY_IDEMPOTENT"
                raise ParkingArbiterError(
                    "LEDGER_VERDICT_CONFLICT",
                    f"Conflicting verdict payload for key '{verdict_key}'.",
                )
            conn.execute(
                """
                INSERT INTO ab_routing_verdicts (
                    verdict_key, digest, request_id, driver_id, district_id, garage_id,
                    edition_id, config_hash, layer_id, assigned_variant, slot_index,
                    decision_status, breaker_active, ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    verdict_key,
                    digest,
                    entry.request_id,
                    entry.driver_id,
                    entry.district_id,
                    entry.garage_id,
                    entry.edition_id,
                    entry.config_hash,
                    entry.layer_id,
                    entry.assigned_variant,
                    entry.slot_index,
                    entry.decision_status,
                    1 if entry.breaker_active else 0,
                    entry.ts,
                ),
            )
            return "APPENDED"

    def append_breaker_event(self, entry: BreakerFallbackEntry) -> str:
        """Append a circuit-breaker transition event idempotently."""
        digest = compute_config_hash(
            {
                "edition_id": entry.edition_id,
                "config_hash": entry.config_hash,
                "breaker_state": entry.breaker_state,
                "affected_garages": list(entry.affected_garages),
                "forced_baseline": entry.forced_baseline,
            }
        )
        with self.store.transaction() as conn:
            existing = conn.execute(
                "SELECT digest FROM ab_breaker_events WHERE event_key = ?",
                (entry.event_key,),
            ).fetchone()
            if existing is not None:
                if existing["digest"] == digest:
                    return "REPLAY_IDEMPOTENT"
                raise ParkingArbiterError(
                    "LEDGER_BREAKER_CONFLICT",
                    f"Conflicting breaker event payload for key '{entry.event_key}'.",
                )
            conn.execute(
                """
                INSERT INTO ab_breaker_events (
                    event_key, digest, edition_id, config_hash, breaker_state,
                    affected_garages_json, forced_baseline, trigger_reason,
                    invalidated_modules_json, ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.event_key,
                    digest,
                    entry.edition_id,
                    entry.config_hash,
                    entry.breaker_state,
                    json.dumps(list(entry.affected_garages)),
                    entry.forced_baseline,
                    entry.trigger_reason,
                    json.dumps(list(entry.invalidated_modules)),
                    entry.ts,
                ),
            )
            return "APPENDED"

    def append_eval_audit(self, entry: EvaluationAuditEntry) -> str:
        """Append an SRM or CUPED audit record idempotently."""
        digest = compute_config_hash(
            {
                "audit_kind": entry.audit_kind,
                "edition_id": entry.edition_id,
                "config_hash": entry.config_hash,
                "layer_id": entry.layer_id,
                "status_code": entry.status_code,
                "primary_metric": round(entry.primary_metric, 10),
                "p_or_z_value": round(entry.p_or_z_value, 10),
            }
        )
        with self.store.transaction() as conn:
            existing = conn.execute(
                "SELECT digest FROM ab_eval_audits WHERE audit_key = ?",
                (entry.audit_key,),
            ).fetchone()
            if existing is not None:
                if existing["digest"] == digest:
                    return "REPLAY_IDEMPOTENT"
                raise ParkingArbiterError(
                    "LEDGER_AUDIT_CONFLICT",
                    f"Conflicting eval audit payload for key '{entry.audit_key}'.",
                )
            conn.execute(
                """
                INSERT INTO ab_eval_audits (
                    audit_key, digest, audit_kind, edition_id, config_hash, layer_id,
                    status_code, primary_metric, p_or_z_value, payload_json, ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.audit_key,
                    digest,
                    entry.audit_kind,
                    entry.edition_id,
                    entry.config_hash,
                    entry.layer_id,
                    entry.status_code,
                    entry.primary_metric,
                    entry.p_or_z_value,
                    json.dumps(entry.payload, sort_keys=True, ensure_ascii=False),
                    entry.ts,
                ),
            )
            return "APPENDED"

    def fetch_recent_records(self, limit: int = 50) -> dict[str, list[dict[str, Any]]]:
        """Fetch recent routing verdicts, breaker events, and evaluation audits."""
        conn = self.store.connect()
        try:
            verdicts = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM ab_routing_verdicts ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            ]
            breakers = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM ab_breaker_events ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            ]
            audits = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM ab_eval_audits ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            ]
            return {
                "verdicts": verdicts,
                "breaker_events": breakers,
                "eval_audits": audits,
            }
        finally:
            conn.close()

    def reconcile_and_snapshot(self) -> LedgerReconciliationSummary:
        """Compute ledger reconciliation counts and write atomic JSON snapshot."""
        conn = self.store.connect()
        try:
            total_verdicts = int(
                conn.execute("SELECT COUNT(*) FROM ab_routing_verdicts").fetchone()[0]
            )
            breaker_forced = int(
                conn.execute(
                    "SELECT COUNT(*) FROM ab_routing_verdicts WHERE breaker_active = 1"
                ).fetchone()[0]
            )
            breaker_events = int(
                conn.execute("SELECT COUNT(*) FROM ab_breaker_events").fetchone()[0]
            )
            srm_audits = int(
                conn.execute(
                    "SELECT COUNT(*) FROM ab_eval_audits WHERE audit_kind = 'SRM'"
                ).fetchone()[0]
            )
            cuped_audits = int(
                conn.execute(
                    "SELECT COUNT(*) FROM ab_eval_audits WHERE audit_kind = 'CUPED'"
                ).fetchone()[0]
            )
            ed_rows = conn.execute(
                "SELECT DISTINCT edition_id FROM ab_routing_verdicts ORDER BY edition_id ASC"
            ).fetchall()
            dist_rows = conn.execute(
                """
                SELECT assigned_variant, COUNT(*) AS cnt
                FROM ab_routing_verdicts
                GROUP BY assigned_variant
                ORDER BY assigned_variant ASC
                """
            ).fetchall()
        finally:
            conn.close()

        editions = tuple(str(r[0]) for r in ed_rows)
        variant_dist = {str(r[0]): int(r[1]) for r in dist_rows}
        payload = {
            "total_verdicts": total_verdicts,
            "breaker_forced_verdicts": breaker_forced,
            "breaker_events": breaker_events,
            "srm_audits": srm_audits,
            "cuped_audits": cuped_audits,
            "distinct_editions": list(editions),
            "variant_distribution": variant_dist,
        }
        written_path = atomic_write_json(self.snapshot_path, payload)
        self.snapshot_path = written_path
        return LedgerReconciliationSummary(
            total_verdicts=total_verdicts,
            breaker_forced_verdicts=breaker_forced,
            breaker_events=breaker_events,
            srm_audits=srm_audits,
            cuped_audits=cuped_audits,
            distinct_editions=editions,
            variant_distribution=variant_dist,
            snapshot_path=str(written_path),
        )
