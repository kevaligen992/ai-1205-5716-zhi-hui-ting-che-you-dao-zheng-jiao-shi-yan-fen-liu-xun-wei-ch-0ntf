"""Independent unit tests for parking_ab_ledger."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from parking_ab_arbiter.core import ParkingArbiterError, resolve_writable_data_dir
from parking_ab_arbiter.parking_ab_ledger import (
    BreakerFallbackEntry,
    EvaluationAuditEntry,
    ParkingAbLedgerService,
    RoutingVerdictEntry,
)


class TestParkingAbLedger(unittest.TestCase):
    """Tests for SQLite WAL append-only ledger, idempotent replay, and reconciliation."""

    def test_append_verdicts_and_idempotent_replay(self) -> None:
        """Identical verdict replays cleanly; mutated payload for same key raises conflict."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = ParkingAbLedgerService(db_path=Path(tmp) / "ledger.db")
            entry = RoutingVerdictEntry(
                request_id="req-1",
                driver_id="drv-1",
                district_id="cbd_core",
                garage_id="garage_a",
                edition_id="ed-1",
                config_hash="h1",
                layer_id="lot_ranking_layer",
                assigned_variant="rank_v2",
                slot_index=412,
                decision_status="SCHEDULED_EXPERIMENT_SPLIT",
                breaker_active=False,
                ts=1764925000,
            )
            self.assertEqual(svc.record_verdict(entry), "APPENDED")
            self.assertEqual(svc.record_verdict(entry), "REPLAY_IDEMPOTENT")

            conflicting = RoutingVerdictEntry(
                request_id="req-1",
                driver_id="drv-1",
                district_id="cbd_core",
                garage_id="garage_a",
                edition_id="ed-1",
                config_hash="h1",
                layer_id="lot_ranking_layer",
                assigned_variant="baseline_nearest_bay",
                slot_index=412,
                decision_status="CIRCUIT_BREAKER_BASELINE",
                breaker_active=True,
                ts=1764925000,
            )
            with self.assertRaises(ParkingArbiterError) as ctx:
                svc.record_verdict(conflicting)
            self.assertEqual(ctx.exception.code, "LEDGER_VERDICT_CONFLICT")

    def test_breaker_event_and_eval_audit_persistence(self) -> None:
        """Breaker fallback events and SRM/CUPED audits persist and replay idempotently."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = ParkingAbLedgerService(db_path=Path(tmp) / "ledger.db")
            brk = BreakerFallbackEntry(
                event_key="brk-001",
                edition_id="ed-2",
                config_hash="h2",
                breaker_state="OPEN",
                affected_garages=("garage_plaza_b",),
                forced_baseline="baseline_nearest_bay",
                trigger_reason="queue_jam_surge:garage_plaza_b",
                invalidated_modules=("lot_layer_router", "driver_salt_bucketer", "occupancy_cuped_eval"),
                ts=1764932090,
            )
            self.assertEqual(svc.record_breaker_event(brk), "APPENDED")
            self.assertEqual(svc.record_breaker_event(brk), "REPLAY_IDEMPOTENT")

            srm_audit = EvaluationAuditEntry(
                audit_key="srm-001",
                audit_kind="SRM",
                edition_id="ed-2",
                config_hash="h2",
                layer_id="lot_ranking_layer",
                status_code="SRM_ALERT_DETECTED",
                primary_metric=124.5,
                p_or_z_value=1e-12,
                payload={"chi2": 124.5},
                ts=1764932100,
            )
            cuped_audit = EvaluationAuditEntry(
                audit_key="cuped-001",
                audit_kind="CUPED",
                edition_id="ed-2",
                config_hash="h2",
                layer_id="lot_ranking_layer",
                status_code="CUPED_VARIANCE_REDUCED",
                primary_metric=-120.4,
                p_or_z_value=-3.4,
                payload={"cuped_lift": -120.4},
                ts=1764932105,
            )
            self.assertEqual(svc.record_eval_audit(srm_audit), "APPENDED")
            self.assertEqual(svc.record_eval_audit(cuped_audit), "APPENDED")

            recent = svc.list_recent(limit=10)
            self.assertEqual(len(recent["breaker_events"]), 1)
            self.assertEqual(len(recent["eval_audits"]), 2)

    def test_reconcile_writes_atomic_json_snapshot(self) -> None:
        """Ledger reconciliation summarizes variant counts and writes atomic JSON snapshot."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = ParkingAbLedgerService(db_path=Path(tmp) / "ledger.db")
            svc.record_verdict(
                RoutingVerdictEntry("r1", "d1", "cbd", "g1", "ed-1", "h1", "lot_ranking_layer", "rank_v2", 10, "SCHEDULED_EXPERIMENT_SPLIT", False, 100)
            )
            svc.record_verdict(
                RoutingVerdictEntry("r2", "d2", "cbd", "g1", "ed-2", "h2", "lot_ranking_layer", "baseline_nearest_bay", 20, "CIRCUIT_BREAKER_BASELINE", True, 200)
            )
            summary = svc.reconcile()
            self.assertEqual(summary.total_verdicts, 2)
            self.assertEqual(summary.breaker_forced_verdicts, 1)
            self.assertEqual(summary.distinct_editions, ("ed-1", "ed-2"))
            snap_data = json.loads(Path(summary.snapshot_path).read_text(encoding="utf-8"))
            self.assertEqual(snap_data["total_verdicts"], 2)

    def test_conflicting_breaker_and_audit_keys_raise(self) -> None:
        """Mutating breaker or audit entry under existing key raises explicit conflict errors."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = ParkingAbLedgerService(db_path=Path(tmp) / "ledger.db")
            svc.record_breaker_event(
                BreakerFallbackEntry("k1", "ed-1", "h1", "OPEN", ("g1",), "base", "jam", ("lot_layer_router",), 10)
            )
            with self.assertRaises(ParkingArbiterError) as ctx1:
                svc.record_breaker_event(
                    BreakerFallbackEntry("k1", "ed-1", "h1", "CLOSED", (), "base", "clear", (), 11)
                )
            self.assertEqual(ctx1.exception.code, "LEDGER_BREAKER_CONFLICT")

            svc.record_eval_audit(
                EvaluationAuditEntry("a1", "SRM", "ed-1", "h1", "l1", "SRM_BALANCED_OK", 0.5, 0.7, {}, 10)
            )
            with self.assertRaises(ParkingArbiterError) as ctx2:
                svc.record_eval_audit(
                    EvaluationAuditEntry("a1", "SRM", "ed-1", "h1", "l1", "SRM_ALERT_DETECTED", 99.0, 0.0, {}, 10)
                )
            self.assertEqual(ctx2.exception.code, "LEDGER_AUDIT_CONFLICT")

    def test_readonly_directory_falls_back_to_writable_temp(self) -> None:
        """Read-only target directory falls back automatically to writable temp directory."""
        with tempfile.TemporaryDirectory() as tmp:
            ro_dir = Path(tmp) / "readonly_mount"
            ro_dir.mkdir()
            os.chmod(ro_dir, 0o555)
            blocker_file = Path(tmp) / "readonly_file_sentinel"
            blocker_file.write_text("sentinel", encoding="utf-8")
            try:
                resolved_blocked = resolve_writable_data_dir(blocker_file / "nested")
                self.assertTrue(resolved_blocked.exists())
                self.assertNotEqual(resolved_blocked, blocker_file / "nested")

                resolved = resolve_writable_data_dir(ro_dir / "nested")
                self.assertTrue(resolved.exists())
                if os.geteuid() != 0:
                    self.assertNotEqual(resolved, ro_dir / "nested")
            finally:
                os.chmod(ro_dir, 0o755)

    def test_reopen_ledger_retains_wal_history(self) -> None:
        """Re-instantiating ParkingAbLedgerService preserves prior WAL transactions."""
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "ledger.db"
            svc1 = ParkingAbLedgerService(db_path=db_file)
            svc1.record_verdict(
                RoutingVerdictEntry("r9", "d9", "tech", "g9", "ed-9", "h9", "lot_ranking_layer", "rank_v3", 99, "SCHEDULED_EXPERIMENT_SPLIT", False, 900)
            )
            svc2 = ParkingAbLedgerService(db_path=db_file)
            summary = svc2.reconcile()
            self.assertEqual(summary.total_verdicts, 1)
            self.assertEqual(summary.variant_distribution["rank_v3"], 1)


if __name__ == "__main__":
    unittest.main()
