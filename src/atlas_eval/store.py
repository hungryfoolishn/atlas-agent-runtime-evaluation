from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


class EvaluationStore:
    """Small durable store for harness evidence; one connection per operation."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    step_id TEXT,
                    metadata_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, id);
                CREATE TABLE IF NOT EXISTS effects (
                    idempotency_key TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    consumed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS run_budgets (
                    run_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    max_tool_calls INTEGER NOT NULL,
                    max_tokens INTEGER NOT NULL,
                    max_runtime_seconds REAL NOT NULL,
                    tool_calls INTEGER NOT NULL DEFAULT 0,
                    tokens INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT NOT NULL
                );
                """
            )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10, isolation_level="IMMEDIATE")
        db.row_factory = sqlite3.Row
        return db

    def append_event(self, event: dict[str, Any]) -> None:
        with self._connect() as db:
            db.execute(
                """INSERT INTO events
                (run_id, tenant_id, event_type, occurred_at, step_id, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    event["run_id"], event["tenant_id"], event["event_type"],
                    event["occurred_at"], event.get("step_id"),
                    json.dumps(event.get("metadata", {}), sort_keys=True),
                ),
            )

    def events_for_run(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM events WHERE run_id=? ORDER BY id", (run_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def record_effect(
        self, *, idempotency_key: str, tenant_id: str, action: str,
        payload_hash: str, result: dict[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        """Atomically record an effect; return (stored_result, was_created)."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT tenant_id, action, payload_hash, result_json FROM effects WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if row:
                if (row["tenant_id"], row["action"], row["payload_hash"]) != (
                    tenant_id, action, payload_hash
                ):
                    raise ValueError("idempotency_key_payload_conflict")
                return json.loads(row["result_json"]), False
            encoded = json.dumps(result, sort_keys=True)
            db.execute(
                """INSERT INTO effects
                (idempotency_key, tenant_id, action, payload_hash, result_json)
                VALUES (?, ?, ?, ?, ?)""",
                (idempotency_key, tenant_id, action, payload_hash, encoded),
            )
            return result, True

    def effect_count(self) -> int:
        with self._connect() as db:
            return int(db.execute("SELECT COUNT(*) FROM effects").fetchone()[0])
