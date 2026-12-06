"""Top-level orchestration pipeline coordinating all 7 parking A/B subsystems."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from parking_ab_arbiter.driver_salt_bucketer import (
    DriverBucketAssignment,
    DriverSaltBucketerService,
    WeightedVariantInput,
)
from parking_ab_arbiter.lot_layer_router import (
    LotLayerRouterService,
    ParkingTrafficRequest,
)
from parking_ab_arbiter.occupancy_cuped_eval import (
    CupedComparisonResult,
    CupedObservationRecord,
    OccupancyCupedEvalService,
)
from parking_ab_arbiter.parking_ab_ledger import (
    BreakerFallbackEntry,
    EvaluationAuditEntry,
    ParkingAbLedgerService,
    RoutingVerdictEntry,
)
from parking_ab_arbiter.parking_exp_registry import (
    ExperimentEditionSnapshot,
    ParkingExpRegistryService,
)
from parking_ab_arbiter.parking_srm_checker import (
    BucketObservation,
    ParkingSrmCheckerService,
    SrmAuditReport,
)
from parking_ab_arbiter.queue_jam_breaker import (
    BreakerEvaluationResult,
    BreakerThresholds,
    GateTelemetryEvent,
    QueueJamBreakerService,
)


def default_project_root() -> Path:
    """Locate project root containing configs/ and sample_data/."""
    return Path(__file__).resolve().parents[2]


def load_json_file(path: str | Path) -> dict[str, Any]:
    """Load UTF-8 JSON file into a dictionary."""
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


class ParkingAbPipeline:
    """Coordinates orthogonal routing, bucketing, SRM, queue breaker, CUPED, and ledger."""

    def __init__(
        self,
        policy_path: str | Path | None = None,
        db_path: str | Path | None = None,
        policy_payload: dict[str, Any] | None = None,
    ) -> None:
        root = default_project_root()
        resolved_policy_path = (
            Path(policy_path)
            if policy_path is not None
            else Path(os.environ.get("PARKING_AB_CONFIG", root / "configs/parking_ab_policy.json"))
        )
        self.policy_payload = (
            policy_payload if policy_payload is not None else load_json_file(resolved_policy_path)
        )

        srm_cfg = self.policy_payload.get("srm_policy", {})
        brk_cfg = self.policy_payload.get("breaker_policy", {})
        cup_cfg = self.policy_payload.get("cuped_policy", {})

        self.registry = ParkingExpRegistryService(db_path=db_path)
        self.router = LotLayerRouterService()
        self.bucketer = DriverSaltBucketerService()
        self.srm_checker = ParkingSrmCheckerService(
            default_alpha=float(srm_cfg.get("alpha", 0.001)),
            min_expected_count=float(srm_cfg.get("min_expected_count", 5.0)),
        )
        self.jam_breaker = QueueJamBreakerService(
            thresholds=BreakerThresholds(
                timeout_rate_trip=float(brk_cfg.get("timeout_rate_trip", 0.18)),
                timeout_rate_recover=float(brk_cfg.get("timeout_rate_recover", 0.07)),
                queue_z_trip=float(brk_cfg.get("queue_z_trip", 2.5)),
                min_observations=int(brk_cfg.get("min_observations", 8)),
                cooldown_seconds=int(brk_cfg.get("cooldown_seconds", 300)),
            )
        )
        self.cuped_eval = OccupancyCupedEvalService(
            min_pre_samples=int(cup_cfg.get("min_pre_samples", 4)),
            variance_eps=float(cup_cfg.get("variance_eps", 1e-9)),
        )
        self.ledger = ParkingAbLedgerService(db_path=db_path)
        self._ensure_initial_edition()

    def _ensure_initial_edition(self) -> ExperimentEditionSnapshot:
        active = self.registry.get_active_edition()
        if active is not None:
            return active
        edition_id = str(self.policy_payload.get("edition_id", "ed-default-001"))
        res = self.registry.publish_edition(edition_id=edition_id, policy_payload=self.policy_payload)
        return res.edition

    def active_edition(self) -> ExperimentEditionSnapshot:
        """Return currently active edition snapshot."""
        return self._ensure_initial_edition()

    def propagate_invalidation(
        self,
        new_edition: ExperimentEditionSnapshot,
        reason: str,
    ) -> dict[str, int]:
        """Propagate (edition_id, config_hash) invalidation across all downstream caches."""
        evicted_router = self.router.invalidate_cache(
            new_edition.edition_id, new_edition.config_hash, reason
        )
        evicted_bucketer = self.bucketer.invalidate_cache(
            new_edition.edition_id, new_edition.config_hash, reason
        )
        evicted_cuped = self.cuped_eval.invalidate_cache(
            new_edition.edition_id, new_edition.config_hash, reason
        )
        return {
            "lot_layer_router": evicted_router,
            "driver_salt_bucketer": evicted_bucketer,
            "occupancy_cuped_eval": evicted_cuped,
        }

    def dispatch_request(self, request: ParkingTrafficRequest) -> dict[str, Any]:
        """Route one driver request across orthogonal layers, assign slots, and log to ledger."""
        edition = self.active_edition()
        plan = self.router.route_request(
            request=request,
            policy_payload=edition.policy_payload,
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            breaker_tripped=edition.breaker_overlay.tripped,
            breaker_garages=edition.breaker_overlay.affected_garages,
            breaker_baseline=edition.breaker_overlay.forced_baseline,
        )
        assignments: dict[str, DriverBucketAssignment] = {}
        for layer_id, decision in plan.layer_decisions.items():
            weighted = tuple(
                WeightedVariantInput(variant_id=v.variant_id, weight=v.weight)
                for v in decision.candidate_variants
            )
            assignment = self.bucketer.assign_driver(
                driver_id=request.driver_id,
                edition_id=edition.edition_id,
                config_hash=edition.config_hash,
                layer_id=layer_id,
                salt=decision.salt,
                variants=weighted,
                total_slots=edition.total_slots,
                forced_variant=decision.forced_variant,
            )
            assignments[layer_id] = assignment
            self.ledger.record_verdict(
                RoutingVerdictEntry(
                    request_id=request.request_id,
                    driver_id=request.driver_id,
                    district_id=request.district_id,
                    garage_id=request.garage_id,
                    edition_id=edition.edition_id,
                    config_hash=edition.config_hash,
                    layer_id=layer_id,
                    assigned_variant=assignment.assigned_variant,
                    slot_index=assignment.slot_index,
                    decision_status=decision.status_code,
                    breaker_active=plan.breaker_active,
                    ts=request.request_ts,
                )
            )
        return {
            "request_id": request.request_id,
            "driver_id": request.driver_id,
            "garage_id": request.garage_id,
            "edition_id": edition.edition_id,
            "config_hash": edition.config_hash,
            "breaker_active": plan.breaker_active,
            "layers": {
                lid: {
                    "assigned_variant": assignments[lid].assigned_variant,
                    "slot_index": assignments[lid].slot_index,
                    "decision_status": plan.layer_decisions[lid].status_code,
                    "winning_rule_id": plan.layer_decisions[lid].winning_rule_id,
                    "superseded_rule_ids": list(plan.layer_decisions[lid].superseded_rule_ids),
                    "window_id": plan.layer_decisions[lid].window_id,
                }
                for lid in plan.layer_decisions
            },
        }

    def ingest_telemetry_and_propagate(
        self,
        events: list[GateTelemetryEvent],
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        """Evaluate queue-jam breaker; on state change commit new edition and flush caches."""
        edition = self.active_edition()
        eval_ts = now_ts if now_ts is not None else (max((e.ts for e in events), default=0))
        result: BreakerEvaluationResult = self.jam_breaker.evaluate_telemetry(
            events=events,
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            forced_baseline=edition.baseline_variant,
            now_ts=eval_ts,
        )
        evicted_counts: dict[str, int] = {}
        new_edition = edition

        if result.invalidation_directive is not None:
            directive = result.invalidation_directive
            if result.state == "OPEN":
                commit = self.registry.apply_breaker_override(
                    affected_garages=directive.affected_garages,
                    reason=directive.trigger_reason,
                    forced_baseline=directive.forced_baseline,
                    tripped_at=eval_ts,
                )
            else:
                commit = self.registry.clear_breaker_override(cleared_at=eval_ts)
            new_edition = commit.edition
            evicted_counts = self.propagate_invalidation(
                new_edition=new_edition,
                reason=directive.trigger_reason,
            )
            self.ledger.record_breaker_event(
                BreakerFallbackEntry(
                    event_key=f"brk|{new_edition.edition_id}|{new_edition.config_hash}|{eval_ts}",
                    edition_id=new_edition.edition_id,
                    config_hash=new_edition.config_hash,
                    breaker_state=result.state,
                    affected_garages=directive.affected_garages,
                    forced_baseline=directive.forced_baseline,
                    trigger_reason=directive.trigger_reason,
                    invalidated_modules=directive.invalidation_targets,
                    ts=eval_ts,
                )
            )

        return {
            "previous_edition_id": edition.edition_id,
            "active_edition_id": new_edition.edition_id,
            "active_config_hash": new_edition.config_hash,
            "breaker_state": result.state,
            "status_code": result.status_code,
            "tripped_garages": list(result.tripped_garages),
            "recovered_garages": list(result.recovered_garages),
            "evicted_cache_entries": evicted_counts,
            "garage_stats": {gid: asdict(st) for gid, st in result.garage_stats.items()},
        }

    def run_srm_audit(
        self,
        layer_id: str,
        observations: list[BucketObservation],
        ts: int = 0,
    ) -> SrmAuditReport:
        """Execute SRM Chi-Square test and log audit summary to ledger."""
        edition = self.active_edition()
        report = self.srm_checker.check_layer_srm(
            layer_id=layer_id,
            edition_id=edition.edition_id,
            observations=observations,
        )
        self.ledger.record_eval_audit(
            EvaluationAuditEntry(
                audit_key=f"srm|{edition.edition_id}|{edition.config_hash}|{layer_id}|{report.total_observed}|{report.status_code}",
                audit_kind="SRM",
                edition_id=edition.edition_id,
                config_hash=edition.config_hash,
                layer_id=layer_id,
                status_code=report.status_code,
                primary_metric=report.chi2_statistic,
                p_or_z_value=report.p_value,
                payload=asdict(report),
                ts=ts,
            )
        )
        return report

    def run_cuped_audit(
        self,
        records: list[CupedObservationRecord],
        layer_id: str,
        experiment_start_ts: int,
        control_variant: str,
        treatment_variant: str,
        ts: int = 0,
    ) -> CupedComparisonResult:
        """Execute Welford-stabilized CUPED lift evaluation and log audit summary."""
        edition = self.active_edition()
        res = self.cuped_eval.evaluate_lift(
            records=records,
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            layer_id=layer_id,
            experiment_start_ts=experiment_start_ts,
            control_variant=control_variant,
            treatment_variant=treatment_variant,
        )
        self.ledger.record_eval_audit(
            EvaluationAuditEntry(
                audit_key=f"cuped|{edition.edition_id}|{edition.config_hash}|{layer_id}|{control_variant}|{treatment_variant}|{res.status_code}",
                audit_kind="CUPED",
                edition_id=edition.edition_id,
                config_hash=edition.config_hash,
                layer_id=layer_id,
                status_code=res.status_code,
                primary_metric=res.cuped_lift,
                p_or_z_value=res.z_score,
                payload=asdict(res),
                ts=ts,
            )
        )
        return res

    def run_sample_workflow(
        self,
        sample_dir: str | Path | None = None,
        degraded: bool = False,
    ) -> dict[str, Any]:
        """Run complete end-to-end demo or degraded queue-jam circuit-breaker scenario."""
        base_dir = Path(sample_dir) if sample_dir is not None else default_project_root() / "sample_data"
        req_data = load_json_file(base_dir / "parking_traffic_requests.json")
        tel_data = load_json_file(base_dir / "garage_telemetry_bursts.json")
        cup_data = load_json_file(base_dir / "parking_cuped_panel.json")

        requests = [
            ParkingTrafficRequest(
                request_id=str(item["request_id"]),
                driver_id=str(item["driver_id"]),
                district_id=str(item["district_id"]),
                garage_id=str(item["garage_id"]),
                request_ts=int(item["request_ts"]),
                is_ev=bool(item.get("is_ev", False)),
            )
            for item in req_data["requests"]
        ]
        initial_dispatches = [self.dispatch_request(req) for req in requests]

        telemetry_key = "jam_surge_telemetry" if degraded else "normal_telemetry"
        telemetry_events = [
            GateTelemetryEvent(
                garage_id=str(ev["garage_id"]),
                ts=int(ev["ts"]),
                dwell_ms=float(ev["dwell_ms"]),
                timed_out=bool(ev["timed_out"]),
                active_variant=str(ev["active_variant"]),
            )
            for ev in tel_data[telemetry_key]
        ]
        breaker_outcome = self.ingest_telemetry_and_propagate(telemetry_events)

        post_breaker_dispatches: list[dict[str, Any]] = []
        if degraded:
            followup_requests = [
                ParkingTrafficRequest(
                    request_id=f"post-brk-{req.request_id}",
                    driver_id=req.driver_id,
                    district_id=req.district_id,
                    garage_id=req.garage_id,
                    request_ts=req.request_ts + 60,
                    is_ev=req.is_ev,
                )
                for req in requests
                if req.garage_id in breaker_outcome["tripped_garages"]
            ]
            post_breaker_dispatches = [self.dispatch_request(req) for req in followup_requests]

        srm_key = "srm_skewed_observations" if degraded else "srm_balanced_observations"
        srm_obs = [
            BucketObservation(
                variant_id=str(item["variant_id"]),
                observed_count=int(item["observed_count"]),
                expected_weight=float(item["expected_weight"]),
            )
            for item in tel_data[srm_key]
        ]
        srm_report = self.run_srm_audit("lot_ranking_layer", srm_obs, ts=1764933000)

        cup_key = "degraded_zero_conversion_records" if degraded else "records"
        cup_records = [
            CupedObservationRecord(
                record_id=str(item["record_id"]),
                driver_id=str(item["driver_id"]),
                variant_id=str(item["variant_id"]),
                period=str(item["period"]),
                ts=int(item["ts"]),
                pre_covariate_ms=float(item["pre_covariate_ms"]),
                outcome_dwell_ms=float(item["outcome_dwell_ms"]),
                converted=bool(item.get("converted", False)),
            )
            for item in cup_data[cup_key]
        ]
        cuped_report = self.run_cuped_audit(
            records=cup_records,
            layer_id=str(cup_data["layer_id"]),
            experiment_start_ts=int(cup_data["experiment_start_ts"]),
            control_variant=str(cup_data["control_variant"]),
            treatment_variant=str(cup_data["treatment_variant"]),
            ts=1764933000,
        )
        reconciliation = self.ledger.reconcile()

        return {
            "mode": "degraded" if degraded else "demo",
            "active_edition_id": self.active_edition().edition_id,
            "active_config_hash": self.active_edition().config_hash,
            "initial_dispatched": len(initial_dispatches),
            "breaker_outcome": breaker_outcome,
            "post_breaker_dispatched": post_breaker_dispatches,
            "srm_audit": asdict(srm_report),
            "cuped_audit": asdict(cuped_report),
            "ledger_reconciliation": asdict(reconciliation),
        }
