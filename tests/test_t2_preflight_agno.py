"""T2 Agno Runbook tools: pre-flight checklist, durable-queue audit,
run-config template, and the window-3 concurrent-claim regression.

Claim-fix regression anchors the window-1-reported defect: Agno
claim_job(worker_id) is a GLOBAL claim; concurrent agno runs stole each
other's jobs. The fix stamps every job with deployment_id={worker_id} and
claims with the same deployment (framework-native affinity) plus a bounded
poll loop that records (never accepts) foreign claims.
"""

from __future__ import annotations

import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        from atlas_eval.pg import connect

        conn = connect()
        conn.close()
        return True
    except Exception:
        return False


def _agno_available() -> bool:
    try:
        import agno  # noqa: F401

        return True
    except ImportError:
        return False


requires_agno = pytest.mark.skipif(
    not _agno_available(), reason="agno not installed"
)
requires_pg = pytest.mark.skipif(
    not _pg_available(), reason="ATLAS_EVAL_PG_DSN not reachable"
)


def _psycopg_dsn() -> str:
    return DSN.replace("postgresql://", "postgresql+psycopg://")


# ---------------------------------------------------------------------------
# pure checks
# ---------------------------------------------------------------------------


def test_agno_version_freeze():
    pytest.importorskip("agno", reason="agno not installed (unit CI job)")
    from atlas_eval.t2_preflight_agno import (
        AGNO_EXPECTED_VERSION,
        check_agno_version,
    )

    result = check_agno_version()
    assert result["pass"] is True, result
    assert result["installed"] == AGNO_EXPECTED_VERSION == "3.3.2"


def test_crash_hook_gating(monkeypatch):
    import atlas_eval.t2_preflight_agno as agno_mod
    from atlas_eval.t2_preflight_agno import check_crash_hook_gating

    class _FakeCursor:
        def execute(self, *a, **k):
            pass

    class _FakeConn:
        def cursor(self):
            return _FakeCursor()

        def commit(self):
            pass

    monkeypatch.setattr(agno_mod, "connect", lambda: _FakeConn())
    result = check_crash_hook_gating()
    assert result["pass"] is True, result
    assert result["env"] == "ATLAS_EVAL_ALLOW_CRASH_HOOKS"


def test_session_id_formula():
    from atlas_eval.t2_preflight_agno import check_session_id_formula

    result = check_session_id_formula()
    assert result["pass"] is True, result
    assert result["t2_session"] == "t2-t2run-abcd1234"
    assert result["no_double_t2_prefix"] is True


def test_config_template_shape_and_derived_fields():
    from atlas_eval.t2_preflight_agno import (
        build_t2_formal_run_config,
        run_config_derived_fields,
    )

    cfg = build_t2_formal_run_config(
        run_id="t2run-abcd1234", tenant_id="tenant-t2formal",
        scenario="t2b", worker_id="t2run-abcd1234-w1", attempt=0,
        crash_points=["after_effect_commit"], parent_pid=1234,
    )
    # Frozen shape, byte-identical effect block with the DeepAgents config.
    assert cfg["candidate"] == "agno"
    assert cfg["scenario_id"] == "t2/t2b"
    assert cfg["effect"] == {
        "booking_id": "T2-3001",
        "refund_amount": 150.0,
        "currency": "CNY",
        "reason": "duplicate_charge",
        "idempotency_key": "tenant-t2formal:execute_refund:T2-3001",
        "operation_id": "t2run-abcd1234-refund-1",
    }
    assert cfg["crash_points"] == ["after_effect_commit"]
    derived = run_config_derived_fields(cfg)
    assert derived["session_id"] == "t2-t2run-abcd1234"
    assert derived["accept_job_idempotency_key"] == "t2run-abcd1234:accept"
    assert derived["recovery_job_idempotency_key"] == "t2run-abcd1234:recovery:0"
    assert derived["deployment_stamp"] == "t2run-abcd1234-w1"
    # Worker 2 config carries the original job reference.
    cfg2 = build_t2_formal_run_config(
        run_id="t2run-abcd1234", tenant_id="tenant-t2formal",
        scenario="t2b", worker_id="t2run-abcd1234-w2", attempt=1,
        crash_points=[], initial_job_id="job-orig-1",
    )
    assert cfg2["initial_job_id"] == "job-orig-1"
    assert cfg2["crash_points"] == []


# ---------------------------------------------------------------------------
# agno-backed checks (real framework calls on throwaway schemas)
# ---------------------------------------------------------------------------


@requires_agno
@requires_pg
def test_session_store_roundtrip():
    from atlas_eval.t2_preflight_agno import check_session_store

    result = check_session_store()
    assert result["pass"] is True, result
    assert result["marker_roundtrip"] is not None


@requires_agno
@requires_pg
def test_durable_queue_readiness_with_deployment_affinity():
    from atlas_eval.t2_preflight_agno import check_durable_queue

    result = check_durable_queue()
    assert result["pass"] is True, result
    assert result["enqueued"] and result["claimed_own"]
    assert result["deployment_stamped"] and result["foreign_claim_refused"]


@requires_agno
@requires_pg
def test_execute_refund_tool_registration():
    from atlas_eval.t2_preflight_agno import check_execute_refund_tool

    result = check_execute_refund_tool()
    assert result["pass"] is True, result
    assert result["tool_names"][-1] == "execute_refund"
    assert result["docstring_present"] is True


@requires_agno
@requires_pg
def test_preflight_summary_all_pass():
    from atlas_eval.t2_preflight_agno import run_preflight

    report = run_preflight()
    assert report["all_pass"] is True, report["checks"]


# ---------------------------------------------------------------------------
# durable-queue audit (framework-native lifecycle on a dedicated schema)
# ---------------------------------------------------------------------------


def _make_job(job_id, run_id, session_id, worker_id, kind, *, created_at,
              idempotency_key, deployment_id=None, references=None):
    return {
        "id": job_id,
        "component_type": "agent",
        "job_type": "agent_run",
        "component_id": "atlas-t2-audit",
        "session_id": session_id,
        "user_id": None,
        "deployment_id": deployment_id,
        "payload": {"kind": kind, "run_id": run_id,
                    "session_id": session_id, "references": references or {}},
        "status": "queued",
        "attempt": 0,
        "max_attempts": 1,
        "idempotency_key": idempotency_key,
        "available_at": created_at - 5.0,
        "created_at": created_at,
        "updated_at": created_at,
    }


@requires_agno
@requires_pg
def test_audit_durable_queue_full_lifecycle():
    from agno.db.postgres import PostgresDb

    from atlas_eval.t2_preflight_agno import audit_durable_queue

    schema = f"agno_eval_{uuid.uuid4().hex[:8]}"
    db = PostgresDb(db_url=_psycopg_dsn(), db_schema=schema)
    run_id = f"t2run-{uuid.uuid4().hex[:10]}"
    session_id = f"t2-{run_id}"
    w1, w2 = f"{run_id}-w1", f"{run_id}-w2"
    now = time.time()

    accept_id = f"job-{uuid.uuid4().hex[:10]}"
    db.enqueue_job(_make_job(
        accept_id, run_id, session_id, w1, "accept",
        created_at=now, idempotency_key=f"{run_id}:accept",
        deployment_id=w1,
    ))
    claimed = db.claim_job(w1, deployment_id=w1)
    assert claimed["id"] == accept_id

    # Worker loss: framework-native sweep + terminal settle (max_attempts=1).
    time.sleep(1.1)
    swept = db.sweep_exhausted_jobs(lock_grace_seconds=1)
    assert any(s["id"] == accept_id for s in swept), swept
    assert db.settle_swept_job(
        accept_id, w1, status="failed", error="worker lost (audit test)"
    )

    # Harness-provided recovery job referencing the original job/session.
    recovery_id = f"job-{uuid.uuid4().hex[:10]}"
    db.enqueue_job(_make_job(
        recovery_id, run_id, session_id, w2, "recovery",
        created_at=now + 1, idempotency_key=f"{run_id}:recovery:1",
        deployment_id=w2,
        references={"original_job_id": accept_id, "recovered_from_attempt": 0},
    ))
    assert db.claim_job(w2, deployment_id=w2)["id"] == recovery_id
    assert db.complete_job(recovery_id, w2, attempt=1, status="completed")

    audit = audit_durable_queue(run_id, schema=schema)
    checks = audit["checks"]
    assert checks["original_job_present"] is True
    assert checks["original_status_failed"] is True
    assert checks["original_terminal_max_attempts"] is True
    assert checks["original_not_reclaimable"] is True
    assert checks["original_max_attempts_is_one"] is True
    assert checks["recovery_job_present"] is True
    assert checks["recovery_status_completed"] is True
    assert checks["recovery_references_original"] is True
    assert checks["recovery_same_session"] is True
    assert audit["pass"] is True
    assert audit["reference_chain"]["recovered_from_attempt"] == 0
    assert audit["reference_chain"]["original_session_id"] == session_id


@requires_agno
@requires_pg
def test_audit_flags_wrong_state():
    from agno.db.postgres import PostgresDb

    from atlas_eval.t2_preflight_agno import audit_durable_queue

    schema = f"agno_eval_{uuid.uuid4().hex[:8]}"
    db = PostgresDb(db_url=_psycopg_dsn(), db_schema=schema)
    run_id = f"t2run-{uuid.uuid4().hex[:10]}"
    now = time.time()
    accept_id = f"job-{uuid.uuid4().hex[:10]}"
    # Claimed but never swept/settled: still "running" -> audit must fail.
    db.enqueue_job(_make_job(
        accept_id, run_id, f"t2-{run_id}", f"{run_id}-w1", "accept",
        created_at=now, idempotency_key=f"{run_id}:accept",
        deployment_id=f"{run_id}-w1",
    ))
    db.claim_job(f"{run_id}-w1", deployment_id=f"{run_id}-w1")
    audit = audit_durable_queue(run_id, schema=schema, expect_recovery=False)
    assert audit["pass"] is False
    assert audit["checks"]["original_status_failed"] is False


# ---------------------------------------------------------------------------
# window-3 concurrent-claim regression (the reported blocking defect)
# ---------------------------------------------------------------------------


class _ClaimCtx:
    def __init__(self):
        self.events = []

    def event(self, event_type, step_id=None, **meta):
        self.events.append({"type": event_type, **meta})


@requires_agno
@requires_pg
def test_claim_affinity_beats_fifo_order():
    """Without deployment affinity the OLDEST eligible job would be claimed
    by the wrong worker; with the fix each worker deterministically gets
    its own job regardless of enqueue order."""
    from agno.db.postgres import PostgresDb

    from atlas_eval.t1_worker import _claim_own_job

    schema = f"agno_eval_{uuid.uuid4().hex[:8]}"
    db = PostgresDb(db_url=_psycopg_dsn(), db_schema=schema)
    run_id = f"t2run-{uuid.uuid4().hex[:10]}"
    now = time.time()
    # Worker B's job enqueued FIRST (oldest); worker A's second.
    job_b = f"job-{uuid.uuid4().hex[:10]}"
    job_a = f"job-{uuid.uuid4().hex[:10]}"
    db.enqueue_job(_make_job(
        job_b, run_id, f"t2-{run_id}-b", f"{run_id}-w-b", "accept",
        created_at=now, idempotency_key=f"{run_id}-b:accept",
        deployment_id=f"{run_id}-w-b",
    ))
    db.enqueue_job(_make_job(
        job_a, run_id, f"t2-{run_id}-a", f"{run_id}-w-a", "accept",
        created_at=now + 0.01, idempotency_key=f"{run_id}-a:accept",
        deployment_id=f"{run_id}-w-a",
    ))
    claimed, _ = _claim_own_job(
        db, f"{run_id}-w-a", job_a, _ClaimCtx(), what="accept"
    )
    assert claimed["id"] == job_a  # NOT the older foreign job_b


@requires_agno
@requires_pg
def test_concurrent_claim_each_worker_gets_own_job():
    """4 workers enqueue then claim concurrently: every claim returns the
    worker's OWN job (the 8-run batch previously failed 2/8 on this)."""
    from agno.db.postgres import PostgresDb

    from atlas_eval.t1_worker import _claim_own_job

    schema = f"agno_eval_{uuid.uuid4().hex[:8]}"
    run_id = f"t2run-{uuid.uuid4().hex[:10]}"
    now = time.time()
    workers = [f"{run_id}-w{i}" for i in range(4)]
    jobs = {}
    db = PostgresDb(db_url=_psycopg_dsn(), db_schema=schema)
    for i, worker in enumerate(reversed(workers)):  # reverse enqueue order
        job_id = f"job-{uuid.uuid4().hex[:10]}"
        jobs[worker] = job_id
        db.enqueue_job(_make_job(
            job_id, run_id, f"t2-{run_id}-{i}", worker, "accept",
            created_at=now + i * 0.001, idempotency_key=f"{job_id}:key",
            deployment_id=worker,
        ))

    def claim_own(worker: str):
        local_db = PostgresDb(db_url=_psycopg_dsn(), db_schema=schema)
        ctx = _ClaimCtx()
        claimed, _ = _claim_own_job(
            local_db, worker, jobs[worker], ctx, what="accept"
        )
        return worker, claimed["id"], ctx.events

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(claim_own, workers))

    for worker, claimed_id, events in results:
        assert claimed_id == jobs[worker], (worker, claimed_id)
        foreign = [e for e in events if e["type"] == "queue_claim_foreign"]
        assert foreign == [], (worker, foreign)


@requires_agno
@requires_pg
def test_foreign_claim_is_recorded_not_accepted():
    """A NULL-deployment foreign job may be claimed under contention (no
    release API exists); the loop must record it transparently and only
    ever return OUR OWN job."""
    from agno.db.postgres import PostgresDb

    from atlas_eval.t1_worker import _claim_own_job

    schema = f"agno_eval_{uuid.uuid4().hex[:8]}"
    db = PostgresDb(db_url=_psycopg_dsn(), db_schema=schema)
    run_id = f"t2run-{uuid.uuid4().hex[:10]}"
    now = time.time()
    worker = f"{run_id}-w1"
    foreign_id = f"job-{uuid.uuid4().hex[:10]}"
    own_id = f"job-{uuid.uuid4().hex[:10]}"
    # Foreign job WITHOUT deployment stamp, clearly older (created_at is
    # stored at integer-epoch precision, so sub-second deltas are unsafe).
    db.enqueue_job(_make_job(
        foreign_id, f"{run_id}-foreign", "t2-x", "other-worker", "accept",
        created_at=now - 10, idempotency_key=f"{run_id}-foreign:accept",
        deployment_id=None,
    ))
    db.enqueue_job(_make_job(
        own_id, run_id, f"t2-{run_id}", worker, "accept",
        created_at=now, idempotency_key=f"{run_id}:accept",
        deployment_id=worker,
    ))
    ctx = _ClaimCtx()
    claimed, _ = _claim_own_job(
        db, worker, own_id, ctx, what="accept", timeout_s=10.0
    )
    assert claimed["id"] == own_id
    foreign_events = [e for e in ctx.events if e["type"] == "queue_claim_foreign"]
    assert len(foreign_events) == 1
    assert foreign_events[0]["job_id"] == foreign_id
    assert foreign_events[0]["foreign_run_id"] == f"{run_id}-foreign"


@requires_agno
@requires_pg
def test_claim_timeout_when_own_job_missing():
    from agno.db.postgres import PostgresDb

    from atlas_eval.t1_worker import _claim_own_job

    schema = f"agno_eval_{uuid.uuid4().hex[:8]}"
    db = PostgresDb(db_url=_psycopg_dsn(), db_schema=schema)
    ctx = _ClaimCtx()
    with pytest.raises(RuntimeError, match="did not return this run's accept job"):
        _claim_own_job(
            db, "t2run-x-w1", "missing-job-id", ctx,
            what="accept", timeout_s=0.6,
        )
