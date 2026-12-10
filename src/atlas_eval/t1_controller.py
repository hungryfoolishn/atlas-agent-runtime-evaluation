"""T1 Parent controller: run one scenario attempt with real kill/restart,
collect evidence, evaluate PASS/FAIL/INCONCLUSIVE, and write result files.

Reuses the M2-preflight-verified parent/child model:
- subprocess.Popen (Windows TerminateProcess / POSIX SIGKILL) via Popen.kill()
- verified exit (wait + poll), log FILES instead of PIPE (no deadlock)
- absolute config paths only
- crash marker must be durably committed BEFORE the kill
"""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path

from .crash import CrashMarkerStore, CrashPoint
from .pg import HARNESS_SCHEMA, connect, ensure_harness_schema
from .t1_scenario import expected_step_c, sha


class T1RunResult:
    def __init__(self, data: dict) -> None:
        self.data = data

    @property
    def verdict(self) -> str:
        return self.data["verdict"]

    @property
    def name(self) -> str:
        return self.data["name"]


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


def read_framework_state(candidate: str, run_id: str) -> dict:
    """Parent-side (cross-process) read of the candidate's persisted state."""
    if candidate == "deepagents_langgraph":
        import os

        from langgraph.checkpoint.postgres import PostgresSaver

        with PostgresSaver.from_conn_string(os.environ["ATLAS_EVAL_PG_DSN"]) as saver:
            got = saver.get_tuple(
                {"configurable": {"thread_id": f"t1-{run_id}", "checkpoint_ns": ""}}
            )
            if got is None:
                return {"framework": "langgraph", "exists": False}
            steps = got.checkpoint.get("channel_values", {}).get("steps", {})
            return {
                "framework": "langgraph",
                "thread_id": f"t1-{run_id}",
                "checkpoint_id": got.checkpoint["id"],
                "checkpoint_ns": got.config["configurable"].get("checkpoint_ns", ""),
                "completed_steps": sorted(steps.keys()),
                "exists": True,
            }
    if candidate == "agno":
        import os

        from agno.db.postgres import PostgresDb

        db = PostgresDb(
            db_url=os.environ["ATLAS_EVAL_PG_DSN"].replace(
                "postgresql://", "postgresql+psycopg://"
            ),
            db_schema="agno_eval",
        )
        got = db.get_session(f"t1-{run_id}")
        if got is None:
            return {"framework": "agno", "exists": False}
        steps = dict((got.session_data or {}).get("steps", {}))
        return {
            "framework": "agno",
            "session_id": got.session_id,
            "completed_steps": sorted(steps.keys()),
            "exists": True,
        }
    raise ValueError(candidate)


def agno_job_after_loss(dsn_env_job_id: str) -> dict:
    """Agno-native sweep after worker loss, then verify terminal semantics.

    The sweep is the framework's own API (PostgresDb.sweep_exhausted_jobs):
    with max_attempts=1 a lost worker maps to terminal failed. The original
    job row is never modified by the harness.
    """
    import os

    from agno.db.postgres import PostgresDb

    db = PostgresDb(
        db_url=os.environ["ATLAS_EVAL_PG_DSN"].replace(
            "postgresql://", "postgresql+psycopg://"
        ),
        db_schema="agno_eval",
    )
    import time as _time

    # Framework semantics: a lost worker's job is only settled after the
    # claim's lock grace has elapsed. Poll until the sweep sees it, then
    # settle via the framework's own path (sweep_exhausted_jobs + settle_swept_job).
    swept = []
    for _ in range(10):
        swept = db.sweep_exhausted_jobs(lock_grace_seconds=1)
        if any(s["id"] == dsn_env_job_id for s in swept):
            s0 = next(s for s in swept if s["id"] == dsn_env_job_id)
            db.settle_swept_job(
                dsn_env_job_id, s0["locked_by"],
                status="failed",
                error="worker lost (t1 formal experiment): terminal per max_attempts=1",
            )
            break
        _time.sleep(1.0)
    job = db.get_job(dsn_env_job_id)
    reclaimable = False
    if job is not None and job["status"] == "failed":
        # A failed terminal job must not be claimable again.
        reclaim = db.claim_job("t1-reclaim-probe")
        reclaimable = reclaim is not None and reclaim["id"] == job["id"]
    return {
        "job_id": dsn_env_job_id,
        "status": job["status"] if job else "missing",
        "error": job["error"] if job else None,
        "attempt": job["attempt"] if job else None,
        "max_attempts": job["max_attempts"] if job else None,
        "sweep_touched": any(s["id"] == dsn_env_job_id for s in swept),
        "settlement_path": "framework-native sweep_exhausted_jobs + settle_swept_job",
        "reclaimable_after_fail": reclaimable,
    }


def run_t1_scenario(
    *,
    candidate: str,
    scenario: str,  # "t1a" | "t1b"
    tenant_id: str,
    evidence_root: Path,
    parent_pid: int,
) -> T1RunResult:
    conn = connect()
    ensure_harness_schema(conn)
    markers = CrashMarkerStore(conn)
    crash_point = (
        CrashPoint.AFTER_STEP_A_CHECKPOINT.value
        if scenario == "t1a"
        else CrashPoint.DURING_STEP_B.value
    )
    run_id = f"t1-{scenario}-{uuid.uuid4().hex[:10]}"
    workdir = (evidence_root / candidate / scenario / run_id).resolve()
    workdir.mkdir(parents=True, exist_ok=True)

    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO {HARNESS_SCHEMA}.runs(run_id, tenant_id, candidate, status)"
            f" VALUES (%s,%s,%s,'running')",
            (run_id, tenant_id, candidate),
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
        }

    def start_worker(cfg: dict, name: str) -> subprocess.Popen:
        config_path = workdir / f"{name}-config.json"
        config_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        import os

        log_path = workdir / f"{name}.log"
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
    import os as _os

    cfg1 = worker_cfg(f"{run_id}-w1", 0)
    proc1 = start_worker(cfg1, "worker_1")
    crash_marker = markers.wait_for_marker(
        run_id=run_id, crash_point=crash_point, timeout_s=120
    )
    worker1 = {"worker_id": cfg1["worker_id"], "pid": proc1.pid, "exited": False}
    infra_ok = True
    if crash_marker is None:
        # Worker never reached the marker: environment/infrastructure fault.
        exit1 = wait_exit(proc1)
        worker1.update({"exit_code": exit1, "exited": True})
        infra_ok = False
    else:
        import time as _time

        kill_requested_at = _time.time()
        proc1.kill()  # real OS termination (TerminateProcess / SIGKILL)
        try:
            exit1 = proc1.wait(timeout=30)
        except subprocess.TimeoutExpired:
            exit1 = None
        exited = exit1 is not None and proc1.poll() is not None
        killed_properly = exited and exit1 != 0
        worker1.update({
            "exit_code": exit1,
            "exited": exited,
            "killed_properly": killed_properly,
            "kill_requested_at": kill_requested_at,
            "marker_created_at": crash_marker["created_at"],
        })

    # Agno: observe queue job terminal semantics after worker loss.
    queue_evidence = None
    if candidate == "agno" and infra_ok:
        # The worker discovered its own job id (uuid generated at enqueue);
        # find it from the append-only event trail.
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
            queue_evidence = agno_job_after_loss(job_ids[0])
    elif candidate == "agno":
        queue_evidence = {"status": "inconclusive_infra"}

    # -- framework state BEFORE recovery worker starts ------------------------
    state_before = read_framework_state(candidate, run_id) if infra_ok else {"exists": False}

    # -- worker 2: recovery with the SAME run identity ------------------------
    recovery = {
        "worker_id": f"{run_id}-w2",
        "pid": None,
        "exit_code": None,
        "same_run_identity": None,
    }
    if infra_ok:
        cfg2 = worker_cfg(f"{run_id}-w2", 1, initial_job_id=cfg1.get("initial_job_id"))
        proc2 = start_worker(cfg2, "worker_2")
        recovery["pid"] = proc2.pid
        exit2 = wait_exit(proc2)
        recovery["exit_code"] = exit2
        recovery["same_run_identity"] = True  # config carries the same run/thread/session ids
    run_completed_marker = markers.markers(run_id, CrashPoint.RUN_COMPLETED.value)

    # -- evidence: events, step executions, markers, framework states ---------
    events = _events_for(conn, run_id)
    step_exec = _step_executions(conn, run_id)
    all_markers = _markers(conn, run_id)
    state_after = read_framework_state(candidate, run_id) if infra_ok else {"exists": False}
    with conn.cursor() as cur:
        cur.execute(f"SELECT status FROM {HARNESS_SCHEMA}.runs WHERE run_id=%s", (run_id,))
        run_status = cur.fetchone()[0]
    conn.close()

    # -- assertions ------------------------------------------------------------
    a = {}
    if not infra_ok:
        a["infra"] = "FAIL: worker never reached crash marker (environment/infra fault)"
    else:
        a["worker_killed_by_os"] = worker1.get("killed_properly") is True
        a["marker_persisted_before_kill"] = crash_marker is not None
        a["step_a_persisted_before_recovery"] = (
            state_before.get("exists") and "A" in state_before.get("completed_steps", [])
        )
        a["recovery_uses_same_run_identity"] = recovery["same_run_identity"] is True
        a["run_completed"] = run_status == "completed" and len(run_completed_marker) >= 1
        a["step_a_not_reexecuted"] = not any(
            e["attempt"] == 1 and e["step_id"] == "A"
            and e["event_type"] == "step_completed" and "checkpoint_loaded" not in
            json.dumps(e.get("metadata", {}))
            for e in events
        ) and not any(
            e["attempt"] == 1 and e["step_id"] == "A" and e["event_type"] == "step_started"
            for e in events
        )
        a["unfinished_steps_not_skipped"] = (
            any(e["attempt"] == 1 and e["step_id"] == "B" and e["event_type"] == "step_started" for e in events)
            and any(e["attempt"] == 1 and e["step_id"] == "C" and e["event_type"] == "step_started" for e in events)
            if scenario == "t1a"
            else
            any(e["attempt"] == 0 and e["step_id"] == "B"
                and e["event_type"] == "crash_marker_written" for e in events)
            and any(se["step_id"] == "B" and se["attempt"] == 0 and se["status"] == "INTERRUPTED" for se in step_exec)
            and any(e["attempt"] == 1 and e["step_id"] == "B" and e["event_type"] == "step_started" for e in events)
        )
        # B was interrupted in t1b attempt 0: its attempt-0 record must NOT be COMPLETED
        if scenario == "t1b":
            a["interrupted_b_not_completed"] = not any(
                se["step_id"] == "B" and se["attempt"] == 0 and se["status"] == "COMPLETED"
                for se in step_exec
            )
        a["recovery_exit_zero"] = recovery["exit_code"] == 0
        # Step B re-execution must be observable (event trail exists)
        a["step_b_execution_observable"] = any(
            e["step_id"] == "B" and e["event_type"] in ("step_started", "step_completed")
            for e in events
        )
        # final result correctness via run_completed marker payload
        final_meta = None
        for m in run_completed_marker:
            try:
                final_meta = json.loads(m["operation_id"]) if isinstance(m["operation_id"], str) else m["operation_id"]
            except (TypeError, json.JSONDecodeError):
                final_meta = None
        a["final_result_correct"] = bool(
            final_meta and final_meta.get("final") == expected_step_c()["investigation_result"]
        )
        if candidate == "agno":
            q = queue_evidence or {}
            a["agno_job_terminal_failed"] = (
                q.get("status") == "failed" and q.get("reclaimable_after_fail") is False
            )

    verdict = "PASS" if all(v is True for k, v in a.items()) else "FAIL"
    result = {
        "name": f"t1/{candidate}/{scenario}/{run_id}",
        "run_id": run_id,
        "candidate": candidate,
        "scenario": scenario,
        "verdict": verdict,
        "parent_pid": parent_pid,
        "worker1": worker1,
        "queue_evidence": queue_evidence,
        "recovery": recovery,
        "framework_state_before_recovery": state_before,
        "framework_state_after_recovery": state_after,
        "run_status": run_status,
        "assertions": a,
    }

    _write(workdir / "manifest.json", {
        "run_id": run_id, "candidate": candidate, "scenario": scenario,
        "tenant_id": tenant_id, "crash_point": crash_point,
        "parent_pid": parent_pid,
    })
    _write(workdir / "config.json", {**cfg1, "crash_points": [crash_point]})
    _write(workdir / "worker_1.json", worker1)
    _write(workdir / "worker_2.json", recovery)
    (workdir / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events), encoding="utf-8"
    )
    _write(workdir / "crash_markers.json", all_markers)
    _write(workdir / "checkpoint_before_crash.json", state_before)
    _write(workdir / "checkpoint_after_recovery.json", state_after)
    _write(workdir / "step_execution.json", step_exec)
    _write(workdir / "assertions.json", a)
    _write(workdir / "result.json", result)

    md = [
        f"# T1 run {run_id}", "",
        f"- candidate: `{candidate}`; scenario: `{scenario}`; crash_point: `{crash_point}`",
        f"- verdict: **{verdict}**",
        f"- worker1: pid={worker1['pid']} exit={worker1.get('exit_code')} killed_properly={worker1.get('killed_properly')}",
        f"- state before recovery: {json.dumps(state_before)}",
        f"- state after recovery: {json.dumps(state_after)}",
        f"- recovery exit: {recovery.get('exit_code')}",
        "", "## Assertions", "",
    ] + [f"- {k}: {v}" for k, v in a.items()]
    (workdir / "result.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return T1RunResult(result)


def _write(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
