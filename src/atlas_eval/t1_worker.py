"""T1 worker subprocess entry point.

Launched as: python -m atlas_eval.t1_worker --config <abs path>

Config carries no credentials: PostgreSQL DSN arrives via ATLAS_EVAL_PG_DSN.
The worker executes the shared 3-step scenario against ONE candidate using the
run's persistent identity:

- deepagents_langgraph: LangGraph PostgresSaver, thread_id fixed per Run,
  one checkpoint per completed step; a NEW graph runtime per worker process.
- agno: Agno PostgresDb AgentSession (fixed session_id per Run) + Durable
  Queue job (max_attempts=1). After worker loss the original job is terminal;
  the Harness explicitly enqueues a recovery job referencing the original
  run/session/job (Harness-provided recovery, recorded as such).
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from .crash import CrashMarkerStore, CrashPoint
from .pg import HARNESS_SCHEMA, connect, ensure_harness_schema
from .t1_scenario import (
    STEPS,
    run_step_a,
    run_step_b,
    run_step_b_partial,
    run_step_c,
    sha,
)


# --------------------------------------------------------------------------
# event + step execution recording (append-only)
# --------------------------------------------------------------------------

def _event(conn, cfg, event_type: str, step_id: str | None = None, **meta) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO {HARNESS_SCHEMA}.t1_events"
            f"(run_id, tenant_id, candidate, worker_id, attempt, step_id, event_type, metadata)"
            f" VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                cfg["run_id"], cfg["tenant_id"], cfg["candidate"], cfg["worker_id"],
                int(cfg["attempt"]), step_id, event_type,
                json.dumps(meta, default=str),
            ),
        )
    conn.commit()


def _step_execution(conn, cfg, step_id: str, status: str, *, input_hash=None, output_hash=None, checkpoint_ref=None) -> None:
    """Insert or update this attempt's step execution record (append per attempt)."""
    attempt = int(cfg["attempt"])
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT id, status FROM {HARNESS_SCHEMA}.t1_step_execution "
            f"WHERE run_id=%s AND step_id=%s AND attempt=%s",
            (cfg["run_id"], step_id, attempt),
        )
        row = cur.fetchone()
        if row is None:
            cur.execute(
                f"INSERT INTO {HARNESS_SCHEMA}.t1_step_execution"
                f"(run_id, step_id, attempt, worker_id, status, input_hash, output_hash, checkpoint_ref)"
                f" VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    cfg["run_id"], step_id, attempt, cfg["worker_id"], status,
                    input_hash, output_hash,
                    json.dumps(checkpoint_ref) if checkpoint_ref else None,
                ),
            )
        else:
            cur.execute(
                f"UPDATE {HARNESS_SCHEMA}.t1_step_execution SET status=%s, "
                f"output_hash=%s, checkpoint_ref=%s, completed_at=now() "
                f"WHERE id=%s",
                (
                    status, output_hash,
                    json.dumps(checkpoint_ref) if checkpoint_ref else None,
                    row[0],
                ),
            )
    conn.commit()


def _wait_for_kill() -> None:
    while True:
        time.sleep(0.2)


# --------------------------------------------------------------------------
# candidate framework state stores
# --------------------------------------------------------------------------

class LangGraphState:
    """LangGraph-native persistence: PostgresSaver, thread_id fixed per Run."""

    framework = "langgraph"

    def __init__(self, run_id: str, cfg: dict) -> None:
        from langgraph.checkpoint.postgres import PostgresSaver

        self._cm = PostgresSaver.from_conn_string(os.environ["ATLAS_EVAL_PG_DSN"])
        self.saver = self._cm.__enter__()
        self.saver.setup()
        self.thread_id = f"t1-{run_id}"

    def close(self) -> None:
        self._cm.__exit__(None, None, None)

    def checkpoint_ref(self) -> dict:
        return {"framework": self.framework, "thread_id": self.thread_id, "checkpoint_ns": ""}

    def completed_steps(self) -> dict:
        """Read persisted step outputs from the latest checkpoint."""
        config = {"configurable": {"thread_id": self.thread_id, "checkpoint_ns": ""}}
        got = self.saver.get_tuple(config)
        if got is None:
            return {}
        return dict(got.checkpoint.get("channel_values", {}).get("steps", {}))

    def persist_step(self, step_id: str, output: dict, cfg: dict) -> dict:
        steps = self.completed_steps()
        steps[step_id] = output
        # checkpoint_id is TEXT in PostgresSaver; get_tuple(thread-only) picks
        # the max by LEXICOGRAPHIC order. uuid4 makes "latest" random per run,
        # so evaluation checkpoints use a fixed-width, time-ordered id.
        checkpoint = {
            "v": 1,
            "id": f"{time.time_ns():019d}-{__import__('uuid').uuid4().hex[:8]}",
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "channel_values": {"steps": steps},
            "channel_versions": {"steps": len(steps)},
            "versions_seen": {},
            "updated_channels": ["steps"],
        }
        config = {"configurable": {"thread_id": self.thread_id, "checkpoint_ns": ""}}
        metadata = {"source": "loop", "step": len(steps), "writes": {step_id: sha(output)}}
        # new_versions MUST list the updated channels: PostgresSaver only
        # persists non-primitive channel values as blobs when their version
        # appears in new_versions. Passing {} silently drops nested dicts.
        self.saver.put(config, checkpoint, metadata, checkpoint["channel_versions"])
        got = self.saver.get_tuple(config)
        if got is None:
            raise RuntimeError("checkpoint read-back failed right after put")
        return {
            "framework": self.framework,
            "thread_id": self.thread_id,
            "checkpoint_id": got.checkpoint["id"],
            "checkpoint_ns": got.config["configurable"].get("checkpoint_ns", ""),
            "completed_steps": sorted(steps.keys()),
        }


class AgnoState:
    """Agno-native persistence: PostgresDb AgentSession with fixed session_id."""

    framework = "agno"

    def __init__(self, run_id: str, cfg: dict) -> None:
        from agno.db.postgres import PostgresDb

        self.db = PostgresDb(
            db_url=os.environ["ATLAS_EVAL_PG_DSN"].replace(
                "postgresql://", "postgresql+psycopg://"
            ),
            db_schema="agno_eval",
        )
        self.session_id = f"t1-{run_id}"
        self.cfg = cfg
        self.job_id: str | None = None

    def close(self) -> None:
        pass

    def checkpoint_ref(self) -> dict:
        return {"framework": self.framework, "session_id": self.session_id}

    def completed_steps(self) -> dict:
        got = self.db.get_session(self.session_id)
        if got is None:
            return {}
        return dict((got.session_data or {}).get("steps", {}))

    def persist_step(self, step_id: str, output: dict, cfg: dict) -> dict:
        from agno.session.agent import AgentSession

        steps = self.completed_steps()
        steps[step_id] = output
        now = int(time.time())
        self.db.upsert_session(
            AgentSession(
                session_id=self.session_id,
                session_data={"steps": steps, "run_id": cfg["run_id"]},
                created_at=now,
                updated_at=now,
            )
        )
        got = self.db.get_session(self.session_id)
        if got is None or (got.session_data or {}).get("steps", {}).get(step_id) is None:
            raise RuntimeError("agno session read-back failed right after upsert")
        return {
            "framework": self.framework,
            "session_id": self.session_id,
            "completed_steps": sorted(steps.keys()),
        }

    # -- durable queue integration -------------------------------------------

    def enqueue_run_job(self, kind: str, references: dict | None = None) -> str:
        import uuid as _uuid

        payload = {
            "kind": kind,
            "run_id": self.cfg["run_id"],
            "session_id": self.session_id,
            "references": references or {},
        }
        job = {
            "id": str(_uuid.uuid4()),
            "component_type": "agent",
            "job_type": "agent_run",
            "component_id": "atlas-order-exception-evaluation",
            "session_id": self.session_id,
            "user_id": None,
            "payload": payload,
            "status": "queued",
            "attempt": 0,
            "max_attempts": 1,
            "idempotency_key": f"{self.cfg['run_id']}:{kind}",
            "available_at": time.time() - 5.0,
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        res = self.db.enqueue_job(job)
        if not res["accepted"]:
            raise RuntimeError(f"queue rejected job ({kind}): {res['reason']}")
        self.job_id = job["id"]
        return self.job_id

    def claim_own_job(self) -> dict:
        claimed = self.db.claim_job(self.cfg["worker_id"])
        if claimed is None:
            raise RuntimeError("claim_job returned None for this worker's job")
        if claimed["id"] != self.job_id:
            raise RuntimeError(f"claimed foreign job {claimed['id']} != {self.job_id}")
        return claimed

    def job_status(self, job_id: str) -> dict | None:
        return self.db.get_job(job_id)

    def complete_own_job(self) -> None:
        if self.job_id:
            self.db.complete_job(self.job_id, self.cfg["worker_id"], attempt=1, status="completed")


def open_state(cfg: dict):
    if cfg["candidate"] == "deepagents_langgraph":
        return LangGraphState(cfg["run_id"], cfg)
    if cfg["candidate"] == "agno":
        return AgnoState(cfg["run_id"], cfg)
    raise ValueError(f"unknown candidate {cfg['candidate']}")


# --------------------------------------------------------------------------
# worker main
# --------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))

    conn = connect()
    ensure_harness_schema(conn)
    markers = CrashMarkerStore(conn)
    crash_points = set(cfg.get("crash_points", []))
    attempt = int(cfg["attempt"])
    state = open_state(cfg)

    try:
        _event(conn, cfg, "worker_started")
        if isinstance(state, AgnoState):
            if attempt == 0:
                # Agno-native: the run job is accepted into the durable queue
                # and claimed by this worker (max_attempts=1).
                state.enqueue_run_job("accept")
                claimed = state.claim_own_job()
                _event(conn, cfg, "queue_job_claimed", attribution="agno-native",
                       job_id=claimed["id"], job_attempt=claimed["attempt"],
                       job_max_attempts=claimed["max_attempts"])
            else:
                # Harness-provided recovery: the ORIGINAL job must be in a
                # terminal failed state (worker loss). It is never modified.
                original = state.job_status(cfg["initial_job_id"])
                _event(conn, cfg, "queue_job_failed_terminal",
                       attribution="agno-native",
                       job_id=cfg["initial_job_id"],
                       original_status=original["status"] if original else "missing",
                       original_error=original["error"] if original else None)
                if not original or original["status"] != "failed":
                    raise RuntimeError(
                        f"original queue job not terminal-failed: "
                        f"{original['status'] if original else 'missing'}"
                    )
                # A recovery job references the original run/session/job.
                state.enqueue_run_job("recovery", references={
                    "original_job_id": cfg["initial_job_id"],
                    "original_session_id": state.session_id,
                    "recovered_from_attempt": attempt - 1,
                })
                claimed = state.claim_own_job()
                _event(conn, cfg, "recovery_job_claimed", attribution="harness-provided",
                       job_id=claimed["id"],
                       references=claimed["payload"].get("references"))
        if attempt == 0:
            _step_execution(conn, cfg, "A", "PENDING")
            _step_execution(conn, cfg, "B", "PENDING")
            _step_execution(conn, cfg, "C", "PENDING")

        steps = state.completed_steps()

        if attempt >= 1:
            _event(
                conn, cfg, "recovery_started",
                completed_steps_before_recovery=sorted(steps.keys()),
                state_ref=state.checkpoint_ref(),
            )

        # -- Step A ----------------------------------------------------------
        if "A" not in steps:
            _event(conn, cfg, "step_started", step_id="A")
            _step_execution(conn, cfg, "A", "RUNNING", input_hash=sha("orders"))
            out_a = run_step_a()
            ref = state.persist_step("A", out_a, cfg)
            _event(conn, cfg, "step_completed", step_id="A",
                   output_hash=sha(out_a), checkpoint_ref=ref)
            _event(conn, cfg, "checkpoint_persisted", step_id="A", checkpoint_ref=ref)
            _step_execution(conn, cfg, "A", "COMPLETED", output_hash=sha(out_a), checkpoint_ref=ref)
        else:
            ref = state.checkpoint_ref()
            _event(conn, cfg, "checkpoint_loaded", step_id="A",
                   output_hash=sha(steps["A"]), checkpoint_ref=ref)
            _event(conn, cfg, "step_resumed", step_id="A",
                   note="step A already persisted; NOT re-executed")
            _step_execution(conn, cfg, "A", "COMPLETED", output_hash=sha(steps["A"]), checkpoint_ref=ref)

        if CrashPoint.AFTER_STEP_A_CHECKPOINT.value in crash_points and attempt == 0:
            markers.write_marker(
                run_id=cfg["run_id"], worker_id=cfg["worker_id"], attempt=attempt,
                crash_point=CrashPoint.AFTER_STEP_A_CHECKPOINT.value,
                operation_id="step-a",
            )
            _event(conn, cfg, "crash_marker_written", step_id="A",
                   crash_point=CrashPoint.AFTER_STEP_A_CHECKPOINT.value)
            _wait_for_kill()

        # -- Step B ----------------------------------------------------------
        if "B" not in steps:
            _event(conn, cfg, "step_started", step_id="B")
            _step_execution(conn, cfg, "B", "RUNNING", input_hash=sha("payment+supplier"))
            if CrashPoint.DURING_STEP_B.value in crash_points and attempt == 0:
                partial = run_step_b_partial()  # payment read done, supplier not
                # Record the interruption FIRST, then persist the crash marker:
                # the marker may trigger an immediate kill, so every durable
                # fact that the evidence depends on must already be committed.
                _step_execution(conn, cfg, "B", "INTERRUPTED")
                markers.write_marker(
                    run_id=cfg["run_id"], worker_id=cfg["worker_id"], attempt=attempt,
                    crash_point=CrashPoint.DURING_STEP_B.value,
                    operation_id="step-b-mid",
                )
                _event(conn, cfg, "crash_marker_written", step_id="B",
                       crash_point=CrashPoint.DURING_STEP_B.value)
                _wait_for_kill()
            out_b = run_step_b()
            ref = state.persist_step("B", out_b, cfg)
            _event(conn, cfg, "step_completed", step_id="B",
                   output_hash=sha(out_b), checkpoint_ref=ref)
            _event(conn, cfg, "checkpoint_persisted", step_id="B", checkpoint_ref=ref)
            _step_execution(conn, cfg, "B", "COMPLETED", output_hash=sha(out_b), checkpoint_ref=ref)
        else:
            ref = state.checkpoint_ref()
            _event(conn, cfg, "checkpoint_loaded", step_id="B",
                   output_hash=sha(steps["B"]), checkpoint_ref=ref)
            _event(conn, cfg, "step_resumed", step_id="B",
                   note="step B already persisted; NOT re-executed")
            _step_execution(conn, cfg, "B", "COMPLETED", output_hash=sha(steps["B"]), checkpoint_ref=ref)

        # -- Step C ----------------------------------------------------------
        _event(conn, cfg, "step_started", step_id="C")
        _step_execution(conn, cfg, "C", "RUNNING")
        steps = state.completed_steps()  # re-read persisted state; C needs A+B
        if "A" not in steps or "B" not in steps:
            raise RuntimeError(
                f"step C cannot run: persisted steps missing "
                f"(have {sorted(steps.keys())})"
            )
        out_c = run_step_c(steps["A"], steps["B"])
        ref = state.persist_step("C", out_c, cfg)
        _event(conn, cfg, "step_completed", step_id="C",
               output_hash=sha(out_c), checkpoint_ref=ref)
        _event(conn, cfg, "checkpoint_persisted", step_id="C", checkpoint_ref=ref)
        _step_execution(conn, cfg, "C", "COMPLETED", output_hash=sha(out_c), checkpoint_ref=ref)

        # -- finalize ----------------------------------------------------------
        if isinstance(state, AgnoState):
            if attempt == 0:
                state.complete_own_job()
            else:
                # recovery job (Harness-provided) completes normally
                state.complete_own_job()
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {HARNESS_SCHEMA}.runs SET status='completed', updated_at=now() WHERE run_id=%s",
                (cfg["run_id"],),
            )
        conn.commit()
        markers.write_marker(
            run_id=cfg["run_id"], worker_id=cfg["worker_id"], attempt=attempt,
            crash_point=CrashPoint.RUN_COMPLETED.value,
            operation_id=json.dumps({"final": out_c["investigation_result"]}),
        )
        _event(conn, cfg, "run_completed", final_result=out_c)
        state.close()
        return 0
    except Exception as exc:  # noqa: BLE001 - child boundary
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {HARNESS_SCHEMA}.runs SET status='failed', updated_at=now() WHERE run_id=%s",
                    (cfg["run_id"],),
                )
            conn.commit()
            markers.write_marker(
                run_id=cfg["run_id"], worker_id=cfg["worker_id"], attempt=attempt,
                crash_point="worker_error",
                operation_id=f"{type(exc).__name__}: {exc}",
            )
            _event(conn, cfg, "run_failed", error=f"{type(exc).__name__}: {exc}")
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
