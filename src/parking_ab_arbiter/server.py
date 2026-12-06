"""Stdlib ThreadingHTTPServer providing pure JSON API endpoints for parking A/B arbiter."""

from __future__ import annotations

import argparse
import json
import os
import threading
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from parking_ab_arbiter.core import ParkingArbiterError
from parking_ab_arbiter.driver_salt_bucketer import WeightedVariantInput
from parking_ab_arbiter.lot_layer_router import ParkingTrafficRequest
from parking_ab_arbiter.occupancy_cuped_eval import CupedObservationRecord
from parking_ab_arbiter.parking_srm_checker import BucketObservation
from parking_ab_arbiter.pipeline import ParkingAbPipeline
from parking_ab_arbiter.queue_jam_breaker import GateTelemetryEvent

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "module": "core", "description": "Service liveness and active edition hash"},
    {"method": "GET", "path": "/routes", "module": "core", "description": "Machine-readable API route index"},
    {"method": "GET", "path": "/api/v1/parking/registry/editions", "module": "parking_exp_registry", "description": "List WAL experiment editions"},
    {"method": "GET", "path": "/api/v1/parking/breaker/readback", "module": "queue_jam_breaker", "description": "Read back per-layer effective strategies and breaker edition/version"},
    {"method": "GET", "path": "/api/v1/parking/ledger/records", "module": "parking_ab_ledger", "description": "Fetch recent verdicts, breaker events, and reconciliation"},
    {"method": "POST", "path": "/api/v1/parking/route", "module": "lot_layer_router", "description": "Arbitrate orthogonal layer plan and salted bucket verdict"},
    {"method": "POST", "path": "/api/v1/parking/bucket", "module": "driver_salt_bucketer", "description": "Assign deterministic Hamilton-conserved salted slot"},
    {"method": "POST", "path": "/api/v1/parking/srm/check", "module": "parking_srm_checker", "description": "Evaluate SRM Chi-Square and LogSumExp stability"},
    {"method": "POST", "path": "/api/v1/parking/breaker/evaluate", "module": "queue_jam_breaker", "description": "Evaluate gate telemetry and propagate breaker invalidation"},
    {"method": "POST", "path": "/api/v1/parking/cuped/evaluate", "module": "occupancy_cuped_eval", "description": "Evaluate Welford CUPED lift without pre/post leakage"},
    {"method": "POST", "path": "/api/v1/parking/pipeline/run", "module": "pipeline", "description": "Execute normal sample_data end-to-end pipeline"},
    {"method": "POST", "path": "/api/v1/parking/pipeline/degraded", "module": "pipeline", "description": "Execute degraded queue-jam surge and fallback pipeline"},
]


class ParkingArbiterHTTPServer(ThreadingHTTPServer):
    """HTTP server holding a thread-safe ParkingAbPipeline instance."""

    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        pipeline: ParkingAbPipeline,
    ) -> None:
        self.pipeline = pipeline
        self.lock = threading.RLock()
        super().__init__(server_address, ParkingArbiterHandler)


class ParkingArbiterHandler(BaseHTTPRequestHandler):
    """JSON request handler for all parking A/B arbiter API routes."""

    server: ParkingArbiterHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length", "0")
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ParkingArbiterError("INVALID_CONTENT_LENGTH", "Content-Length must be an integer.") from exc
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ParkingArbiterError("INVALID_JSON_BODY", f"Malformed JSON payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ParkingArbiterError("INVALID_JSON_OBJECT", "Request body must be a JSON object.")
        return parsed

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            with self.server.lock:
                if path == "/healthz":
                    edition = self.server.pipeline.active_edition()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "status": "ok",
                            "service": "parking_ab_arbiter",
                            "edition_id": edition.edition_id,
                            "config_hash": edition.config_hash,
                            "breaker_tripped": edition.breaker_overlay.tripped,
                        },
                    )
                    return
                if path == "/routes":
                    self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
                    return
                if path == "/api/v1/parking/registry/editions":
                    editions = [asdict(ed) for ed in self.server.pipeline.registry.list_editions()]
                    self._send_json(HTTPStatus.OK, {"editions": editions})
                    return
                if path == "/api/v1/parking/breaker/readback":
                    query = urlparse(self.path).query
                    garage_id = None
                    if query:
                        params = dict(qc.split("=", 1) for qc in query.split("&") if "=" in qc)
                        garage_id = params.get("garage_id")
                    readback = self.server.pipeline.readback_layer_strategies(
                        garage_id=garage_id
                    )
                    self._send_json(HTTPStatus.OK, readback)
                    return
                if path == "/api/v1/parking/ledger/records":
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "reconciliation": asdict(self.server.pipeline.ledger.reconcile()),
                            "recent": self.server.pipeline.ledger.list_recent(limit=50),
                        },
                    )
                    return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})
        except ParkingArbiterError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": exc.code, "message": exc.message})
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "INTERNAL_ERROR", "message": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
            with self.server.lock:
                if path == "/api/v1/parking/route":
                    req = ParkingTrafficRequest(
                        request_id=str(body["request_id"]),
                        driver_id=str(body["driver_id"]),
                        district_id=str(body["district_id"]),
                        garage_id=str(body["garage_id"]),
                        request_ts=int(body["request_ts"]),
                        is_ev=bool(body.get("is_ev", False)),
                    )
                    result = self.server.pipeline.dispatch_request(req)
                    self._send_json(HTTPStatus.OK, result)
                    return

                if path == "/api/v1/parking/bucket":
                    edition = self.server.pipeline.active_edition()
                    variants = tuple(
                        WeightedVariantInput(
                            variant_id=str(v["variant_id"]),
                            weight=float(v["weight"]),
                        )
                        for v in body.get("variants", [])
                    )
                    assignment = self.server.pipeline.bucketer.assign_driver(
                        driver_id=str(body["driver_id"]),
                        edition_id=edition.edition_id,
                        config_hash=edition.config_hash,
                        layer_id=str(body["layer_id"]),
                        salt=str(body["salt"]),
                        variants=variants,
                        total_slots=int(body.get("total_slots", edition.total_slots)),
                    )
                    self._send_json(HTTPStatus.OK, asdict(assignment))
                    return

                if path == "/api/v1/parking/srm/check":
                    obs = [
                        BucketObservation(
                            variant_id=str(item["variant_id"]),
                            observed_count=int(item["observed_count"]),
                            expected_weight=(
                                float(item["expected_weight"])
                                if item.get("expected_weight") is not None
                                else None
                            ),
                            expected_logit=(
                                float(item["expected_logit"])
                                if item.get("expected_logit") is not None
                                else None
                            ),
                        )
                        for item in body.get("observations", [])
                    ]
                    report = self.server.pipeline.run_srm_audit(
                        layer_id=str(body.get("layer_id", "lot_ranking_layer")),
                        observations=obs,
                        ts=int(body.get("ts", 0)),
                    )
                    self._send_json(HTTPStatus.OK, asdict(report))
                    return

                if path == "/api/v1/parking/breaker/evaluate":
                    events = [
                        GateTelemetryEvent(
                            garage_id=str(ev["garage_id"]),
                            ts=int(ev["ts"]),
                            dwell_ms=float(ev["dwell_ms"]),
                            timed_out=bool(ev["timed_out"]),
                            active_variant=str(ev.get("active_variant", "unknown")),
                        )
                        for ev in body.get("events", [])
                    ]
                    res = self.server.pipeline.ingest_telemetry_and_propagate(
                        events=events,
                        now_ts=body.get("now_ts"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/v1/parking/cuped/evaluate":
                    records = [
                        CupedObservationRecord(
                            record_id=str(r["record_id"]),
                            driver_id=str(r["driver_id"]),
                            variant_id=str(r["variant_id"]),
                            period=str(r["period"]),
                            ts=int(r["ts"]),
                            pre_covariate_ms=float(r["pre_covariate_ms"]),
                            outcome_dwell_ms=float(r["outcome_dwell_ms"]),
                            converted=bool(r.get("converted", False)),
                        )
                        for r in body.get("records", [])
                    ]
                    cuped_res = self.server.pipeline.run_cuped_audit(
                        records=records,
                        layer_id=str(body.get("layer_id", "lot_ranking_layer")),
                        experiment_start_ts=int(body["experiment_start_ts"]),
                        control_variant=str(body["control_variant"]),
                        treatment_variant=str(body["treatment_variant"]),
                        ts=int(body.get("ts", 0)),
                    )
                    self._send_json(HTTPStatus.OK, asdict(cuped_res))
                    return

                if path == "/api/v1/parking/pipeline/run":
                    self._send_json(
                        HTTPStatus.OK,
                        self.server.pipeline.run_sample_workflow(degraded=False),
                    )
                    return

                if path == "/api/v1/parking/pipeline/degraded":
                    self._send_json(
                        HTTPStatus.OK,
                        self.server.pipeline.run_sample_workflow(degraded=True),
                    )
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})
        except KeyError as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "MISSING_REQUIRED_FIELD", "message": f"Missing field: {exc}"},
            )
        except ParkingArbiterError as exc:
            status = (
                HTTPStatus.CONFLICT
                if "CONFLICT" in exc.code or "STALE" in exc.code
                else HTTPStatus.BAD_REQUEST
            )
            self._send_json(status, {"error": exc.code, "message": exc.message})
        except Exception as exc:  # noqa: BLE001
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "INTERNAL_ERROR", "message": str(exc)},
            )


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    config_path: str | None = None,
    db_path: str | None = None,
) -> ParkingArbiterHTTPServer:
    """Create configured ThreadingHTTPServer instance."""
    pipeline = ParkingAbPipeline(policy_path=config_path, db_path=db_path)
    return ParkingArbiterHTTPServer((host, port), pipeline)


def serve_forever(
    host: str = "0.0.0.0",
    port: int = 8000,
    config_path: str | None = None,
    db_path: str | None = None,
) -> None:
    """Start HTTP server and block until interrupted."""
    server = create_server(host=host, port=port, config_path=config_path, db_path=db_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main() -> None:
    """Server CLI entrypoint."""
    parser = argparse.ArgumentParser(description="Parking A/B Arbiter HTTP Server")
    parser.add_argument("--host", default=os.environ.get("PARKING_AB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PARKING_AB_PORT", "8000")))
    parser.add_argument("--config", default=None)
    parser.add_argument("--db", default=None)
    args = parser.parse_args()
    serve_forever(host=args.host, port=args.port, config_path=args.config, db_path=args.db)


if __name__ == "__main__":
    main()
