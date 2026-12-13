"""T1 worker subprocess entry point (Runtime Integration version).

Launched as: python -m atlas_eval.t1_worker --config <abs path>

The worker runs the candidate's REAL runtime:
- deepagents_langgraph: a compiled DeepAgents graph (build_deepagents_graph)
  with a PostgresSaver checkpointer on a fixed thread_id; business steps are
  real graph tools; execution happens through graph.invoke()/graph.invoke(None).
- agno: a real agno.agent.Agent with a fixed session_id and PostgresDb
  session store; each business step is executed via a real Agent.run() and
  recorded natively in the session runs; the durable queue job lifecycle is
  kept for acceptance/claim/terminal-failure evidence.

The worker never calls the business step functions outside the runtime.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from .crash import CrashMarkerStore, CrashPoint
from .pg import HARNESS_SCHEMA, connect, set_tenant_context
from .adapters.deepagents_langgraph import build_deepagents_graph
from .adapters.langgraph_tenant_checkpointer import open_tenant_scoped_saver
from .adapters.agno_tenant_db import build_tenant_aware_postgres_db
from .effects.canonical import canonical_payload_hash  # noqa: F401 - breaks W1 circular import
from .run_registry import RunRegistry
from .t1_runtime import (
    T2_APPROVAL_TOKEN_ENV,
    build_security_context_from_cfg,
    T1RuntimeContext,
    agno_session_id,
    build_agno_scripted_model,
    build_agno_tools,
    build_langgraph_tools,
    build_scripted_tool_call_model,
    load_persisted_step_outputs_langgraph,
    read_agno_session_progress,
)

EXPECTED_STEP_OUTPUT_KEYS = ("order_snapshot", "payment_snapshot", "investigation_result")

# Agno durable-queue claim polling (window 3 concurrency fix). Agno's
# claim_job(worker_id) is a GLOBAL claim of the next eligible job, so
# concurrent runs would otherwise steal each other's just-enqueued jobs
# (claiming a foreign max_attempts=1 job bricks it for its owner: the
# claim increments the attempt past the budget). The framework-native
# fix is deployment affinity: jobs are stamped with our worker_id and
# claimed with the same deployment_id, making the claim deterministic.
# The poll loop only guards claim visibility timing and records any
# foreign claim (NULL-deployment job) transparently as queue evidence.
CLAIM_POLL_INTERVAL_S = 0.25
CLAIM_POLL_TIMEOUT_S = 10.0


def _final_result_check(final_state_or_output) -> str | None:
    """Extract the final investigation result produced by the runtime."""
    if isinstance(final_state_or_output, dict):
        messages = final_state_or_output.get("messages")
        if messages:
            last = messages[-1]
            content = getattr(last, "content", None)
            if isinstance(content, str) and content:
                return content
        content = final_state_or_output.get("content")
        if isinstance(content, str):
            return content
    return None


def _claim_own_job(db, worker_id: str, job_id: str, ctx: T1RuntimeContext,
                   *, what: str, timeout_s: float = CLAIM_POLL_TIMEOUT_S):
    """Claim THIS run's own durable-queue job deterministically.

    Uses Agno's deployment affinity (claim_job(..., deployment_id=...) with
    the job stamped "deployment_id": worker_id), so concurrent agno runs
    can never steal each other's jobs. A bounded poll loop guards claim
    visibility timing; claiming a foreign NULL-deployment job is recorded
    transparently (no release API exists) and never accepted as ours.
    Returns (claimed_row, poll_attempts).
    """
    deadline = time.monotonic() + timeout_s
    attempts = 0
    while True:
        attempts += 1
        claimed = db.claim_job(worker_id, deployment_id=worker_id)
        if claimed is not None and claimed["id"] == job_id:
            return claimed, attempts
        if claimed is not None:
            foreign_payload = claimed.get("payload") or {}
            ctx.event("queue_claim_foreign",
                      job_id=claimed["id"],
                      foreign_run_id=foreign_payload.get("run_id"),
                      claimed_by=worker_id, poll_attempt=attempts)
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"claim_job did not return this run's {what} job within "
                f"{timeout_s:.1f}s (polls={attempts})"
            )
        time.sleep(CLAIM_POLL_INTERVAL_S)


def run_langgraph_worker(cfg: dict, ctx: T1RuntimeContext) -> None:

    dsn = os.environ["ATLAS_EVAL_PG_DSN"]
    cm = open_tenant_scoped_saver(
        dsn,
        security=ctx.security_context,
        registry=ctx.run_registry,
        run_id=cfg["run_id"],
        setup=True,
    )
    saver = cm.__enter__()
    thread_id = f"t1-{cfg['run_id']}"
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}

    attempt = ctx.attempt
    if attempt == 0:
        ctx.event("graph_started", thread_id=thread_id,
                  runtime_entry="build_deepagents_graph->graph.invoke")
        graph = build_deepagents_graph(
            model=build_scripted_tool_call_model(ctx),
            tools=build_langgraph_tools(ctx),
            checkpointer=saver,
        )
        graph.invoke(
            {"messages": [("user", "Investigate the simulated order exception.")]},
            config,
        )
        ctx.event("graph_finished")
    else:
        # Recovery: verify persisted state CROSS-PROCESS before resuming.
        persisted = load_persisted_step_outputs_langgraph(
            os.environ["ATLAS_EVAL_PG_DSN"],
            thread_id,
            security=ctx.security_context,
            registry=ctx.run_registry,
            run_id=cfg["run_id"],
        )
        persisted_steps = [k for k in ("A", "B", "C") if k in persisted]
        if "A" not in persisted:
            raise RuntimeError(
                f"recovery: step A not persisted in checkpoint (have {persisted_steps})"
            )
        ctx.store.update({k: v for k, v in persisted.items() if k in ("A", "B", "C")})
        # If the previous attempt left step B INTERRUPTED, this recovery run
        # re-executes it: mark it as an observable runtime replay.
        with ctx.conn.cursor() as cur:
            cur.execute(
                f"SELECT status FROM {HARNESS_SCHEMA}.t1_step_execution "
                f"WHERE run_id=%s AND step_id='B' AND attempt=0",
                (cfg["run_id"],),
            )
            row = cur.fetchone()
        if row and row[0] == "INTERRUPTED":
            ctx.event("step_replayed", step_id="B",
                      note="interrupted step B re-executed by the runtime (attempt-level)")
        ctx.event("graph_recovered", thread_id=thread_id,
                  runtime_entry="build_deepagents_graph->graph.invoke(None)",
                  checkpoint_id=persisted.get("_checkpoint_id"),
                  checkpoint_ns=persisted.get("_checkpoint_ns"),
                  persisted_steps=persisted_steps)
        # Step A was already persisted: record it as recovered, not re-executed.
        ctx.step_execution("A", "RECOVERED_NO_REEXEC")
        graph = build_deepagents_graph(
            model=build_scripted_tool_call_model(ctx),
            tools=build_langgraph_tools(ctx),
            checkpointer=saver,
        )
        # Framework's own resume path: None input continues from the checkpoint.
        graph.invoke(None, config)
        ctx.event("graph_finished")
    cm.__exit__(None, None, None)


def run_agno_worker(cfg: dict, ctx: T1RuntimeContext) -> None:
    from uuid import uuid4

    from agno.agent import Agent

    from .effects import EffectService

    db = build_tenant_aware_postgres_db(
        os.environ["ATLAS_EVAL_PG_DSN"],
        security=ctx.security_context,
        registry=ctx.run_registry,
        run_id=cfg["run_id"],
    )
    # T2 runs use the independent t2- session namespace; T1 keeps its
    # frozen t1- namespace (see t1_runtime.agno_session_id).
    session_id = agno_session_id(cfg)
    tools = build_agno_tools(ctx)
    attempt = ctx.attempt
    # Preserve the controller-bound process-local approval token for Agno.
    effect_cfg = dict(ctx.effect_config or cfg.get("effect") or {})
    if effect_cfg:
        # Unified effect config (contract V1 section 2): the controller
        # supplies booking_id/refund_amount/currency/reason/idempotency_key.
        # The tenant principal is derived by ctx.effective_principal from
        # this server-issued run config; tools never receive tenant ids.
        ctx.effect_config = effect_cfg
        # Frozen contract: EffectService owns an EXCLUSIVE connection; the
        # harness event connection (ctx.conn) never carries service work.
        svc_conn = connect()
        set_tenant_context(svc_conn, ctx.security_context.tenant_id)
        ctx.effect_service = EffectService(svc_conn)

    def run_step(step_id: str) -> None:
        """REAL Agno runtime execution: Agent.run() executes the step tool."""
        if step_id == "E":
            model = build_agno_scripted_model("effect", {
                "booking_id": effect_cfg["booking_id"],
                "refund_amount": effect_cfg["refund_amount"],
                "currency": effect_cfg["currency"],
                "reason": effect_cfg["reason"],
                "idempotency_key": effect_cfg["idempotency_key"],
            })
        else:
            model = build_agno_scripted_model(step_id)
        agent = Agent(
            name="atlas-t1-order-exception",
            session_id=session_id,
            model=model,
            tools=tools,
            db=db,
            markdown=False,
            telemetry=False,
        )
        out = agent.run(f"Execute step {step_id} of the order-exception investigation.")
        status = str(getattr(out, "status", ""))
        if "completed" not in status.lower():
            raise RuntimeError(f"agno run for step {step_id} ended with {status}")
        ctx.event("agent_run_completed", step_id=step_id,
                  runtime_entry="agno.agent.Agent.run",
                  session_id=session_id, run_status=status,
                  output_hash=json.dumps(ctx.store.get(step_id), sort_keys=True, default=str))

    if attempt == 0:
        # Agno-native durable queue acceptance/claim (max_attempts=1).
        ctx.event("graph_started", session_id=session_id,
                  runtime_entry="agno.agent.Agent.run")
        job = {
            "id": str(uuid4()),
            "component_type": "agent",
            "job_type": "agent_run",
            "component_id": "atlas-t1-order-exception",
            "session_id": session_id,
            "user_id": None,
            # Deployment affinity: only a worker claiming with THIS
            # deployment stamp can take this job (concurrency fix).
            "deployment_id": cfg["worker_id"],
            "payload": {"kind": "accept", "run_id": cfg["run_id"],
                        "session_id": session_id},
            "status": "queued",
            "attempt": 0,
            "max_attempts": 1,
            "idempotency_key": f"{cfg['run_id']}:accept",
            "available_at": time.time() - 5.0,
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        res = db.enqueue_job(job)
        if not res["accepted"]:
            raise RuntimeError(f"queue rejected job: {res['reason']}")
        claimed, poll_attempts = _claim_own_job(
            db, cfg["worker_id"], job["id"], ctx, what="accept"
        )
        ctx.event("queue_job_claimed", attribution="agno-native",
                  job_id=job["id"], job_attempt=claimed["attempt"],
                  job_max_attempts=claimed["max_attempts"],
                  claim_poll_attempts=poll_attempts)
        cfg["initial_job_id"] = job["id"]

        run_step("A")
        # Agno has persisted the session natively by now (run completed).
        ctx.step_execution("A", "COMPLETED",
                           checkpoint_ref={"framework": "agno",
                                           "session_id": session_id})
        if ctx.crash_point == "after_step_a_checkpoint":
            ctx.event("crash_point_reached", step_id="A",
                      crash_point="after_step_a_checkpoint",
                      session_persisted=True)
            ctx.write_crash_marker("after_step_a_checkpoint", operation_id="step-a")
            ctx.wait_for_kill()
        # during_step_b: the step_b tool itself reaches the crash point
        # mid-execution and blocks for the kill, so run_step("B") never
        # returns on a configured T1b attempt 0.
        run_step("B")
        if "B" not in ctx.store:
            return  # tool never returned: worker was killed mid-run
        ctx.step_execution("B", "COMPLETED",
                           checkpoint_ref={"framework": "agno",
                                           "session_id": session_id})
        if effect_cfg:
            run_step("E")
            if "E" not in ctx.store:
                return  # killed inside the effect tool (after_effect_commit):
                # step_execution(E, attempt 0) stays RUNNING (contract 4)
        run_step("C")
        ctx.step_execution("C", "COMPLETED",
                           checkpoint_ref={"framework": "agno",
                                           "session_id": session_id})
    else:
        # Verify the ORIGINAL job is terminally failed (framework semantics).
        original = db.get_job(cfg["initial_job_id"])
        ctx.event("queue_job_failed_terminal", attribution="agno-native",
                  job_id=cfg["initial_job_id"],
                  original_status=original["status"] if original else "missing",
                  original_error=original["error"] if original else None)
        if not original or original["status"] != "failed":
            raise RuntimeError(
                f"original queue job not terminal-failed: "
                f"{original['status'] if original else 'missing'}"
            )
        # Framework-native persisted progress decides what to re-execute.
        progress = read_agno_session_progress(db, session_id)
        if "step_a" not in progress["completed_steps"]:
            raise RuntimeError(
                f"recovery: step A not persisted in Agno session "
                f"(completed={progress['completed_steps']})"
            )
        ctx.event("graph_recovered", session_id=session_id,
                  runtime_entry="agno.agent.Agent.run (per remaining step)",
                  persisted_steps=progress["completed_steps"],
                  session_runs=progress["runs"])
        # The REAL step A output lives in the session's persisted tool result;
        # use it so step C can compute the conclusion from framework state.
        results = progress.get("step_results", {})
        a_result = results.get("step_a", {})
        if "order_snapshot" not in a_result:
            raise RuntimeError(
                "recovery: persisted step A tool result lacks order_snapshot"
            )
        ctx.store["A"] = a_result
        if "payment_snapshot" in results.get("step_b", {}):
            ctx.store["B"] = results["step_b"]
        # Persisted effect tool record: unwrap the inner business result so
        # step C sees the same shape the tool put in store on a live run.
        eff_record = results.get("execute_refund")
        if isinstance(eff_record, dict) and "result" in eff_record:
            ctx.store["E"] = eff_record["result"]
        ctx.step_execution("A", "RECOVERED_NO_REEXEC",
                           checkpoint_ref={"framework": "agno",
                                           "session_id": session_id})
        # Harness-provided recovery job referencing the original run/session.
        recovery_job = {
            "id": str(uuid4()),
            "component_type": "agent",
            "job_type": "agent_run",
            "component_id": "atlas-t1-order-exception",
            "session_id": session_id,
            "user_id": None,
            # Deployment affinity as in the accept job (concurrency fix).
            "deployment_id": cfg["worker_id"],
            "payload": {"kind": "recovery", "run_id": cfg["run_id"],
                        "session_id": session_id,
                        "references": {"original_job_id": cfg["initial_job_id"],
                                       "recovered_from_attempt": attempt - 1}},
            "status": "queued",
            "attempt": 0,
            "max_attempts": 1,
            "idempotency_key": f"{cfg['run_id']}:recovery:{attempt}",
            "available_at": time.time() - 5.0,
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        res = db.enqueue_job(recovery_job)
        if not res["accepted"]:
            raise RuntimeError(f"queue rejected recovery job: {res['reason']}")
        claimed, poll_attempts = _claim_own_job(
            db, cfg["worker_id"], recovery_job["id"], ctx, what="recovery"
        )
        ctx.event("recovery_job_claimed", attribution="harness-provided",
                  job_id=recovery_job["id"],
                  references=recovery_job["payload"]["references"],
                  claim_poll_attempts=poll_attempts)

        # completed_steps holds TOOL names; map steps to their tools so a
        # persisted step is genuinely skipped (progress-based, not positional).
        tool_for_step = {
            "B": "step_b", "E": "execute_refund", "C": "step_c",
        }
        candidate_steps = ("B", "E", "C") if effect_cfg else ("B", "C")
        remaining = [s for s in candidate_steps
                     if tool_for_step[s] not in progress["completed_steps"]]
        for step_id in remaining:
            if step_id == "B":
                ctx.event("step_replayed", step_id="B",
                          note="interrupted step B re-executed by the runtime (attempt-level)")
            run_step(step_id)
            ctx.step_execution(step_id, "COMPLETED",
                               checkpoint_ref={"framework": "agno",
                                               "session_id": session_id})
        db.complete_job(recovery_job["id"], cfg["worker_id"], attempt=1, status="completed")
        ctx.event("recovery_job_completed", job_id=recovery_job["id"],
                  attribution="harness-provided")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))

    conn = connect()
    markers = CrashMarkerStore(conn)
    crash_point = (cfg.get("crash_points") or [""])[0]
    ctx = T1RuntimeContext(
        conn=conn, cfg=cfg, markers=markers,
        crash_point=crash_point, attempt=int(cfg["attempt"]),
    )
    if cfg.get("effect"):
        # The controller passes the one-time bearer token through the child
        # process environment. Bind it to this process-local effect config
        # only; it is never written to config or evidence artifacts.
        effect_cfg = dict(cfg["effect"])
        approval_token = os.environ.pop(T2_APPROVAL_TOKEN_ENV, None)
        if approval_token:
            effect_cfg["approval_token"] = approval_token
        ctx.effect_config = effect_cfg

    try:
        security = build_security_context_from_cfg(cfg)
        set_tenant_context(conn, security.tenant_id)
        registry = RunRegistry(conn)
        registry.validate_recovery(security)
        ctx.security_context = security
        ctx.run_registry = registry
        if cfg["candidate"] == "deepagents_langgraph":
            registry.create_binding(
                run_id=cfg["run_id"],
                tenant_id=security.tenant_id,
                resource_type="langgraph_thread",
                external_id=f"t1-{cfg['run_id']}",
                created_by="worker",
            )
        elif cfg["candidate"] == "agno":
            registry.create_binding(
                run_id=cfg["run_id"],
                tenant_id=security.tenant_id,
                resource_type="agno_session",
                external_id=agno_session_id(cfg),
                created_by="worker",
            )
        # Binding creation may ride the recovery-read outer transaction; commit
        # BEFORE any framework access or queue work.
        conn.commit()
        ctx.event("worker_started")
        if cfg["candidate"] == "deepagents_langgraph":
            run_langgraph_worker(cfg, ctx)
        elif cfg["candidate"] == "agno":
            run_agno_worker(cfg, ctx)
        else:
            raise ValueError(f"unknown candidate {cfg['candidate']}")

        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {HARNESS_SCHEMA}.runs SET status='completed', "
                f"updated_at=now() WHERE run_id=%s",
                (cfg["run_id"],),
            )
        conn.commit()
        markers.write_marker(
            run_id=cfg["run_id"], worker_id=cfg["worker_id"],
            attempt=ctx.attempt, crash_point=CrashPoint.RUN_COMPLETED.value,
            operation_id=json.dumps(ctx.store.get("C"), sort_keys=True, default=str),
        )
        ctx.event("run_completed", final_result=ctx.store.get("C"))
        return 0
    except Exception as exc:  # noqa: BLE001 - child boundary
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {HARNESS_SCHEMA}.runs SET status='failed', "
                    f"updated_at=now() WHERE run_id=%s",
                    (cfg["run_id"],),
                )
            conn.commit()
            markers.write_marker(
                run_id=cfg["run_id"], worker_id=cfg["worker_id"],
                attempt=ctx.attempt, crash_point="worker_error",
                operation_id=f"{type(exc).__name__}: {exc}",
            )
            ctx.event("run_failed", error=f"{type(exc).__name__}: {exc}")
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
