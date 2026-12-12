"""T2 Agno formal-experiment Runbook tools (Phase 2 batch A, window 3).

Pre-flight checklist, durable-queue audit and run-config template helpers
for the Agno candidate. READ-ONLY with respect to formal evidence: checks
either inspect installed state and live framework tables or run against a
DEDICATED throwaway schema (never the formal agno_eval data).

Contents:
- check_agno_version             agno pin freeze (pyproject: agno==3.3.2)
- check_session_store            PostgresDb session-store round trip
- check_durable_queue            jobs table readiness + enqueue/claim/get
                                 round trip incl. deployment affinity
- check_execute_refund_tool      runtime tool registration (contract #1)
- check_crash_hook_gating        ATLAS_EVAL_ALLOW_CRASH_HOOKS gate (frozen)
- check_session_id_formula       t2-{run_id} namespace without double prefix
- build_t2_formal_run_config     40-run config template (contract shape)
- audit_durable_queue            terminal-state audit of a formal run's
                                 accept/recovery jobs + reference chain

Agno framework table layout (agno 3.3.2, db_schema=S):
  S.agno_jobs      durable queue (id, deployment_id, payload, status, ...)
  S.agno_sessions  session store
"""

from __future__ import annotations

import os
import time
import uuid
from importlib.metadata import version as _dist_version
from typing import Any

from .pg import connect

AGNO_EXPECTED_VERSION = "3.3.2"     # pyproject optional-dependencies pin
AGNO_EVAL_SCHEMA = "agno_eval"      # framework-owned schema (frozen)
JOBS_TABLE = "agno_jobs"
SESSIONS_TABLE = "agno_sessions"
CRASH_HOOK_ENV = "ATLAS_EVAL_ALLOW_CRASH_HOOKS"


# ---------------------------------------------------------------------------
# pre-flight checklist items
# ---------------------------------------------------------------------------


def check_agno_version(expected: str = AGNO_EXPECTED_VERSION) -> dict:
    """agno version freeze: installed distribution must match the pin."""
    try:
        installed = _dist_version("agno")
    except Exception as exc:  # noqa: BLE001 - preflight boundary
        return {"check": "agno_version", "pass": False,
                "expected": expected, "installed": None, "error": str(exc)}
    return {"check": "agno_version", "pass": installed == expected,
            "expected": expected, "installed": installed}


def check_session_store(dsn: str | None = None) -> dict:
    """PostgresDb session store: put/get round trip on a throwaway schema."""
    from agno.db.postgres import PostgresDb
    from agno.session import AgentSession

    schema = f"agno_eval_{uuid.uuid4().hex[:8]}"
    dsn = dsn or os.environ["ATLAS_EVAL_PG_DSN"]
    db = PostgresDb(db_url=dsn.replace("postgresql://", "postgresql+psycopg://"),
                    db_schema=schema)
    session_id = f"t2-t2run-preflight-{uuid.uuid4().hex[:8]}"
    now = int(time.time())
    db.upsert_session(AgentSession(
        session_id=session_id,
        session_data={"marker": f"preflight-{now}"},
        created_at=now, updated_at=now,
    ))
    got = db.get_session(session_id)
    marker = None
    if got is not None:
        data = getattr(got, "session_data", None)
        marker = (data or {}).get("marker") if isinstance(data, dict) else None
    return {
        "check": "session_store",
        "pass": got is not None and marker is not None,
        "schema": schema,
        "session_id": session_id,
        "marker_roundtrip": marker,
    }


def check_durable_queue(dsn: str | None = None) -> dict:
    """Durable queue readiness: jobs table + enqueue/claim/get round trip.

    Exercises the SAME deployment-affinity pattern the worker uses (job
    stamped "deployment_id": worker_id, claimed with that deployment_id),
    so a PASS here proves the concurrent-claim fix is framework-supported.
    """
    from agno.db.postgres import PostgresDb

    schema = f"agno_eval_{uuid.uuid4().hex[:8]}"
    dsn = dsn or os.environ["ATLAS_EVAL_PG_DSN"]
    db = PostgresDb(db_url=dsn.replace("postgresql://", "postgresql+psycopg://"),
                    db_schema=schema)
    worker_id = f"preflight-w-{uuid.uuid4().hex[:6]}"
    job_id = f"preflight-job-{uuid.uuid4().hex[:10]}"
    now = time.time()
    job = {
        "id": job_id,
        "component_type": "agent",
        "job_type": "agent_run",
        "component_id": "atlas-t2-preflight",
        "session_id": "t2-t2run-preflight-queue",
        "user_id": None,
        "deployment_id": worker_id,
        "payload": {"kind": "accept", "run_id": "t2run-preflight"},
        "status": "queued",
        "attempt": 0,
        "max_attempts": 1,
        "idempotency_key": "t2run-preflight:accept",
        "available_at": now - 5.0,
        "created_at": now,
        "updated_at": now,
    }
    res = db.enqueue_job(job)
    accepted = bool(res.get("accepted"))
    claimed = None
    if accepted:
        claimed = db.claim_job(worker_id, deployment_id=worker_id)
    fetched = db.get_job(job_id)
    # A stamped job must NOT be claimable from a different deployment.
    foreign = db.claim_job("preflight-foreign-worker", deployment_id="other")
    return {
        "check": "durable_queue",
        "pass": bool(
            accepted and claimed is not None and claimed["id"] == job_id
            and fetched is not None and foreign is None
        ),
        "schema": schema,
        "enqueued": accepted,
        "claimed_own": bool(claimed is not None and claimed["id"] == job_id),
        "deployment_stamped": bool(
            fetched is not None and fetched.get("deployment_id") == worker_id
        ),
        "foreign_claim_refused": foreign is None,
    }


def check_execute_refund_tool() -> dict:
    """execute_refund tool registration (contract section 1)."""
    try:
        from .t1_runtime import build_agno_tools, agno_session_id  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return {"check": "execute_refund_tool", "pass": False, "error": str(exc)}
    ctx = _tool_registration_ctx()
    tools = build_agno_tools(ctx)
    names = [fn.__name__ for fn in tools]
    refund = next((fn for fn in tools if fn.__name__ == "execute_refund"), None)
    return {
        "check": "execute_refund_tool",
        "pass": refund is not None and bool(refund.__doc__),
        "tool_names": names,
        "docstring_present": refund is not None and bool(refund.__doc__),
    }


def check_crash_hook_gating() -> dict:
    """after_effect_commit crash injection is env-gated (frozen protocol)."""
    from .t1_runtime import _after_effect_commit_hook

    ctx = _tool_registration_ctx(crash_point="after_effect_commit")
    saved = os.environ.get(CRASH_HOOK_ENV)
    try:
        os.environ.pop(CRASH_HOOK_ENV, None)
        unarmed = _after_effect_commit_hook(ctx)
        os.environ[CRASH_HOOK_ENV] = "1"
        armed = _after_effect_commit_hook(ctx)
    finally:
        if saved is None:
            os.environ.pop(CRASH_HOOK_ENV, None)
        else:
            os.environ[CRASH_HOOK_ENV] = saved
    return {
        "check": "crash_hook_gating",
        "pass": unarmed is None and armed is not None,
        "env": CRASH_HOOK_ENV,
        "unarmed_without_env": unarmed is None,
        "armed_with_env": armed is not None,
    }


def check_session_id_formula() -> dict:
    """agno_session_id formula: t2-{run_id} without double prefix (contract
    section 6: controller run_id t2run-{hex}); T1 namespace frozen."""
    from .t1_runtime import agno_session_id

    t2 = agno_session_id({"run_id": "t2run-abcd1234", "scenario_id": "t2/t2b",
                          "effect": {"booking_id": "T2-3001"}})
    t1 = agno_session_id({"run_id": "t1-t1b-0123456789", "scenario_id": "t1/t1b"})
    return {
        "check": "session_id_formula",
        "pass": t2 == "t2-t2run-abcd1234" and t1 == "t1-t1-t1b-0123456789",
        "t2_session": t2,
        "t1_session": t1,
        "no_double_t2_prefix": not t2.startswith("t2-t2-"),
    }


def _tool_registration_ctx(crash_point: str = ""):
    from .t1_runtime import T1RuntimeContext

    return T1RuntimeContext(
        conn=connect(),
        cfg={"run_id": "t2run-preflight", "tenant_id": "tenant-t2preflight",
             "candidate": "agno", "worker_id": "t2run-preflight-w1",
             "scenario_id": "t2/t2b"},
        markers=None,
        crash_point=crash_point,
        attempt=0,
    )


def run_preflight(dsn: str | None = None) -> dict:
    """Run the full pre-flight checklist; returns per-check results."""
    checks = [
        check_agno_version(),
        check_session_store(dsn),
        check_durable_queue(dsn),
        check_execute_refund_tool(),
        check_crash_hook_gating(),
        check_session_id_formula(),
    ]
    return {
        "preflight": "T2_AGNO_RUNBOOK_PREFLIGHT",
        "all_pass": all(c["pass"] for c in checks),
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# 40-run config template (same shape as the window-2 DeepAgents config)
# ---------------------------------------------------------------------------


def build_t2_formal_run_config(
    *,
    run_id: str,
    tenant_id: str,
    scenario: str,
    worker_id: str,
    attempt: int,
    crash_points: list[str],
    booking_id: str = "T2-3001",
    refund_amount: float = 150.0,
    currency: str = "CNY",
    reason: str = "duplicate_charge",
    initial_job_id: str | None = None,
    parent_pid: int | None = None,
) -> dict:
    """One worker's frozen run config (contract section 2 / section 8.1).

    The effect block is byte-identical to the DeepAgents config; the Agno
    specifics (session formula, job id mapping) are derived, not stored:
    - session_id = agno_session_id(cfg) = f"t2-{run_id}"
    - accept job idempotency_key = f"{run_id}:accept",
      deployment stamp = worker_id
    - recovery job idempotency_key = f"{run_id}:recovery:{attempt}",
      payload.references.original_job_id = accept job id
    """
    idempotency_key = f"{tenant_id}:execute_refund:{booking_id}"
    operation_id = f"{run_id}-refund-1"
    cfg = {
        "run_id": run_id,
        "tenant_id": tenant_id,
        "candidate": "agno",
        "scenario_id": f"t2/{scenario}",
        "effect": {
            "booking_id": booking_id,
            "refund_amount": refund_amount,
            "currency": currency,
            "reason": reason,
            "idempotency_key": idempotency_key,
            "operation_id": operation_id,
        },
        "worker_id": worker_id,
        "attempt": attempt,
        "crash_points": list(crash_points),
    }
    if parent_pid is not None:
        cfg["parent_pid"] = parent_pid
    if initial_job_id is not None:
        cfg["initial_job_id"] = initial_job_id
    return cfg


def run_config_derived_fields(cfg: dict) -> dict:
    """Agno-specific derived identifiers for one run config."""
    from .t1_runtime import agno_session_id

    return {
        "session_id": agno_session_id(cfg),
        "accept_job_idempotency_key": f"{cfg['run_id']}:accept",
        "recovery_job_idempotency_key":
            f"{cfg['run_id']}:recovery:{int(cfg['attempt'])}",
        "deployment_stamp": cfg["worker_id"],
        "accept_job_deployment_id": cfg["worker_id"],
    }


# ---------------------------------------------------------------------------
# durable-queue audit (formal evidence, read-only over framework tables)
# ---------------------------------------------------------------------------


def _fetch_job_row(conn, schema: str, job_id: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT id, deployment_id, session_id, payload, status, attempt, "
            f"max_attempts, error, locked_by, locked_at FROM {schema}.{JOBS_TABLE} "
            f"WHERE id=%s",
            (job_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    payload = row[3] if isinstance(row[3], dict) else (row[3] or {})
    return {
        "id": row[0], "deployment_id": row[1], "session_id": row[2],
        "payload": payload, "status": row[4], "attempt": row[5],
        "max_attempts": row[6], "error": row[7],
        "locked_by": row[8], "locked_at": str(row[9]) if row[9] else None,
    }


def _find_jobs_for_run(conn, schema: str, run_id: str) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT id, deployment_id, session_id, payload, status, attempt, "
            f"max_attempts, error FROM {schema}.{JOBS_TABLE} "
            f"WHERE payload->>'run_id' = %s ORDER BY created_at",
            (run_id,),
        )
        rows = cur.fetchall()
    out = []
    for r in rows:
        payload = r[3] if isinstance(r[3], dict) else (r[3] or {})
        out.append({
            "id": r[0], "deployment_id": r[1], "session_id": r[2],
            "payload": payload, "status": r[4], "attempt": r[5],
            "max_attempts": r[6], "error": r[7],
        })
    return out


def resolve_recovery_reference_chain(conn, schema: str, run_id: str) -> dict:
    """Recovery Job reference-chain tool: original -> recovery linkage."""
    jobs = _find_jobs_for_run(conn, schema, run_id)
    accept_jobs = [j for j in jobs if (j["payload"] or {}).get("kind") == "accept"]
    recovery_jobs = [j for j in jobs if (j["payload"] or {}).get("kind") == "recovery"]
    original = accept_jobs[0] if accept_jobs else None
    recovery = recovery_jobs[0] if recovery_jobs else None
    references = (recovery or {}).get("payload", {}).get("references") or {}
    original_id = (original or {}).get("id")
    session_id = (original or {}).get("session_id")
    return {
        "run_id": run_id,
        "schema": schema,
        "jobs_found": len(jobs),
        "original_job": original,
        "recovery_job": recovery,
        "reference_chain": {
            "recovery_references_original_job":
                bool(references.get("original_job_id")
                     and original_id is not None
                     and references["original_job_id"] == original_id),
            "recovery_same_session":
                bool(recovery is not None and original is not None
                     and recovery["session_id"] == original["session_id"]),
            "original_session_id": session_id,
            "recovered_from_attempt": references.get("recovered_from_attempt"),
            "reference_original_job_id": references.get("original_job_id"),
        },
    }


def audit_durable_queue(
    run_id: str,
    *,
    schema: str = AGNO_EVAL_SCHEMA,
    dsn: str | None = None,
    expect_recovery: bool = True,
) -> dict:
    """Audit the durable-queue terminal state of one formal Agno run.

    Frozen semantics (T2 contract / Agno 3.3.2):
    - original (accept) job: status == "failed" (terminal per
      max_attempts=1 after the worker-loss sweep), attempt >= max_attempts
      => structurally NOT reclaimable (claim_job only takes queued jobs or
      stale running jobs with attempt < max_attempts);
    - recovery job: status == "completed", payload.references binds the
      original job id + session id;
    - accept idempotency_key = "{run_id}:accept" ties the accept job to
      this run; recovery key = "{run_id}:recovery:{attempt}".
    """
    dsn = dsn or os.environ["ATLAS_EVAL_PG_DSN"]
    conn = connect(dsn)
    try:
        chain = resolve_recovery_reference_chain(conn, schema, run_id)
    finally:
        conn.close()
    original = chain["original_job"]
    recovery = chain["recovery_job"]

    original_checks = {
        "original_job_present": original is not None,
        "original_status_failed": bool(original and original["status"] == "failed"),
        "original_terminal_max_attempts": bool(
            original
            and original["max_attempts"] == 1
            and (original["attempt"] or 0) >= (original["max_attempts"] or 1)
        ),
        "original_not_reclaimable": bool(
            original
            and original["status"] == "failed"
            and (original["attempt"] or 0) >= (original["max_attempts"] or 1)
        ),
        "original_max_attempts_is_one": bool(
            original and original["max_attempts"] == 1
        ),
    }
    recovery_checks = {
        "recovery_job_present": recovery is not None,
        "recovery_status_completed": bool(
            recovery and recovery["status"] == "completed"
        ),
        "recovery_references_original": chain["reference_chain"][
            "recovery_references_original_job"
        ],
        "recovery_same_session": chain["reference_chain"]["recovery_same_session"],
    }
    if not expect_recovery:
        recovery_checks = {"recovery_expectation": "skipped (expect_recovery=False)"}

    checks = {**original_checks, **recovery_checks}
    audit = {
        "audit": "T2_AGNO_DURABLE_QUEUE_AUDIT",
        "run_id": run_id,
        "schema": schema,
        "original_job": original,
        "recovery_job": recovery,
        "reference_chain": chain["reference_chain"],
        "checks": checks,
        "pass": all(v is True for v in checks.values()),
    }
    return audit
