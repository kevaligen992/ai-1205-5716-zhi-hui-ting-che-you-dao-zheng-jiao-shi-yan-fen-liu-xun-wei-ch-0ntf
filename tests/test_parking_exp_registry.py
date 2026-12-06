"""Independent unit tests for parking_exp_registry."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from parking_ab_arbiter.core import ParkingArbiterError
from parking_ab_arbiter.parking_exp_registry import (
    LayerDependencyNode,
    ParkingExpRegistryService,
)
from parking_ab_arbiter.parking_exp_registry.exp_wal import detect_layer_dependency_cycle


class TestParkingExpRegistry(unittest.TestCase):
    """Tests for SQLite WAL edition registry, optimistic locks, and DAG cycle detection."""

    def _policy(self, deps_a: list[str] | None = None, deps_b: list[str] | None = None) -> dict:
        return {
            "total_slots": 1000,
            "baseline_variant": "baseline_nearest_bay",
            "layers": [
                {
                    "layer_id": "lot_ranking_layer",
                    "salt": "salt_a",
                    "depends_on": deps_a or [],
                    "windows": [],
                },
                {
                    "layer_id": "guidance_price_layer",
                    "salt": "salt_b",
                    "depends_on": deps_b if deps_b is not None else ["lot_ranking_layer"],
                    "windows": [],
                },
            ],
            "override_rules": [],
        }

    def test_layer_dependency_cycle_detected_with_path(self) -> None:
        """Cyclic layer dependencies are detected and rejected before persisting."""
        nodes = [
            LayerDependencyNode("lot_ranking_layer", ("guidance_price_layer",)),
            LayerDependencyNode("guidance_price_layer", ("ev_bay_priority_layer",)),
            LayerDependencyNode("ev_bay_priority_layer", ("lot_ranking_layer",)),
        ]
        cycle = detect_layer_dependency_cycle(nodes)
        self.assertEqual(cycle[0], cycle[-1])
        self.assertEqual(len(cycle), 4)

        with tempfile.TemporaryDirectory() as tmp:
            svc = ParkingExpRegistryService(db_path=Path(tmp) / "reg.db")
            with self.assertRaises(ParkingArbiterError) as ctx:
                svc.publish_edition("ed-cyc", self._policy(deps_a=["guidance_price_layer"]))
            self.assertEqual(ctx.exception.code, "LAYER_DEPENDENCY_CYCLE")

    def test_publish_edition_wal_persistence_and_reload(self) -> None:
        """Published edition survives closing and reopening SQLite WAL store."""
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "reg.db"
            svc1 = ParkingExpRegistryService(db_path=db_file)
            res = svc1.publish_edition("ed-1", self._policy())
            self.assertEqual(res.status_code, "EDITION_COMMITTED")
            self.assertEqual(res.edition.version, 1)

            svc2 = ParkingExpRegistryService(db_path=db_file)
            active = svc2.get_active_edition()
            self.assertIsNotNone(active)
            self.assertEqual(active.edition_id, "ed-1")
            self.assertEqual(active.config_hash, res.edition.config_hash)

    def test_stale_expected_version_rejected_optimistic_lock(self) -> None:
        """Publishing with stale expected_version raises STALE_EDITION_VERSION."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = ParkingExpRegistryService(db_path=Path(tmp) / "reg.db")
            svc.publish_edition("ed-1", self._policy())
            svc.publish_edition("ed-2", self._policy(), expected_version=1)
            with self.assertRaises(ParkingArbiterError) as ctx:
                svc.publish_edition("ed-3", self._policy(), expected_version=1)
            self.assertEqual(ctx.exception.code, "STALE_EDITION_VERSION")

    def test_breaker_overlay_changes_config_hash_and_invalidates_old_key(self) -> None:
        """Applying breaker override produces a new config_hash and rejects old cache key."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = ParkingExpRegistryService(db_path=Path(tmp) / "reg.db")
            base = svc.publish_edition("ed-1", self._policy()).edition
            self.assertTrue(svc.is_cache_key_current(base.edition_id, base.config_hash))

            brk = svc.apply_breaker_override(("garage_plaza_b",), reason="queue_jam_surge", tripped_at=2000)
            self.assertNotEqual(brk.edition.config_hash, base.config_hash)
            self.assertTrue(brk.edition.breaker_overlay.tripped)
            self.assertFalse(svc.is_cache_key_current(base.edition_id, base.config_hash))
            self.assertTrue(svc.is_cache_key_current(brk.edition.edition_id, brk.edition.config_hash))

            rec = svc.clear_breaker_override(cleared_at=2500)
            self.assertFalse(rec.edition.breaker_overlay.tripped)
            self.assertEqual(len(svc.list_editions()), 3)

    def test_idempotent_replay_and_conflicting_edition_id(self) -> None:
        """Re-committing same edition_id & payload is idempotent; mutating payload conflicts."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = ParkingExpRegistryService(db_path=Path(tmp) / "reg.db")
            p1 = self._policy()
            first = svc.publish_edition("ed-same", p1)
            replay = svc.publish_edition("ed-same", p1)
            self.assertEqual(replay.status_code, "EDITION_IDEMPOTENT_REPLAY")
            self.assertEqual(first.edition.config_hash, replay.edition.config_hash)

            p2 = self._policy()
            p2["total_slots"] = 500
            with self.assertRaises(ParkingArbiterError) as ctx:
                svc.publish_edition("ed-same", p2)
            self.assertEqual(ctx.exception.code, "EDITION_ID_CONFLICT")

    def test_unknown_layer_dependency_rejected(self) -> None:
        """Layer depending on non-existent layer raises UNKNOWN_LAYER_DEPENDENCY."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = ParkingExpRegistryService(db_path=Path(tmp) / "reg.db")
            with self.assertRaises(ParkingArbiterError) as ctx:
                svc.publish_edition("ed-bad-dep", self._policy(deps_b=["missing_layer"]))
            self.assertEqual(ctx.exception.code, "UNKNOWN_LAYER_DEPENDENCY")


if __name__ == "__main__":
    unittest.main()
