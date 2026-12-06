"""Command-line interface for parking A/B arbiter workflows and diagnostics."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from typing import Any

from parking_ab_arbiter.core import ParkingArbiterError
from parking_ab_arbiter.lot_layer_router import ParkingTrafficRequest
from parking_ab_arbiter.parking_srm_checker import BucketObservation
from parking_ab_arbiter.pipeline import ParkingAbPipeline


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser with structured subcommands."""
    parser = argparse.ArgumentParser(
        prog="parking-ab-arbiter",
        description="Smart parking guidance orthogonal A/B routing and congestion breaker CLI.",
    )
    parser.add_argument("--config", default=None, help="Path to policy JSON config.")
    parser.add_argument("--db", default=None, help="Path to SQLite WAL database file.")

    subparsers = parser.add_subparsers(dest="command", required=True)

    demo_p = subparsers.add_parser("demo", help="Run normal end-to-end sample workflow.")
    demo_p.add_argument("--sample-dir", default=None, help="Directory containing sample JSONs.")

    deg_p = subparsers.add_parser(
        "degraded", help="Run degraded queue-jam surge & SRM/zero-conversion fallback workflow."
    )
    deg_p.add_argument("--sample-dir", default=None, help="Directory containing sample JSONs.")

    route_p = subparsers.add_parser("route", help="Route a single parking guidance request.")
    route_p.add_argument("--request-id", required=True)
    route_p.add_argument("--driver-id", required=True)
    route_p.add_argument("--district-id", required=True)
    route_p.add_argument("--garage-id", required=True)
    route_p.add_argument("--ts", type=int, required=True)
    route_p.add_argument("--ev", action="store_true")

    srm_p = subparsers.add_parser("srm", help="Run SRM chi-square check on variant counts.")
    srm_p.add_argument("--layer-id", default="lot_ranking_layer")
    srm_p.add_argument(
        "--counts",
        required=True,
        help="Comma-separated variant:observed:weight entries, e.g. a:500:0.5,b:500:0.5",
    )

    ledger_p = subparsers.add_parser("ledger", help="Inspect ledger reconciliation summary.")
    ledger_p.add_argument("--limit", type=int, default=20)

    readback_p = subparsers.add_parser(
        "readback",
        help="Read back effective per-layer strategies and breaker edition/version.",
    )
    readback_p.add_argument(
        "--garage-id",
        default=None,
        help="Optional garage id; defaults to every garage currently carrying a breaker overlay.",
    )

    serve_p = subparsers.add_parser("serve", help="Start HTTP API server.")
    serve_p.add_argument("--host", default="0.0.0.0")
    serve_p.add_argument("--port", type=int, default=8000)

    return parser


def _parse_srm_counts(raw: str) -> list[BucketObservation]:
    items: list[BucketObservation] = []
    for chunk in raw.split(","):
        parts = [p.strip() for p in chunk.split(":")]
        if len(parts) != 3:
            raise ParkingArbiterError(
                "INVALID_SRM_ARG",
                f"Expected variant:observed:weight entry, got '{chunk}'.",
            )
        items.append(
            BucketObservation(
                variant_id=parts[0],
                observed_count=int(parts[1]),
                expected_weight=float(parts[2]),
            )
        )
    return items


def run_cli(argv: list[str] | None = None) -> int:
    """Execute CLI subcommand and emit JSON output to stdout."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        from parking_ab_arbiter.server import serve_forever

        serve_forever(host=args.host, port=args.port, config_path=args.config, db_path=args.db)
        return 0

    pipeline = ParkingAbPipeline(policy_path=args.config, db_path=args.db)
    payload: dict[str, Any]

    if args.command == "demo":
        payload = pipeline.run_sample_workflow(sample_dir=args.sample_dir, degraded=False)
    elif args.command == "degraded":
        payload = pipeline.run_sample_workflow(sample_dir=args.sample_dir, degraded=True)
    elif args.command == "route":
        req = ParkingTrafficRequest(
            request_id=args.request_id,
            driver_id=args.driver_id,
            district_id=args.district_id,
            garage_id=args.garage_id,
            request_ts=args.ts,
            is_ev=args.ev,
        )
        payload = pipeline.dispatch_request(req)
    elif args.command == "srm":
        observations = _parse_srm_counts(args.counts)
        report = pipeline.run_srm_audit(layer_id=args.layer_id, observations=observations)
        payload = asdict(report)
    elif args.command == "ledger":
        payload = {
            "reconciliation": asdict(pipeline.ledger.reconcile()),
            "recent": pipeline.ledger.list_recent(limit=args.limit),
        }
    elif args.command == "readback":
        payload = pipeline.readback_layer_strategies(garage_id=args.garage_id)
    else:
        parser.error(f"Unknown command: {args.command}")
        return 2

    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def main() -> None:
    """CLI entrypoint."""
    try:
        code = run_cli()
    except ParkingArbiterError as exc:
        print(json.dumps({"error": exc.code, "message": exc.message}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    sys.exit(code)


if __name__ == "__main__":
    main()
