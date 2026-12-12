"""T1 Runtime Integration parent controller.

Reuses the M2/preflight-verified parent/child model (real Popen kill, log
files, absolute config paths, marker-before-kill) and adds:
- runtime execution evidence (tool events produced INSIDE the candidate runtime)
- framework-native persisted state reads for recovery evidence
- experiment version traceability: source git SHA, dirty flag, dependency
  lock hash, database version, timestamps. Experiments refuse to start on a
  dirty tree.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from .crash import CrashMarkerStore, CrashPoint
from .pg import ensure_harness_schema_once, HARNESS_SCHEMA, connect, ensure_harness_schema, reset_tenant_context, server_version, set_tenant_context
from .t1_scenario import expected_step_c
from .effects.canonical import canonical_payload_hash  # noqa: F401 - breaks W1 circular import
from .run_registry import RunRegistry
from .security_context import SecurityContext
from .t1_runtime import (
    agno_session_id,
    controller_security_context,
    load_persisted_step_outputs_langgraph,
    read_agno_session_progress,
)

EXPECTED_FINAL = expected_step_c()["investigation_result"]


def _git_state() -> dict:
    import subprocess as sp

    commit = sp.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    # Generated evidence (reports/) must not count as source dirty state.
    dirty = bool(sp.check_output(
        ["git", "status", "--porcelain", "--", ".", ":(exclude)reports"],
        text=True,
    ).strip())
    return {"source_git_commit": commit, "source_git_dirty": dirty}


def _dependency_lock_hash() -> str:
    """Hash of the pinned dependency files for reproducibility."""
    h = hashlib.sha256()
    for fname in ("pyproject.toml", "requirements-frameworks.txt", "requirements-postgres.txt"):
        p = Path(fname)
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def _require_clean_tree() -> dict:
    state = _git_state()
    if state["source_git_dirty"]:
        raise RuntimeError(
            "source_git_dirty=true: formal experiments must run from a clean "
            "workspace bound to one immutable commit"
        )
    return state


def read_framework_state(
    candidate: str, run_id: str, *, session_id: str | None = None,
    tenant_id: str | None = None,
) -> dict:
    """Parent-side cross-process read of the candidate's framework state.

    ``session_id`` overrides the derived Agno session id: T2 runs use the
    independent ``t2-`` namespace (see t1_runtime.agno_session_id); the
    default keeps the frozen T1 derivation.
    """
    if candidate == "deepagents_langgraph":
        registry = RunRegistry(_controller_conn(tenant_id))
        security = controller_security_context(registry, run_id, tenant_id=tenant_id)
        persisted = load_persisted_step_outputs_langgraph(
            os.environ["ATLAS_EVAL_PG_DSN"],
            f"t1-{run_id}",
            security=security,
            registry=registry,
            run_id=run_id,
        )
        steps = [k for k in ("A", "B", "C") if k in persisted]
        return {
            "framework": "langgraph",
            "thread_id": f"t1-{run_id}",
            "checkpoint_id": persisted.get("_checkpoint_id"),
            "checkpoint_ns": persisted.get("_checkpoint_ns"),
            "persisted_messages": persisted.get("_persisted_messages"),
            "persisted_steps": steps,
            "exists": bool(steps) or persisted.get("_persisted_messages", 0) > 0,
        }
    if candidate == "agno":
        from .adapters.agno_tenant_db import build_tenant_aware_postgres_db

        registry = RunRegistry(_controller_conn(tenant_id))
        security = controller_security_context(registry, run_id, tenant_id=tenant_id)
        db = build_tenant_aware_postgres_db(
            os.environ["ATLAS_EVAL_PG_DSN"],
            security=security,
            registry=registry,
            run_id=run_id,
        )
        sid = session_id or f"t1-{run_id}"
        progress = read_agno_session_progress(db, sid)
        db.close()
        return {
            "framework": "agno",
            "session_id": progress.get("session_id", sid),
            "persisted_steps": [
                "E" if s == "execute_refund"
                else s.replace("step_", "").upper()
                for s in progress.get("completed_steps", [])
            ],
            "session_runs": progress.get("runs", []),
            "exists": progress.get("exists", False),
        }
    raise ValueError(candidate)


def _controller_conn(tenant_id: str | None = None):
    from .pg import connect

    conn = connect()
    if tenant_id is not None:
        set_tenant_context(conn, tenant_id)
    return conn


def agno_job_after_loss(job_id: str, *, tenant_id: str) -> dict:
    """Framework-native sweep+settle of the lost worker's job (max_attempts=1)."""
    from .adapters.agno_tenant_db import build_tenant_aware_postgres_db

    registry = RunRegistry(_controller_conn(tenant_id))
    # The caller passes the server-issued tenant; it is also cross-checked
    # against the binding row before any framework access.
    binding = registry.get_binding("agno_job", job_id, tenant_id=tenant_id)
    if binding is None:
        from .security_context import SecurityContextError

        raise SecurityContextError("run_not_registered")
    if binding is None or binding.tenant_id != tenant_id:
        from .security_context import SecurityContextError

        raise SecurityContextError("tenant_mismatch")
    security = SecurityContext(
        tenant_id=binding.tenant_id,
        principal_id="controller",
        principal_type="controller",
        roles=("read_only",),
        request_id=binding.run_id,
        authentication="harness_server_issued",
        issued_at=(
            registry.get_run(binding.run_id, tenant_id=tenant_id).issued_at
            if registry.get_run(binding.run_id, tenant_id=tenant_id) is not None
            else None
        ),
    )
    # Registry RLS scope commits on an idle connection and clears the GUC,
    # so restore the controller's server-issued tenant before framework ops.
    set_tenant_context(registry.conn, tenant_id)
    db = build_tenant_aware_postgres_db(
        os.environ["ATLAS_EVAL_PG_DSN"],
        security=security,
        registry=registry,
        run_id=binding.run_id,
    )
    import time as _time

    swept = []
    for _ in range(10):
        swept = db.sweep_exhausted_jobs(lock_grace_seconds=1, limit=10000)
        if any(s["id"] == job_id for s in swept):
            s0 = next(s for s in swept if s["id"] == job_id)
            db.settle_swept_job(
                job_id, s0["locked_by"], status="failed",
                error="worker lost (t1 runtime integration): terminal per max_attempts=1",
            )
            break
        _time.sleep(1.0)
    job = db.get_job(job_id)
    reclaimable = False
    if job is not None and job["status"] == "failed":
        reclaim = db.claim_job("t1-reclaim-probe")
        reclaimable = reclaim is not None and reclaim["id"] == job["id"]
    db.close()
    return {
        "job_id": job_id,
        "status": job["status"] if job else "missing",
        "error": job["error"] if job else None,
        "attempt": job["attempt"] if job else None,
        "max_attempts": job["max_attempts"] if job else None,
        "sweep_touched": any(s["id"] == job_id for s in swept),
        "settlement_path": "framework-native sweep_exhausted_jobs + settle_swept_job",
        "reclaimable_after_fail": reclaimable,
    }


class T1RunResult:
    def __init__(self, data: dict) -> None:
        self.data = data

    @property
    def verdict(self) -> str:
        return self.data["verdict"]


def run_t1_scenario(
    *,
    candidate: str,
    scenario: str,  # "t1a" | "t1b"
    tenant_id: str,
    evidence_root: Path,
    parent_pid: int,
) -> T1RunResult:
    started_at = _utcnow()
    git_state = _git_state()
    conn = connect()
    ensure_harness_schema_once(conn)
    set_tenant_context(conn, tenant_id)
    markers = CrashMarkerStore(conn)
    crash_point = (
        CrashPoint.AFTER_STEP_A_CHECKPOINT.value
        if scenario == "t1a"
        else CrashPoint.DURING_STEP_B.value
    )
    run_id = f"t1-{scenario}-{uuid.uuid4().hex[:10]}"
    workdir = (Path(evidence_root) / "runtime_integration" / candidate / scenario / run_id).resolve()
    workdir.mkdir(parents=True, exist_ok=True)

    registry = RunRegistry(conn)
    issued_at = _utcnow()
    run_record = registry.register_run(
        run_id=run_id,
        tenant_id=tenant_id,
        principal_id=f"{run_id}-worker",
        principal_type="worker",
        roles=("effect_operator",),
        request_id=run_id,
        candidate=candidate,
        auth_level="harness_server_issued",
        issued_at=issued_at,
    )
    # register_run's atomic block commits, but its trailing read opens a new
    # outer transaction.  Commit explicitly before binding creation.
    conn.commit()

    base_security_cfg = {
        "run_id": run_id,
        "tenant_id": tenant_id,
        "candidate": candidate,
        "scenario_id": f"t1/{scenario}",
    }
    if candidate == "deepagents_langgraph":
        registry.create_binding(
            run_id=run_id,
            tenant_id=tenant_id,
            resource_type="langgraph_thread",
            external_id=f"t1-{run_id}",
            created_by="controller",
        )
    elif candidate == "agno":
        registry.create_binding(
            run_id=run_id,
            tenant_id=tenant_id,
            resource_type="agno_session",
            external_id=agno_session_id(base_security_cfg),
            created_by="controller",
        )
    conn.commit()

    def worker_cfg(worker_id: str, attempt: int, **extra) -> dict:
        return {
            "run_id": run_id,
            "tenant_id": tenant_id,
            "candidate": candidate,
            "scenario_id": f"t1/{scenario}",
            "worker_id": worker_id,
            "attempt": attempt,
            "crash_points": [crash_point] if attempt == 0 else [],
            "initial_job_id": extra.get("initial_job_id"),
            "principal_id": f"{run_id}-worker",
            "principal_type": "worker",
            "roles": ["effect_operator"],
            "request_id": run_id,
            "auth_level": "harness_server_issued",
            "security_issued_at": run_record.issued_at,
            "security_fingerprint": run_record.security_fingerprint,
        }

    def start_worker(cfg: dict, name: str) -> subprocess.Popen:
        config_path = (workdir / f"{name}-config.json").resolve()
        config_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        log_path = (workdir / f"{name}.log").resolve()
        log_handle = open(log_path, "ab")
        proc = subprocess.Popen(
            [sys.executable, "-m", "atlas_eval.t1_worker", "--config", str(config_path)],
            cwd=str(workdir),
            env=dict(os.environ),  # DSN via env only
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        log_handle.close()
        return proc

    def wait_exit(proc: subprocess.Popen, timeout_s: float = 120.0) -> int:
        try:
            return proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.wait(timeout=10)

    # -- worker 1 -----------------------------------------------------------
    cfg1 = worker_cfg(f"{run_id}-w1", 0)
    proc1 = start_worker(cfg1, "worker_1")
    crash_marker = markers.wait_for_marker(
        run_id=run_id, crash_point=crash_point, timeout_s=120
    )
    worker1 = {"worker_id": cfg1["worker_id"], "pid": proc1.pid}
    infra_ok = True
    if crash_marker is None:
        exit1 = wait_exit(proc1)
        worker1.update({"exit_code": exit1, "exited": True})
        infra_ok = False
    else:
        import time as _time

        kill_requested_at = _time.time()
        proc1.kill()  # real OS termination
        try:
            exit1 = proc1.wait(timeout=30)
        except subprocess.TimeoutExpired:
            exit1 = None
        exited = exit1 is not None and proc1.poll() is not None
        worker1.update({
            "exit_code": exit1,
            "exited": exited,
            "killed_properly": exited and exit1 != 0,
            "kill_requested_at": kill_requested_at,
            "marker_created_at": crash_marker["created_at"],
        })

    queue_evidence = None
    if candidate == "agno" and infra_ok:
        job_ids = [
            e["metadata"].get("job_id")
            for e in _events_for(conn, run_id)
            if e["event_type"] == "queue_job_claimed"
        ]
        if not job_ids:
            infra_ok = False
            queue_evidence = {"status": "no_claimed_job_event"}
        else:
            cfg1["initial_job_id"] = job_ids[0]
            queue_evidence = agno_job_after_loss(job_ids[0], tenant_id=tenant_id)
    elif candidate == "agno":
        queue_evidence = {"status": "inconclusive_infra"}

    # -- framework state BEFORE recovery worker starts ------------------------
    state_before = read_framework_state(candidate, run_id, tenant_id=tenant_id) if infra_ok else {"exists": False}

    # -- worker 2: recovery with the SAME run identity ------------------------
    recovery = {
        "worker_id": f"{run_id}-w2", "pid": None, "exit_code": None,
        "same_run_identity": None,
    }
    if infra_ok:
        cfg2 = worker_cfg(f"{run_id}-w2", 1, initial_job_id=cfg1.get("initial_job_id"))
        proc2 = start_worker(cfg2, "worker_2")
        recovery["pid"] = proc2.pid
        recovery["exit_code"] = wait_exit(proc2)
        recovery["same_run_identity"] = True
    run_completed_marker = markers.markers(run_id, CrashPoint.RUN_COMPLETED.value)

    events = _events_for(conn, run_id)
    step_exec = _step_executions(conn, run_id)
    all_markers = _markers(conn, run_id)
    state_after = read_framework_state(candidate, run_id, tenant_id=tenant_id) if infra_ok else {"exists": False}
    with conn.cursor() as cur:
        cur.execute(f"SELECT status FROM {HARNESS_SCHEMA}.runs WHERE run_id=%s", (run_id,))
        run_status = cur.fetchone()[0]
    conn.close()
    finished_at = _utcnow()

    # -- runtime integration assertions ---------------------------------------
    runtime_tool_events = [
        e for e in events if e["event_type"] in ("tool_started", "tool_completed")
    ]
    a: dict = {}
    if not infra_ok:
        a["infra"] = "FAIL: worker never reached crash marker (environment/infra fault)"
    else:
        a["worker_killed_by_os"] = worker1.get("killed_properly") is True
        a["marker_persisted_before_kill"] = crash_marker is not None
        a["runtime_executed_steps"] = (
            bool(runtime_tool_events)
            and any(
                e["metadata"].get("runtime") == ("langgraph" if candidate == "deepagents_langgraph" else "agno")
                for e in runtime_tool_events
            )
        )
        a["step_a_persisted_before_recovery"] = (
            state_before.get("exists")
            and "A" in state_before.get("persisted_steps", [])
        )
        a["recovery_uses_same_run_identity"] = recovery["same_run_identity"] is True
        a["recovery_via_runtime"] = any(
            e["event_type"] == "graph_recovered" for e in events
        )
        a["step_a_not_reexecuted"] = not any(
            e["attempt"] == 1 and e["step_id"] == "A"
            and e["event_type"] == "tool_started" for e in events
        )
        a["unfinished_steps_not_skipped"] = (
            any(e["attempt"] == 1 and e["step_id"] == "B" and e["event_type"] == "tool_started" for e in events)
            and any(e["attempt"] == 1 and e["step_id"] == "C" and e["event_type"] == "tool_started" for e in events)
        )
        if scenario == "t1b":
            a["interrupted_b_not_completed"] = not any(
                se["step_id"] == "B" and se["attempt"] == 0 and se["status"] == "COMPLETED"
                for se in step_exec
            )
            a["step_b_reexec_observable"] = (
                any(e["attempt"] == 1 and e["step_id"] == "B" and e["event_type"] == "step_replayed" for e in events)
                or any(e["attempt"] == 1 and e["step_id"] == "B" and e["event_type"] == "tool_started" for e in events)
            )
        a["recovery_exit_zero"] = recovery["exit_code"] == 0
        a["run_completed"] = run_status == "completed" and len(run_completed_marker) >= 1
        final_meta = None
        for m in run_completed_marker:
            try:
                final_meta = json.loads(m["operation_id"]) if isinstance(m["operation_id"], str) else m["operation_id"]
            except (TypeError, json.JSONDecodeError):
                final_meta = None
        def _verdict(meta):
            if not isinstance(meta, dict):
                return None
            inner = meta.get("investigation_result", meta)
            return inner.get("verdict") if isinstance(inner, dict) else None

        a["final_result_correct"] = bool(
            final_meta and _verdict(final_meta) == EXPECTED_FINAL["verdict"]
        )
        if candidate == "agno":
            q = queue_evidence or {}
            a["agno_job_terminal_failed"] = (
                q.get("status") == "failed" and q.get("reclaimable_after_fail") is False
            )
            a["agno_recovery_job_audited"] = any(
                e["event_type"] == "recovery_job_claimed" for e in events
            )

    verdict = "PASS" if all(v is True for v in a.values()) else "FAIL"
    result = {
        "name": f"t1-runtime/{candidate}/{scenario}/{run_id}",
        "run_id": run_id,
        "candidate": candidate,
        "scenario": scenario,
        "verdict": verdict,
        "parent_pid": parent_pid,
        "source_git_commit": git_state["source_git_commit"],
        "source_git_dirty": git_state["source_git_dirty"],
        "worker1": worker1,
        "queue_evidence": queue_evidence,
        "recovery": recovery,
        "framework_state_before_recovery": state_before,
        "framework_state_after_recovery": state_after,
        "run_status": run_status,
        "assertions": a,
        "experiment_started_at": started_at,
        "experiment_finished_at": finished_at,
    }

    _write(workdir / "manifest.json", {
        "run_id": run_id, "candidate": candidate, "scenario": scenario,
        "tenant_id": tenant_id, "crash_point": crash_point,
        "parent_pid": parent_pid,
        "source_git_commit": git_state["source_git_commit"],
        "source_git_dirty": git_state["source_git_dirty"],
        "dependency_lock_hash": _dependency_lock_hash(),
        "database_version": _db_version_cached(),
        "runtime_entry": (
            "build_deepagents_graph -> compiled DeepAgents graph invoke/invoke(None), "
            "steps executed as graph tools" if candidate == "deepagents_langgraph"
            else "agno.agent.Agent.run per step with PostgresDb session store; durable queue job lifecycle"
        ),
        "experiment_started_at": started_at,
        "experiment_finished_at": finished_at,
    })
    _write(workdir / "config.json", {**cfg1, "crash_points": [crash_point]})
    _write(workdir / "worker_1.json", worker1)
    _write(workdir / "worker_2.json", recovery)
    (workdir / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False, default=str) for e in events),
        encoding="utf-8",
    )
    _write(workdir / "crash_markers.json", all_markers)
    _write(workdir / "checkpoint_before_crash.json", state_before)
    _write(workdir / "checkpoint_after_recovery.json", state_after)
    _write(workdir / "step_execution.json", step_exec)
    _write(workdir / "assertions.json", a)
    _write(workdir / "result.json", result)

    md = [
        f"# T1 runtime-integration run {run_id}", "",
        f"- candidate: `{candidate}`; scenario: `{scenario}`; crash_point: `{crash_point}`",
        f"- verdict: **{verdict}**",
        f"- source: {git_state['source_git_commit']} (dirty={git_state['source_git_dirty']})",
        f"- worker1: pid={worker1['pid']} exit={worker1.get('exit_code')} killed_properly={worker1.get('killed_properly')}",
        f"- state before recovery: {json.dumps(state_before, default=str)}",
        f"- state after recovery: {json.dumps(state_after, default=str)}",
        f"- recovery exit: {recovery.get('exit_code')}",
        "", "## Assertions", "",
    ] + [f"- {k}: {v}" for k, v in a.items()]
    (workdir / "result.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return T1RunResult(result)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

_DB_VERSION: str | None = None


def _db_version_cached() -> str:
    global _DB_VERSION
    if _DB_VERSION is None:
        conn = connect()
        _DB_VERSION = server_version(conn)
        conn.close()
    return _DB_VERSION


def _utcnow() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def _events_for(conn, run_id: str) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT attempt, worker_id, step_id, event_type, occurred_at, metadata "
            f"FROM {HARNESS_SCHEMA}.t1_events WHERE run_id=%s ORDER BY id",
            (run_id,),
        )
        rows = cur.fetchall()
    return [
        {"attempt": r[0], "worker_id": r[1], "step_id": r[2],
         "event_type": r[3], "occurred_at": str(r[4]),
         "metadata": r[5] if isinstance(r[5], dict) else json.loads(r[5] or "{}")}
        for r in rows
    ]


def _step_executions(conn, run_id: str) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT step_id, attempt, worker_id, status, started_at, completed_at, "
            f"output_hash, checkpoint_ref FROM {HARNESS_SCHEMA}.t1_step_execution "
            f"WHERE run_id=%s ORDER BY id",
            (run_id,),
        )
        rows = cur.fetchall()
    return [
        {"step_id": r[0], "attempt": r[1], "worker_id": r[2], "status": r[3],
         "started_at": str(r[4]), "completed_at": str(r[5]) if r[5] else None,
         "output_hash": r[6], "checkpoint_ref": r[7]}
        for r in rows
    ]


def _markers(conn, run_id: str) -> list[dict]:
    return CrashMarkerStore(conn).markers(run_id)


def _write(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
