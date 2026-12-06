"""SQLite WAL connection helper, atomic JSON persistence, and read-only path fallback."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class ParkingArbiterError(RuntimeError):
    """Base domain-neutral error carrying an explicit machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


def compute_config_hash(payload: Any) -> str:
    """Compute deterministic SHA-256 digest over canonical JSON serialization."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _is_dir_writable(target: Path) -> bool:
    """Probe directory writability without leaving stale files behind."""
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe_fd, probe_name = tempfile.mkstemp(prefix=".probe_", dir=str(target))
        os.close(probe_fd)
        os.unlink(probe_name)
        return True
    except OSError:
        return False


def resolve_writable_data_dir(preferred: str | Path | None = None) -> Path:
    """Resolve a writable state directory, falling back to system temp on read-only mounts."""
    candidates: list[Path] = []
    if preferred is not None:
        candidates.append(Path(preferred))
    env_dir = os.environ.get("PARKING_AB_DATA_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(Path(tempfile.gettempdir()) / "parking_ab_arbiter_state")
    for candidate in candidates:
        if _is_dir_writable(candidate):
            return candidate
    raise ParkingArbiterError(
        "STORAGE_UNWRITABLE",
        "No writable directory available for SQLite WAL or atomic snapshots.",
    )


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """Write JSON atomically via same-directory temp file and os.replace."""
    target = Path(target_path)
    parent = resolve_writable_data_dir(target.parent)
    resolved_target = parent / target.name
    encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.stem}_", suffix=".tmp", dir=str(parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, resolved_target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return resolved_target


class ParkingSQLiteStore:
    """Lightweight SQLite WAL store with automatic fallback when host path is read-only."""

    def __init__(self, db_path: str | Path | None = None, db_name: str = "parking_ab.db") -> None:
        if db_path is not None:
            requested = Path(db_path)
            writable_dir = resolve_writable_data_dir(requested.parent)
            self.db_path = writable_dir / requested.name
        else:
            writable_dir = resolve_writable_data_dir(None)
            self.db_path = writable_dir / db_name

    def connect(self) -> sqlite3.Connection:
        """Open a SQLite connection configured with WAL mode and busy timeout."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run statements inside an explicit IMMEDIATE transaction."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
