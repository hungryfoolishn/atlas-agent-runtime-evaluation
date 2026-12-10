"""Crash points and durable crash markers (PostgreSQL-backed).

A marker is COMMITTED before the worker notifies/awaits the controller, so the
parent observes a durable fact, never an in-memory hint.
"""

from __future__ import annotations

import time
from enum import StrEnum

from .pg import HARNESS_SCHEMA


class CrashPoint(StrEnum):
    AFTER_STEP_A_CHECKPOINT = "after_step_a_checkpoint"
    DURING_STEP_B = "during_step_b"
    AFTER_STEP_CHECKPOINT = "after_step_checkpoint"
    BEFORE_NEXT_STEP = "before_next_step"
    AFTER_EFFECT_COMMIT = "after_effect_commit"
    BEFORE_TOOL_RESULT_PERSIST = "before_tool_result_persist"
    APPROVAL_PENDING = "approval_pending"
    AFTER_BUDGET_EXCEEDED = "after_budget_exceeded"
    RUN_COMPLETED = "run_completed"


class CrashMarkerStore:
    def __init__(self, conn) -> None:
        self.conn = conn

    def write_marker(
        self,
        *,
        run_id: str,
        worker_id: str,
        attempt: int,
        crash_point: str,
        operation_id: str | None = None,
    ) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {HARNESS_SCHEMA}.crash_markers"
                f"(run_id, worker_id, attempt, crash_point, operation_id) "
                f"VALUES (%s,%s,%s,%s,%s)",
                (run_id, worker_id, attempt, str(crash_point), operation_id),
            )
        # Commit NOW: the marker must survive even if the worker dies before
        # any further statement.
        self.conn.commit()

    def markers(self, run_id: str, crash_point: str | None = None) -> list[dict]:
        query = (
            f"SELECT id, run_id, worker_id, attempt, crash_point, operation_id, "
            f"created_at FROM {HARNESS_SCHEMA}.crash_markers WHERE run_id=%s"
        )
        params: list = [run_id]
        if crash_point is not None:
            query += " AND crash_point=%s"
            params.append(str(crash_point))
        with self.conn.cursor() as cur:
            cur.execute(query + " ORDER BY id", params)
            rows = cur.fetchall()
        return [
            {
                "id": r[0], "run_id": r[1], "worker_id": r[2],
                "attempt": r[3], "crash_point": r[4],
                "operation_id": r[5], "created_at": str(r[6]),
            }
            for r in rows
        ]

    def wait_for_marker(
        self,
        *,
        run_id: str,
        crash_point: str,
        timeout_s: float = 120.0,
        poll_s: float = 0.2,
    ) -> dict | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            found = self.markers(run_id, str(crash_point))
            if found:
                return found[0]
            time.sleep(poll_s)
        return None
