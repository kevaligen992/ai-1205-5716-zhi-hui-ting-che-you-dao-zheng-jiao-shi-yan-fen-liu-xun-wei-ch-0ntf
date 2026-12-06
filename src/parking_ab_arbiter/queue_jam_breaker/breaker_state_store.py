"""Durable per-garage hysteresis breaker state store backed by SQLite WAL."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from parking_ab_arbiter.core import ParkingSQLiteStore

from .contracts import (
    BREAKER_SCOPE_GARAGE_WIDE,
    BREAKER_STATE_CLOSED,
    GarageBreakerRuntime,
)


class BreakerStateStore:
    """Persists per-garage breaker runtime state so restarts resume cooldowns.

    The state machine (CLOSED/OPEN/HALF_OPEN), the absolute ``tripped_at``
    cooldown anchor, and the layer-scoped blast radius are checkpointed on every
    transition. A fresh service instance hydrating from the same SQLite database
    therefore continues cooldown accounting instead of resetting to CLOSED
    (which would re-expose faulty variants) or latching OPEN forever.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._in_memory = db_path is None
        if self._in_memory:
            # Pure in-memory mode keeps unit tests isolated: every service
            # instance starts healthy without touching a shared temp database.
            self.store = None
            self._memory: dict[str, GarageBreakerRuntime] = {}
            return
        self.store = ParkingSQLiteStore(db_path=db_path, db_name="parking_ab.db")
        self._init_schema()

    def _init_schema(self) -> None:
        if self.store is None:
            return
        with self.store.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS breaker_runtime_states (
                    garage_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    tripped_at INTEGER NOT NULL,
                    breaker_scope TEXT NOT NULL,
                    origin_layer TEXT,
                    sealed_layers_json TEXT NOT NULL,
                    attributed_layers_json TEXT NOT NULL,
                    unattributed_variants_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    updated_ts INTEGER NOT NULL
                );
                """
            )

    @staticmethod
    def _row_to_runtime(row: Any) -> GarageBreakerRuntime:
        return GarageBreakerRuntime(
            garage_id=str(row["garage_id"]),
            state=str(row["state"]),
            tripped_at=int(row["tripped_at"]),
            breaker_scope=str(row["breaker_scope"]),
            origin_layer=row["origin_layer"],
            sealed_layers=tuple(json.loads(row["sealed_layers_json"])),
            attributed_layers=tuple(json.loads(row["attributed_layers_json"])),
            unattributed_variants=tuple(json.loads(row["unattributed_variants_json"])),
            reason=str(row["reason"]),
            updated_ts=int(row["updated_ts"]),
        )

    def load_all(self) -> dict[str, GarageBreakerRuntime]:
        """Hydrate all checkpointed garage breaker runtimes."""
        if self.store is None:
            return dict(self._memory)
        conn = self.store.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM breaker_runtime_states ORDER BY garage_id ASC"
            ).fetchall()
            return {str(row["garage_id"]): self._row_to_runtime(row) for row in rows}
        finally:
            conn.close()

    def upsert(self, runtime: GarageBreakerRuntime) -> None:
        """Checkpoint one garage breaker runtime inside an IMMEDIATE transaction."""
        if self.store is None:
            self._memory[runtime.garage_id] = runtime
            return
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO breaker_runtime_states (
                    garage_id, state, tripped_at, breaker_scope, origin_layer,
                    sealed_layers_json, attributed_layers_json,
                    unattributed_variants_json, reason, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(garage_id) DO UPDATE SET
                    state = excluded.state,
                    tripped_at = excluded.tripped_at,
                    breaker_scope = excluded.breaker_scope,
                    origin_layer = excluded.origin_layer,
                    sealed_layers_json = excluded.sealed_layers_json,
                    attributed_layers_json = excluded.attributed_layers_json,
                    unattributed_variants_json = excluded.unattributed_variants_json,
                    reason = excluded.reason,
                    updated_ts = excluded.updated_ts
                """,
                (
                    runtime.garage_id,
                    runtime.state,
                    runtime.tripped_at,
                    runtime.breaker_scope,
                    runtime.origin_layer,
                    json.dumps(list(runtime.sealed_layers), ensure_ascii=False),
                    json.dumps(list(runtime.attributed_layers), ensure_ascii=False),
                    json.dumps(list(runtime.unattributed_variants), ensure_ascii=False),
                    runtime.reason,
                    runtime.updated_ts,
                ),
            )

    def delete(self, garage_id: str) -> None:
        """Remove a fully recovered garage runtime so no stale seal remains."""
        if self.store is None:
            self._memory.pop(garage_id, None)
            return
        with self.store.transaction() as conn:
            conn.execute(
                "DELETE FROM breaker_runtime_states WHERE garage_id = ?",
                (garage_id,),
            )

    def default_runtime(self, garage_id: str) -> GarageBreakerRuntime:
        """Return the implicit healthy runtime used for never-seen garages."""
        return GarageBreakerRuntime(
            garage_id=garage_id,
            state=BREAKER_STATE_CLOSED,
            tripped_at=0,
            breaker_scope=BREAKER_SCOPE_GARAGE_WIDE,
            origin_layer=None,
            sealed_layers=(),
        )
