"""WAL-backed experiment edition registry, DAG cycle detector, and hash verifier."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from parking_ab_arbiter.core import (
    ParkingArbiterError,
    ParkingSQLiteStore,
    atomic_write_json,
    compute_config_hash,
)

from .contracts import (
    BreakerOverlayState,
    EditionCommitResult,
    ExperimentEditionSnapshot,
    GarageBreakerOverlay,
    LayerDependencyNode,
)


def detect_layer_dependency_cycle(nodes: list[LayerDependencyNode]) -> list[str]:
    """Detect cycles in layer dependency DAG via 3-color DFS."""
    adj: dict[str, tuple[str, ...]] = {n.layer_id: tuple(n.depends_on) for n in nodes}
    color: dict[str, int] = {}
    stack: list[str] = []

    def dfs(node_id: str) -> list[str]:
        color[node_id] = 1
        stack.append(node_id)
        for dep in adj.get(node_id, ()):
            if dep not in adj:
                raise ParkingArbiterError(
                    "UNKNOWN_LAYER_DEPENDENCY",
                    f"Layer '{node_id}' depends on undefined layer '{dep}'.",
                )
            state = color.get(dep, 0)
            if state == 1:
                idx = stack.index(dep)
                return stack[idx:] + [dep]
            if state == 0:
                found = dfs(dep)
                if found:
                    return found
        stack.pop()
        color[node_id] = 2
        return []

    for node in nodes:
        if color.get(node.layer_id, 0) == 0:
            cycle = dfs(node.layer_id)
            if cycle:
                return cycle
    return []


def extract_layer_dependency_index(
    policy_payload: dict[str, Any],
) -> dict[str, tuple[str, ...]]:
    """Return the validated layer -> depends_on edge index embedded in a policy."""
    layers = policy_payload.get("layers", [])
    index = {
        str(layer["layer_id"]): tuple(
            str(dep) for dep in layer.get("depends_on", ())
        )
        for layer in layers
    }
    nodes = [
        LayerDependencyNode(layer_id=layer_id, depends_on=deps)
        for layer_id, deps in index.items()
    ]
    cycle = detect_layer_dependency_cycle(nodes)
    if cycle:
        raise ParkingArbiterError(
            "LAYER_DEPENDENCY_CYCLE",
            f"Cyclic experiment layer dependency detected: {' -> '.join(cycle)}",
        )
    return index


def build_variant_layer_index(
    policy_payload: dict[str, Any],
) -> dict[str, str]:
    """Map every scheduled variant id to the orthogonal layer that owns it."""
    variant_to_layer: dict[str, str] = {}
    for layer in policy_payload.get("layers", []):
        layer_id = str(layer["layer_id"])
        for window in layer.get("windows", []):
            for variant in window.get("variants", []):
                variant_to_layer[str(variant["variant_id"])] = layer_id
    return variant_to_layer


def build_edition_hash(
    policy_payload: dict[str, Any],
    breaker_overlay: BreakerOverlayState,
) -> str:
    """Compute a unified hash covering layer windows, overrides, and breaker overlay."""
    garage_overlay_material = [
        {
            "garage_id": overlay.garage_id,
            "state": overlay.state,
            "breaker_scope": overlay.breaker_scope,
            "sealed_layers": list(overlay.sealed_layers),
            "origin_layer": overlay.origin_layer,
            "forced_baseline": overlay.forced_baseline,
            "reason": overlay.reason,
            "tripped_at": overlay.tripped_at,
        }
        for overlay in breaker_overlay.garage_overlays
    ]
    digest_material = {
        "total_slots": policy_payload.get("total_slots", 1000),
        "baseline_variant": policy_payload.get("baseline_variant", "baseline_nearest_bay"),
        "layers": policy_payload.get("layers", []),
        "override_rules": policy_payload.get("override_rules", []),
        "breaker_overlay": {
            "tripped": breaker_overlay.tripped,
            "affected_garages": list(breaker_overlay.affected_garages),
            "forced_baseline": breaker_overlay.forced_baseline,
            "reason": breaker_overlay.reason,
            "garage_overlays": garage_overlay_material,
        },
    }
    return compute_config_hash(digest_material)


def serialize_breaker_overlay(overlay: BreakerOverlayState) -> dict[str, Any]:
    """Serialize a breaker overlay (including per-garage scopes) to JSON-safe data."""
    return {
        "tripped": overlay.tripped,
        "affected_garages": list(overlay.affected_garages),
        "forced_baseline": overlay.forced_baseline,
        "reason": overlay.reason,
        "tripped_at": overlay.tripped_at,
        "garage_overlays": [
            {
                "garage_id": item.garage_id,
                "state": item.state,
                "breaker_scope": item.breaker_scope,
                "sealed_layers": list(item.sealed_layers),
                "origin_layer": item.origin_layer,
                "forced_baseline": item.forced_baseline,
                "reason": item.reason,
                "tripped_at": item.tripped_at,
            }
            for item in overlay.garage_overlays
        ],
    }


def deserialize_breaker_overlay(
    breaker_raw: dict[str, Any],
    fallback_baseline: str,
) -> BreakerOverlayState:
    """Rebuild a breaker overlay, supporting legacy rows without garage overlays."""
    garage_overlays = tuple(
        GarageBreakerOverlay(
            garage_id=str(item["garage_id"]),
            state=str(item.get("state", "OPEN")),
            breaker_scope=str(item.get("breaker_scope", "GARAGE_WIDE")),
            sealed_layers=tuple(item.get("sealed_layers", ())),
            origin_layer=item.get("origin_layer"),
            forced_baseline=str(item.get("forced_baseline", fallback_baseline)),
            reason=str(item.get("reason", "")),
            tripped_at=int(item.get("tripped_at", 0)),
        )
        for item in breaker_raw.get("garage_overlays", [])
    )
    return BreakerOverlayState(
        tripped=bool(breaker_raw.get("tripped", False)),
        affected_garages=tuple(breaker_raw.get("affected_garages", ())),
        forced_baseline=str(breaker_raw.get("forced_baseline", fallback_baseline)),
        reason=str(breaker_raw.get("reason", "")),
        tripped_at=int(breaker_raw.get("tripped_at", 0)),
        garage_overlays=garage_overlays,
    )


class ExperimentWalStore:
    """SQLite WAL + atomic snapshot persistence for parking experiment editions."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.store = ParkingSQLiteStore(db_path=db_path, db_name="parking_ab.db")
        self.snapshot_file = self.store.db_path.parent / "registry_snapshot.json"
        self._init_schema()

    def _init_schema(self) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS experiment_editions (
                    version INTEGER PRIMARY KEY,
                    edition_id TEXT NOT NULL UNIQUE,
                    config_hash TEXT NOT NULL,
                    total_slots INTEGER NOT NULL,
                    baseline_variant TEXT NOT NULL,
                    policy_json TEXT NOT NULL,
                    breaker_json TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    created_ts INTEGER NOT NULL
                );
                """
            )

    def _row_to_snapshot(self, row: Any) -> ExperimentEditionSnapshot:
        policy_payload = json.loads(row["policy_json"])
        breaker_raw = json.loads(row["breaker_json"])
        overlay = deserialize_breaker_overlay(
            breaker_raw, fallback_baseline=str(row["baseline_variant"])
        )
        return ExperimentEditionSnapshot(
            edition_id=str(row["edition_id"]),
            version=int(row["version"]),
            config_hash=str(row["config_hash"]),
            total_slots=int(row["total_slots"]),
            baseline_variant=str(row["baseline_variant"]),
            policy_payload=policy_payload,
            breaker_overlay=overlay,
            created_ts=int(row["created_ts"]),
        )

    def _validate_policy_dag(self, policy_payload: dict[str, Any]) -> None:
        layers = policy_payload.get("layers", [])
        nodes = [
            LayerDependencyNode(
                layer_id=str(layer["layer_id"]),
                depends_on=tuple(str(dep) for dep in layer.get("depends_on", ())),
            )
            for layer in layers
        ]
        cycle = detect_layer_dependency_cycle(nodes)
        if cycle:
            raise ParkingArbiterError(
                "LAYER_DEPENDENCY_CYCLE",
                f"Cyclic experiment layer dependency detected: {' -> '.join(cycle)}",
            )

    def get_active_edition(self) -> ExperimentEditionSnapshot | None:
        """Fetch currently active edition from SQLite WAL."""
        conn = self.store.connect()
        try:
            row = conn.execute(
                "SELECT * FROM experiment_editions WHERE is_active = 1 ORDER BY version DESC LIMIT 1"
            ).fetchone()
            return self._row_to_snapshot(row) if row is not None else None
        finally:
            conn.close()

    def list_editions(self) -> list[ExperimentEditionSnapshot]:
        """List all persisted editions in ascending version order."""
        conn = self.store.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM experiment_editions ORDER BY version ASC"
            ).fetchall()
            return [self._row_to_snapshot(row) for row in rows]
        finally:
            conn.close()

    def commit_edition(
        self,
        edition_id: str,
        policy_payload: dict[str, Any],
        expected_version: int | None = None,
        breaker_overlay: BreakerOverlayState | None = None,
        created_ts: int | None = None,
    ) -> EditionCommitResult:
        """Persist a new experiment edition with optimistic locking and DAG validation."""
        self._validate_policy_dag(policy_payload)
        overlay = breaker_overlay or BreakerOverlayState(
            tripped=False,
            forced_baseline=str(policy_payload.get("baseline_variant", "baseline_nearest_bay")),
        )
        config_hash = build_edition_hash(policy_payload, overlay)
        total_slots = int(policy_payload.get("total_slots", 1000))
        baseline_variant = str(policy_payload.get("baseline_variant", "baseline_nearest_bay"))
        now_ts = int(created_ts if created_ts is not None else time.time())

        with self.store.transaction() as conn:
            current_row = conn.execute(
                "SELECT * FROM experiment_editions WHERE is_active = 1 ORDER BY version DESC LIMIT 1"
            ).fetchone()
            current_version = int(current_row["version"]) if current_row is not None else 0
            prev_hash = str(current_row["config_hash"]) if current_row is not None else None

            if expected_version is not None and expected_version != current_version:
                raise ParkingArbiterError(
                    "STALE_EDITION_VERSION",
                    f"Expected version {expected_version}, but active version is {current_version}.",
                )

            existing_id_row = conn.execute(
                "SELECT * FROM experiment_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            if existing_id_row is not None:
                existing_snap = self._row_to_snapshot(existing_id_row)
                if existing_snap.config_hash == config_hash:
                    return EditionCommitResult(
                        accepted=True,
                        status_code="EDITION_IDEMPOTENT_REPLAY",
                        edition=existing_snap,
                        previous_hash=prev_hash,
                        invalidated_targets=(),
                    )
                raise ParkingArbiterError(
                    "EDITION_ID_CONFLICT",
                    f"Edition '{edition_id}' already exists with different config hash.",
                )

            next_version = current_version + 1
            conn.execute("UPDATE experiment_editions SET is_active = 0 WHERE is_active = 1")
            breaker_dict = serialize_breaker_overlay(overlay)
            conn.execute(
                """
                INSERT INTO experiment_editions (
                    version, edition_id, config_hash, total_slots,
                    baseline_variant, policy_json, breaker_json, is_active, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    next_version,
                    edition_id,
                    config_hash,
                    total_slots,
                    baseline_variant,
                    json.dumps(policy_payload, sort_keys=True, ensure_ascii=False),
                    json.dumps(breaker_dict, sort_keys=True, ensure_ascii=False),
                    now_ts,
                ),
            )
            snapshot = ExperimentEditionSnapshot(
                edition_id=edition_id,
                version=next_version,
                config_hash=config_hash,
                total_slots=total_slots,
                baseline_variant=baseline_variant,
                policy_payload=policy_payload,
                breaker_overlay=overlay,
                created_ts=now_ts,
            )

        self.snapshot_file = atomic_write_json(
            self.snapshot_file,
            {
                "edition_id": snapshot.edition_id,
                "version": snapshot.version,
                "config_hash": snapshot.config_hash,
                "breaker_tripped": snapshot.breaker_overlay.tripped,
                "affected_garages": list(snapshot.breaker_overlay.affected_garages),
                "garage_overlays": [
                    {
                        "garage_id": item.garage_id,
                        "state": item.state,
                        "breaker_scope": item.breaker_scope,
                        "sealed_layers": list(item.sealed_layers),
                        "origin_layer": item.origin_layer,
                        "forced_baseline": item.forced_baseline,
                        "reason": item.reason,
                        "tripped_at": item.tripped_at,
                    }
                    for item in snapshot.breaker_overlay.garage_overlays
                ],
            },
        )
        invalidated = (
            ("lot_layer_router", "driver_salt_bucketer", "occupancy_cuped_eval")
            if prev_hash != config_hash
            else ()
        )
        return EditionCommitResult(
            accepted=True,
            status_code="EDITION_COMMITTED",
            edition=snapshot,
            previous_hash=prev_hash,
            invalidated_targets=invalidated,
        )
