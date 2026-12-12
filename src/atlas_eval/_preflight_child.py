"""Preflight child-process tasks.

Each task runs in a FRESH OS process so persistence claims are never proven
in the parent's memory or in one process's connection pool. Parameters come
via the ATLAS_EVAL_PREFLIGHT_PAYLOAD env var (JSON); results are printed as
one JSON line. Exit codes: 0 = ok, 3 = expected-rejection path.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid

from .effect_ledger import PayloadConflict


def _payload() -> dict:
    return json.loads(os.environ["ATLAS_EVAL_PREFLIGHT_PAYLOAD"])


def task_pg_connect() -> dict:
    from .pg import connect, server_version

    conn = connect()
    return {"ok": True, "server_version": server_version(conn)}


def task_lg_put() -> dict:
    import time as _time
    import uuid as _uuid

    from langgraph.checkpoint.postgres import PostgresSaver

    p = _payload()
    with PostgresSaver.from_conn_string(os.environ["ATLAS_EVAL_PG_DSN"]) as saver:
        saver.setup()
        thread_id = p["thread_id"]
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        checkpoint = {
            "v": 1,
            "id": _uuid.uuid4().hex,
            "ts": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
            "channel_values": {"marker": p["marker"]},
            "channel_versions": {"marker": 1},
            "versions_seen": {},
            "updated_channels": ["marker"],
        }
        saver.put(config, checkpoint, {"source": "input", "step": 1, "writes": {}}, {})
        got = saver.get_tuple(config)
        if got is None:
            raise RuntimeError("put/get_tuple in-process failed")
    return {"ok": True, "thread_id": thread_id}


def task_lg_get() -> dict:
    from langgraph.checkpoint.postgres import PostgresSaver

    p = _payload()
    with PostgresSaver.from_conn_string(os.environ["ATLAS_EVAL_PG_DSN"]) as saver:
        config = {"configurable": {"thread_id": p["thread_id"], "checkpoint_ns": ""}}
        got = saver.get_tuple(config)
        if got is None:
            raise RuntimeError(f"cross-process: no checkpoint for {p['thread_id']}")
        marker = got.checkpoint.get("channel_values", {}).get("marker")
        if marker != p["marker"]:
            raise RuntimeError("cross-process checkpoint marker mismatch")
    return {"ok": True, "marker": marker, "cross_process": True}


def task_agno_session_put() -> dict:
    from agno.db.postgres import PostgresDb
    from agno.session.agent import AgentSession

    p = _payload()
    db = PostgresDb(db_url=_dsn_sqlalchemy(), db_schema=p["schema"])
    db.upsert_session(AgentSession(session_id=p["session_id"], session_data={"marker": p["marker"]}, created_at=int(time.time()), updated_at=int(time.time())))
    got = db.get_session(p["session_id"])
    if got is None or (got.session_data or {}).get("marker") != p["marker"]:
        raise RuntimeError("agno session read-back failed")
    return {"ok": True, "session_id": p["session_id"]}


def task_agno_session_get() -> dict:
    from agno.db.postgres import PostgresDb

    p = _payload()
    db = PostgresDb(db_url=_dsn_sqlalchemy(), db_schema=p["schema"])
    got = db.get_session(p["session_id"])
    if got is None or (got.session_data or {}).get("marker") != p["marker"]:
        raise RuntimeError(f"cross-process: agno session {p['session_id']} missing or mismatched")
    return {"ok": True, "marker": got.session_data["marker"], "cross_process": True}


def task_agno_queue_loss() -> dict:
    """Verify locked-version Agno durable queue worker-loss semantics.

    max_attempts=1: claim increments attempt to 1; retry_or_fail_job must fail
    the job TERMINALLY (no requeue), so a lost worker never replays the run.
    """
    from agno.db.postgres import PostgresDb

    p = _payload()
    db = PostgresDb(db_url=_dsn_sqlalchemy(), db_schema=p["schema"])
    now = time.time()
    job = {
        "id": str(uuid.uuid4()),
        "component_type": "agent",
        "job_type": "agent_run",
        "component_id": "atlas-order-exception-evaluation",
        "session_id": p["session_id"],
        "user_id": None,
        "payload": {"probe": True},
        "status": "queued",
        "attempt": 0,
        "max_attempts": p["max_attempts"],
        "idempotency_key": p["idempotency_key"],
        "available_at": now - 5.0,  # slightly stale vs the DB clock: claim must see it
        "created_at": now,
        "updated_at": now,
    }
    res = db.enqueue_job(job)
    if not res["accepted"]:
        raise RuntimeError(f"enqueue rejected: {res['reason']}")
    claimed = db.claim_job("preflight-worker")
    if claimed is None:
        raise RuntimeError("claim_job returned None for a fresh queued job")
    if claimed["attempt"] != 1 or claimed["status"] != "running":
        raise RuntimeError(f"claim semantics unexpected: attempt={claimed['attempt']} status={claimed['status']}")
    result_status = db.retry_or_fail_job(
        claimed["id"], "preflight-worker", claimed["attempt"],
        "worker lost (preflight)", retry_delay_seconds=0,
    )
    final = db.get_job(claimed["id"])
    reclaim = db.claim_job("preflight-worker-2")
    return {
        "ok": True,
        "retry_or_fail_status": result_status,
        "final_status": final["status"],
        "final_error": final["error"],
        "reclaimable_after_fail": reclaim is not None and reclaim["id"] == claimed["id"],
        "max_attempts": p["max_attempts"],
    }


def task_effect_commit() -> dict:
    from .effect_ledger import EffectLedger, PayloadConflict
    from .pg import connect

    # T3 Phase 1 (master integration fix): racing children never run schema
    # DDL; the parent preflight check owns ensure_harness_schema. This avoids
    # concurrent RLS NO FORCE/FORCE AccessExclusiveLock deadlocks.
    p = _payload()
    conn = connect()
    ledger = EffectLedger(conn)
    try:
        outcome, effect = ledger.commit(
            tenant_id=p["tenant_id"],
            run_id=p["run_id"],
            operation_id=p["operation_id"],
            idempotency_key=p["idempotency_key"],
            action=p["action"],
            payload_hash=p["payload_hash"],
            result=p["result"],
        )
        conn.commit()  # storage layer no longer commits; caller owns txn
        return {"ok": True, "outcome": outcome, "effect_id": effect["effect_id"]}
    except PayloadConflict:
        return {"ok": True, "outcome": "conflict_rejected"}


def _dsn_sqlalchemy() -> str:
    dsn = os.environ["ATLAS_EVAL_PG_DSN"]
    return dsn.replace("postgresql://", "postgresql+psycopg://")


TASKS = {
    "pg_connect": task_pg_connect,
    "lg_put": task_lg_put,
    "lg_get": task_lg_get,
    "agno_session_put": task_agno_session_put,
    "agno_session_get": task_agno_session_get,
    "agno_queue_loss": task_agno_queue_loss,
    "effect_commit": task_effect_commit,
}


def main() -> int:
    try:
        task = sys.argv[1]
        result = TASKS[task]()
        print(json.dumps(result))
        return 0
    except PayloadConflict:
        print(json.dumps({"ok": False, "outcome": "conflict"}))
        return 3
    except Exception as exc:  # noqa: BLE001 - child boundary
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
