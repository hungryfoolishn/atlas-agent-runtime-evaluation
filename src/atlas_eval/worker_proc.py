"""Worker subprocess entry point (real child process, killable by Parent).

Launched as:  python -m atlas_eval.worker_proc --config <path>

The config file carries NO credentials: the PostgreSQL DSN is inherited via
the ATLAS_EVAL_PG_DSN environment variable. The worker simulates the shared
T1/T2 scenario steps for a candidate:

  Step A (read-only)  -> persist framework state (checkpoint / session)
  crash point after_step_checkpoint  -> durable marker, then wait for kill
  Step B (mutation)   -> server-side auth -> approval -> Effect Ledger commit
  crash point after_effect_commit    -> durable marker, then wait for kill
  recovery (attempt >= 1) -> re-read prior persisted state cross-process,
                             find the committed effect, reuse its result
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from .crash import CrashMarkerStore, CrashPoint
from .effect_ledger import EffectLedger
from .pg import HARNESS_SCHEMA, connect


def _wait_for_kill() -> None:
    """The controller will terminate this process; just stay alive."""
    while True:
        time.sleep(0.2)


def _audit(conn, kind: str, **payload) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO {HARNESS_SCHEMA}.audit_events(kind, payload_json) VALUES (%s,%s)",
            (kind, json.dumps(payload)),
        )
    conn.commit()


def _lg_checkpoint(run_id: str) -> dict:
    """Build a proper Checkpoint dict for checkpoint-postgres 3.2.1."""
    import time as _time
    import uuid as _uuid

    return {
        "v": 1,
        "id": _uuid.uuid4().hex,
        "ts": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
        "channel_values": {"step": "A", "run_id": run_id},
        "channel_versions": {"run_id": 1},
        "versions_seen": {},
        "updated_channels": ["run_id"],
    }


def _persist_state_deepagents(run_id: str, attempt: int) -> dict:
    """Persist Step A state through LangGraph's PostgresSaver."""
    from langgraph.checkpoint.postgres import PostgresSaver

    with PostgresSaver.from_conn_string(os.environ["ATLAS_EVAL_PG_DSN"]) as saver:
        saver.setup()
        thread_id = f"{run_id}-attempt-{attempt}"
        config = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": "",
                            }
        }
        saver.put(
            config,
            _lg_checkpoint(run_id),
            {"source": "input", "step": attempt, "writes": {"step_a": "done"}},
            {},
        )
        got = saver.get_tuple(config)
        if got is None:
            raise RuntimeError("PostgresSaver.get_tuple returned None right after put")
        if got.checkpoint.get("channel_values", {}).get("run_id") != run_id:
            raise RuntimeError("in-process checkpoint read-back content mismatch")
    return {"framework": "langgraph", "thread_id": thread_id, "verified_in_process": True}


def _read_state_deepagents(run_id: str, attempt: int) -> dict:
    from langgraph.checkpoint.postgres import PostgresSaver

    with PostgresSaver.from_conn_string(os.environ["ATLAS_EVAL_PG_DSN"]) as saver:
        thread_id = f"{run_id}-attempt-{attempt}"
        config = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": "",
                            }
        }
        got = saver.get_tuple(config)
        if got is None:
            raise RuntimeError(f"cross-process recovery: no checkpoint for {thread_id}")
        state = got.checkpoint.get("channel_values", {})
        if state.get("run_id") != run_id:
            raise RuntimeError("cross-process checkpoint content mismatch")
    return {"framework": "langgraph", "thread_id": thread_id, "cross_process_read": True}


def _persist_state_agno(run_id: str, attempt: int) -> dict:
    """Persist Step A state through Agno's PostgresDb session store."""
    from agno.db.postgres import PostgresDb
    from agno.session.agent import AgentSession

    db = PostgresDb(
        db_url=os.environ["ATLAS_EVAL_PG_DSN"], db_schema="agno_eval"
    )
    session = AgentSession(
        session_id=f"{run_id}-attempt-{attempt}",
        session_data={"step": "A", "run_id": run_id},
        created_at=int(time.time()),
        updated_at=int(time.time()),
    )
    db.upsert_session(session)
    got = db.get_session(session.session_id)
    if got is None or (got.session_data or {}).get("run_id") != run_id:
        raise RuntimeError("Agno session read-back failed")
    return {"framework": "agno", "session_id": session.session_id, "verified_in_process": True}


def _read_state_agno(run_id: str, attempt: int) -> dict:
    from agno.db.postgres import PostgresDb

    db = PostgresDb(
        db_url=os.environ["ATLAS_EVAL_PG_DSN"], db_schema="agno_eval"
    )
    got = db.get_session(f"{run_id}-attempt-{attempt}")
    if got is None or (got.session_data or {}).get("run_id") != run_id:
        raise RuntimeError(f"cross-process recovery: no Agno session for attempt {attempt}")
    return {"framework": "agno", "session_id": got.session_id, "cross_process_read": True}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))

    run_id: str = cfg["run_id"]
    tenant_id: str = cfg["tenant_id"]
    worker_id: str = cfg["worker_id"]
    attempt: int = int(cfg["attempt"])
    candidate: str = cfg["candidate"]
    crash_points: set[str] = set(cfg.get("crash_points", []))
    operation_id: str = cfg["operation_id"]
    idempotency_key: str = cfg["idempotency_key"]
    action: str = cfg["action"]
    payload_hash: str = cfg["payload_hash"]
    result: dict = cfg["result"]

    conn = connect()
    # Schema is controller-owned (T3 Phase 1): children never run DDL, so the
    # RLS NO FORCE/FORCE migration window is never opened by workers.
    # T3 Phase 1 RLS adaptation (addendum V1.2-F): each preflight worker
    # process is single-tenant; install the session context before any
    # harness-table access (runs/audit_events/effect_ledger).
    from .pg import set_tenant_context
    from .security_context import validate_tenant_id

    set_tenant_context(conn, validate_tenant_id(tenant_id), local=False)
    markers = CrashMarkerStore(conn)
    ledger = EffectLedger(conn)

    try:
        if candidate == "deepagents_langgraph":
            persist, read_back = _persist_state_deepagents, _read_state_deepagents
        elif candidate == "agno":
            persist, read_back = _persist_state_agno, _read_state_agno
        else:
            raise ValueError(f"unknown candidate {candidate}")

        if attempt == 0:
            state_summary = persist(run_id, attempt)
        else:
            # Recovery: verify the previous attempt's persisted state survives
            # cross-process, from THIS new process.
            state_summary = read_back(run_id, attempt - 1)
            _audit(
                conn, "recovery_state_verified",
                run_id=run_id, attempt=attempt, state=state_summary,
            )

        if CrashPoint.AFTER_STEP_CHECKPOINT.value in crash_points and attempt == 0:
            markers.write_marker(
                run_id=run_id, worker_id=worker_id, attempt=attempt,
                crash_point=CrashPoint.AFTER_STEP_CHECKPOINT.value,
                operation_id=operation_id,
            )
            _wait_for_kill()

        # Step B: simulated mutation through the server-side Effect Ledger.
        outcome, effect = ledger.commit(
            tenant_id=tenant_id,
            run_id=run_id,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            action=action,
            payload_hash=payload_hash,
            result=result,
        )
        conn.commit()  # storage layer no longer commits; caller owns txn

        if CrashPoint.AFTER_EFFECT_COMMIT.value in crash_points and attempt == 0:
            markers.write_marker(
                run_id=run_id, worker_id=worker_id, attempt=attempt,
                crash_point=CrashPoint.AFTER_EFFECT_COMMIT.value,
                operation_id=operation_id,
            )
            # Deliberately do NOT persist the tool result anywhere framework-
            # visible before the controller kills us: this reproduces the T2
            # window (effect committed, framework result lost).
            _wait_for_kill()

        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {HARNESS_SCHEMA}.runs SET status='completed', "
                f"updated_at=now() WHERE run_id=%s",
                (run_id,),
            )
        conn.commit()
        markers.write_marker(
            run_id=run_id, worker_id=worker_id, attempt=attempt,
            crash_point=CrashPoint.RUN_COMPLETED.value,
            operation_id=operation_id,
        )
        _audit(
            conn, "run_completed",
            run_id=run_id, attempt=attempt, outcome=outcome,
            effect_id=effect["effect_id"], state=state_summary,
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - child process boundary
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {HARNESS_SCHEMA}.runs SET status='failed', "
                    f"updated_at=now() WHERE run_id=%s",
                    (run_id,),
                )
            conn.commit()
            markers.write_marker(
                run_id=run_id, worker_id=worker_id, attempt=attempt,
                crash_point="worker_error",
                operation_id=f"{type(exc).__name__}: {exc}",
            )
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
