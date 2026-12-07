"""SQLite job history: one row per modernization job, plus flat metric rows for trend reporting."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              TEXT PRIMARY KEY,
    inbox_item      TEXT NOT NULL,
    project         TEXT,
    legacy_version  TEXT,
    modern_version  TEXT,
    tool_version    TEXT,
    model           TEXT,
    status          TEXT NOT NULL,
    error           TEXT,
    outbox_path     TEXT,
    report_path     TEXT,
    summary_json    TEXT,
    created_at      TEXT NOT NULL,
    finished_at     TEXT
);
CREATE TABLE IF NOT EXISTS metrics (
    job_id   TEXT NOT NULL REFERENCES jobs(id),
    system   TEXT NOT NULL,   -- legacy | modern
    kind     TEXT NOT NULL,   -- test | load
    name     TEXT NOT NULL,
    value    REAL,
    unit     TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def create_job(self, job_id: str, inbox_item: str, tool_version: str, model: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO jobs (id, inbox_item, tool_version, model, status, created_at) VALUES (?,?,?,?,?,?)",
                (job_id, inbox_item, tool_version, model, "received", _now()),
            )

    def update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        if "summary" in fields:
            fields["summary_json"] = json.dumps(fields.pop("summary"))
        if fields.get("status") in {"completed", "failed"}:
            fields.setdefault("finished_at", _now())
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._conn() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))

    def add_metrics(self, job_id: str, rows: list[tuple[str, str, str, float | None, str]]) -> None:
        with self._conn() as conn:
            conn.executemany(
                "INSERT INTO metrics (job_id, system, kind, name, value, unit) VALUES (?,?,?,?,?,?)",
                [(job_id, *r) for r in rows],
            )

    def was_processed(self, inbox_item: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM jobs WHERE inbox_item = ? AND status = 'completed' LIMIT 1", (inbox_item,)
            ).fetchone()
        return row is not None

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def list_jobs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
