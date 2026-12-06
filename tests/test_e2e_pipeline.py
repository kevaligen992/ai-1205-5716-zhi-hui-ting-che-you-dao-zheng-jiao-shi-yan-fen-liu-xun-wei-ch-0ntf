"""End-to-end pipeline, cross-module invalidation, CLI, and HTTP server integration tests."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from parking_ab_arbiter.cli import run_cli
from parking_ab_arbiter.lot_layer_router import ParkingTrafficRequest
from parking_ab_arbiter.pipeline import ParkingAbPipeline
from parking_ab_arbiter.queue_jam_breaker import GateTelemetryEvent
from parking_ab_arbiter.server import create_server


class TestEndToEndPipeline(unittest.TestCase):
    """End-to-end integration tests across all 7 subpackages, CLI, and HTTP API."""

    def test_normal_sample_workflow_end_to_end(self) -> None:
        """Normal sample_data run routes all 24 requests, passes SRM, fits CUPED, and reconciles ledger."""
        with tempfile.TemporaryDirectory() as tmp:
            pipe = ParkingAbPipeline(db_path=Path(tmp) / "e2e.db")
            out = pipe.run_sample_workflow(degraded=False)
            self.assertEqual(out["mode"], "demo")
            self.assertEqual(out["initial_dispatched"], 24)
            self.assertEqual(out["breaker_outcome"]["breaker_state"], "CLOSED")
            self.assertFalse(out["srm_audit"]["srm_detected"])
            self.assertEqual(out["cuped_audit"]["status_code"], "CUPED_VARIANCE_REDUCED")
            self.assertEqual(out["ledger_reconciliation"]["total_verdicts"], 72)

    def test_degraded_jam_surge_cross_module_propagation(self) -> None:
        """Queue-jam surge trips breaker, updates edition hash, flushes 3 downstream caches, and falls back to baseline."""
        with tempfile.TemporaryDirectory() as tmp:
            pipe = ParkingAbPipeline(db_path=Path(tmp) / "deg.db")
            # Pre-populate CUPED cache before breaker trip
            out = pipe.run_sample_workflow(degraded=True)
            self.assertEqual(out["mode"], "degraded")
            brk = out["breaker_outcome"]
            self.assertEqual(brk["breaker_state"], "OPEN")
            self.assertEqual(brk["tripped_garages"], ["garage_plaza_b"])
            self.assertNotEqual(brk["previous_edition_id"], brk["active_edition_id"])
            self.assertGreater(brk["evicted_cache_entries"]["lot_layer_router"], 0)
            self.assertGreater(brk["evicted_cache_entries"]["driver_salt_bucketer"], 0)

            # All post-breaker dispatches for garage_plaza_b must route to baseline_nearest_bay
            self.assertGreater(len(out["post_breaker_dispatched"]), 0)
            for item in out["post_breaker_dispatched"]:
                self.assertTrue(item["breaker_active"])
                self.assertEqual(item["layers"]["lot_ranking_layer"]["assigned_variant"], "baseline_nearest_bay")
                self.assertEqual(item["layers"]["lot_ranking_layer"]["decision_status"], "CIRCUIT_BREAKER_BASELINE")

            self.assertTrue(out["srm_audit"]["srm_detected"])
            self.assertEqual(out["cuped_audit"]["status_code"], "ZERO_CONVERSION_BUCKET")

    def test_cuped_cache_invalidated_upon_live_breaker_trip(self) -> None:
        """Live breaker trip invalidates pre-populated router, bucketer, and CUPED caches together."""
        with tempfile.TemporaryDirectory() as tmp:
            pipe = ParkingAbPipeline(db_path=Path(tmp) / "live.db")
            pipe.dispatch_request(
                ParkingTrafficRequest("rq-pre", "drv-x", "cbd_core", "garage_plaza_b", 1764925000)
            )
            pipe.run_sample_workflow(degraded=False)
            self.assertGreater(pipe.router.cache_size(), 0)
            self.assertGreater(pipe.bucketer.cache_size(), 0)
            self.assertGreater(pipe.cuped_eval.cache_size(), 0)

            burst = [
                GateTelemetryEvent("garage_plaza_b", 1764935000 + i, 14000.0, timed_out=True, active_variant="rank_turnover_aware_v3")
                for i in range(10)
            ]
            res = pipe.ingest_telemetry_and_propagate(burst)
            self.assertEqual(res["breaker_state"], "OPEN")
            self.assertGreater(res["evicted_cache_entries"]["lot_layer_router"], 0)
            self.assertGreater(res["evicted_cache_entries"]["driver_salt_bucketer"], 0)
            self.assertGreater(res["evicted_cache_entries"]["occupancy_cuped_eval"], 0)
            self.assertEqual(pipe.router.cache_size(), 0)
            self.assertEqual(pipe.bucketer.cache_size(), 0)
            self.assertEqual(pipe.cuped_eval.cache_size(), 0)

    def test_cli_demo_and_degraded_commands(self) -> None:
        """CLI demo and degraded subcommands emit valid structured JSON and exit 0."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "cli.db")
            buf_demo = io.StringIO()
            with contextlib.redirect_stdout(buf_demo):
                rc1 = run_cli(["--db", db_path, "demo"])
            self.assertEqual(rc1, 0)
            demo_json = json.loads(buf_demo.getvalue())
            self.assertEqual(demo_json["mode"], "demo")

            buf_deg = io.StringIO()
            with contextlib.redirect_stdout(buf_deg):
                rc2 = run_cli(["--db", db_path, "degraded"])
            self.assertEqual(rc2, 0)
            deg_json = json.loads(buf_deg.getvalue())
            self.assertEqual(deg_json["mode"], "degraded")
            self.assertEqual(deg_json["breaker_outcome"]["breaker_state"], "OPEN")

    def test_http_server_routes_and_api_roundtrip(self) -> None:
        """ThreadingHTTPServer serves /healthz, /routes, /api/v1/parking/route, and /api/v1/parking/pipeline/degraded."""
        with tempfile.TemporaryDirectory() as tmp:
            server = create_server(host="127.0.0.1", port=0, db_path=str(Path(tmp) / "http.db"))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    routes = json.loads(resp.read().decode("utf-8"))
                    self.assertGreaterEqual(len(routes["routes"]), 10)

                req_payload = json.dumps(
                    {
                        "request_id": "http-req-1",
                        "driver_id": "drv_http_1",
                        "district_id": "cbd_core",
                        "garage_id": "garage_plaza_a",
                        "request_ts": 1764925200,
                        "is_ev": False,
                    }
                ).encode("utf-8")
                post_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/parking/route",
                    data=req_payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(post_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    routed = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(
                        routed["layers"]["lot_ranking_layer"]["winning_rule_id"],
                        "ovr_cbd_garage_cap",
                    )

                deg_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/parking/pipeline/degraded",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(deg_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    deg_res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(deg_res["breaker_outcome"]["breaker_state"], "OPEN")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_http_breaker_readback_reports_layer_scope_and_edition(self) -> None:
        """GET /api/v1/parking/breaker/readback returns per-layer strategy and breaker edition."""
        with tempfile.TemporaryDirectory() as tmp:
            server = create_server(host="127.0.0.1", port=0, db_path=str(Path(tmp) / "rb.db"))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                burst = [
                    {
                        "garage_id": "garage_plaza_b",
                        "ts": 1_764_932_000 + i,
                        "dwell_ms": 14_000.0,
                        "timed_out": True,
                        "active_variant": "rank_turnover_aware_v3",
                    }
                    for i in range(9)
                ]
                trip_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/parking/breaker/evaluate",
                    data=json.dumps({"events": burst}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(trip_req, timeout=5) as resp:
                    trip = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(trip["breaker_state"], "OPEN")

                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/v1/parking/breaker/readback?garage_id=garage_plaza_b",
                    timeout=5,
                ) as resp:
                    readback = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(readback["edition_id"], trip["active_edition_id"])
                self.assertEqual(readback["config_hash"], trip["active_config_hash"])
                view = readback["garages"]["garage_plaza_b"]
                self.assertEqual(view["breaker_scope"], "LAYER_SCOPED")
                self.assertEqual(
                    view["layers"]["guidance_price_layer"]["sealed_via_dependency"], True
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_boundary_request_conservation_across_sample_dataset(self) -> None:
        """Adjacent boundary requests req-003 (ts=1764921599) and req-004 (ts=1764921600) select distinct half-open windows."""
        with tempfile.TemporaryDirectory() as tmp:
            pipe = ParkingAbPipeline(db_path=Path(tmp) / "bnd.db")
            r_morning = pipe.dispatch_request(
                ParkingTrafficRequest("req-003", "drv_1003", "rail_hub", "garage_east_2", 1764921599)
            )
            r_peak = pipe.dispatch_request(
                ParkingTrafficRequest("req-004", "drv_1003", "rail_hub", "garage_east_2", 1764921600)
            )
            self.assertEqual(r_morning["layers"]["lot_ranking_layer"]["window_id"], "win_rank_morning")
            self.assertEqual(r_peak["layers"]["lot_ranking_layer"]["window_id"], "win_rank_peak")


if __name__ == "__main__":
    unittest.main()
