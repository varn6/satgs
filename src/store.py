"""SQLite storage for ground station pass history and status."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any

from .capture import CaptureResult
from .predictor import SatellitePass

SCHEMA = """
CREATE TABLE IF NOT EXISTS passes (
    pass_id TEXT PRIMARY KEY,
    satellite_name TEXT NOT NULL,
    norad_id INTEGER NOT NULL,
    aos_utc TEXT NOT NULL,
    max_utc TEXT NOT NULL,
    los_utc TEXT NOT NULL,
    max_elevation_deg REAL NOT NULL,
    direction TEXT NOT NULL,
    frequency_hz INTEGER NOT NULL,
    mode TEXT NOT NULL,
    pipeline_used TEXT,
    status TEXT NOT NULL,
    image_count INTEGER NOT NULL DEFAULT 0,
    output_dir TEXT NOT NULL,
    error TEXT,
    updated_at TEXT NOT NULL
);
"""


class PassStore:
    """Thin SQLite wrapper for tracking captured passes."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def record_start(
        self,
        sat_pass: SatellitePass,
        frequency_hz: int,
        mode: str,
        output_dir: Path,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO passes (
                    pass_id, satellite_name, norad_id, aos_utc, max_utc, los_utc,
                    max_elevation_deg, direction, frequency_hz, mode, pipeline_used,
                    status, image_count, output_dir, error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'capturing', 0, ?, NULL, ?)
                ON CONFLICT(pass_id) DO UPDATE SET
                    status='capturing',
                    frequency_hz=excluded.frequency_hz,
                    mode=excluded.mode,
                    output_dir=excluded.output_dir,
                    error=NULL,
                    updated_at=excluded.updated_at
                """,
                (
                    sat_pass.pass_id,
                    sat_pass.satellite.name,
                    sat_pass.satellite.norad_id,
                    sat_pass.aos_utc.isoformat(),
                    sat_pass.max_utc.isoformat(),
                    sat_pass.los_utc.isoformat(),
                    sat_pass.max_elevation_deg,
                    sat_pass.direction,
                    frequency_hz,
                    mode,
                    str(output_dir),
                    now,
                ),
            )

    def record_result(self, sat_pass: SatellitePass, result: CaptureResult) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO passes (
                    pass_id, satellite_name, norad_id, aos_utc, max_utc, los_utc,
                    max_elevation_deg, direction, frequency_hz, mode, pipeline_used,
                    status, image_count, output_dir, error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pass_id) DO UPDATE SET
                    frequency_hz=excluded.frequency_hz,
                    mode=excluded.mode,
                    pipeline_used=excluded.pipeline_used,
                    status=excluded.status,
                    image_count=excluded.image_count,
                    output_dir=excluded.output_dir,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (
                    sat_pass.pass_id,
                    sat_pass.satellite.name,
                    sat_pass.satellite.norad_id,
                    sat_pass.aos_utc.isoformat(),
                    sat_pass.max_utc.isoformat(),
                    sat_pass.los_utc.isoformat(),
                    sat_pass.max_elevation_deg,
                    sat_pass.direction,
                    result.frequency_hz,
                    result.mode,
                    result.pipeline_used,
                    result.status,
                    len(result.images),
                    str(result.output_dir),
                    result.error,
                    now,
                ),
            )

    def list_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM passes ORDER BY aos_utc DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def summary(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM passes GROUP BY status"
            ).fetchall()
        return {row["status"]: int(row["cnt"]) for row in rows}

