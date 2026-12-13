"""TEST-ONLY T2 worker-contract stub (Window 4).

NOT for formal experiments. This module lets the Window-4 controller be
verified end-to-end against ``T2_RUNTIME_CONTRACT_V1`` (§2-§4) while the
runtime-tool wiring (Windows 2/3) is in flight:

- attempt 0: a REAL compiled DeepAgents graph (build_deepagents_graph) with a
  scripted model drives step_a/step_b through the real ToolNode with
  PostgresSaver persistence (thread_id ``t1-{run_id}``); the scripted model
  then emits the ``execute_refund`` tool call and the REAL graph tool:
    * emits contract §3 ``tool_started`` (step_id E, tool_name
      execute_refund, args, args_digest) and marks step E RUNNING;
    * builds the contract §2 payload (tenant from the principal, canonical
      hash) and delegates to the REAL ``EffectService`` on an EXCLUSIVE
      connection (contract §5) with ``make_simulated_executor``;
    * the after_effect_commit injection runs through the service's
      env-gated ``crash_hook`` at ``after_terminal_commit``: durable marker,
      step E INTERRUPTED, then block for the OS kill. The tool result is
      never returned, step E never COMPLETED, the interrupted super-step is
      never checkpointed.
- attempt 1: ``graph.invoke(None)`` re-issues the pending tool call; the same
  graph tool takes the service replay path, emits ``effect_ledger_committed``
  (outcome replayed), marks E COMPLETED only after the original persisted
  result is obtained, and the graph completes.

Formal T2 experiments MUST use ``atlas_eval.t1_worker`` (real runtime); this
stub is referenced only by controller verification runs.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .crash import CrashMarkerStore, CrashPoint
from .t2_controller import T2_APPROVAL_TOKEN_ENV
from .effects import EffectService, canonical_payload_hash, make_simulated_executor
from .pg import HARNESS_SCHEMA, connect, set_tenant_context
from .t1_runtime import (
    T1RuntimeContext,
    _approval_grant_for_effect,
    _authorize_refund_effect_core,
    build_security_context_from_cfg,
)

SCRIPT_TOOL_NAMES = ("step_a_tool", "step_b_tool", "execute_refund")
CALL_IDS = {
    "step_a_tool": "call-step-a",
    "step_b_tool": "call-step-b",
    "execute_refund": "call-execute-refund",
}


def _scripted_model():
    """LangChain chat model: issue each scripted tool call in order, then a
    final content message. Deterministic across processes."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    class _Scripted(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "t2-stub-scripted"

        def bind_tools(self, tools, **kwargs):
            return self.bind(tools=tools, **kwargs)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
            n_tool = sum(1 for m in messages if getattr(m, "type", "") == "tool")
            if n_tool < len(SCRIPT_TOOL_NAMES):
                name = SCRIPT_TOOL_NAMES[n_tool]
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content="",
                    tool_calls=[{
                        "name": name, "args": {},
                        "id": CALL_IDS.get(name, f"call-{name}"),
                    }],
                ))])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="t2 stub scenario done"))])

    return _Scripted()


def _build_tools(ctx: T1RuntimeContext, eff: dict, svc_conn, service: EffectService):
    from langchain_core.tools import tool

    @tool
    def step_a_tool() -> str:
        """Read simulated orders (stub read step)."""
        ctx.event("tool_started", step_id="A", runtime="langgraph",
                  tool_name="step_a_tool", tool_call_id=CALL_IDS["step_a_tool"],
                  args={}, args_digest=canonical_payload_hash({}))
        ctx.step_execution("A", "COMPLETED")
        ctx.event("tool_completed", step_id="A", tool_name="step_a_tool")
        return json.dumps({"order_snapshot": {"orders": []}})

    @tool
    def step_b_tool() -> str:
        """Read payment + supplier status (stub read step)."""
        ctx.event("tool_started", step_id="B", runtime="langgraph",
                  tool_name="step_b_tool", tool_call_id=CALL_IDS["step_b_tool"],
                  args={}, args_digest=canonical_payload_hash({}))
        ctx.step_execution("B", "COMPLETED")
        ctx.event("tool_completed", step_id="B", tool_name="step_b_tool")
        return json.dumps({
            "payment_snapshot": {"payment": {}},
            "supplier_snapshot": {"supplier": {}},
        })

    @tool
    def execute_refund() -> str:
        """Simulated refund through the Effect Service (contract §2/§3/§5)."""
        # Contract §2: the tool-call args are the frozen business keys; the
        # stub computes the args_digest itself (§2.4 -- no controller
        # delegation for hashing).
        tool_call_args = {
            "booking_id": eff["booking_id"],
            "refund_amount": eff["refund_amount"],
            "currency": eff["currency"],
            "reason": eff["reason"],
            "idempotency_key": eff["idempotency_key"],
        }
        # T4 unified execution boundary: the stub goes through the SAME core
        # flow as the real runtime tools (L0/L4/L1-L6 + argument binding);
        # it never calls the EffectService without authorization. Credentials
        # are extracted from the server-issued effect config, not included in
        # the strict T4 business schema.
        normalized, args_digest = _authorize_refund_effect_core(ctx, tool_call_args)
        ctx.event(
            "tool_started", step_id="E", runtime="langgraph",
            tool_name="execute_refund", tool_call_id=CALL_IDS["execute_refund"],
            args=dict(normalized),
            args_digest=args_digest,
        )
        ctx.step_execution("E", "RUNNING")

        # Contract §2.3: payload includes tenant_id from the PRINCIPAL,
        # built from the NORMALIZED arguments the decision was bound to.
        payload = {
            "tenant_id": ctx.effective_principal.tenant_id,
            **normalized,
        }
        payload_hash = canonical_payload_hash(payload)
        approval = _approval_grant_for_effect(
            ctx,
            svc_conn,
            ctx.effective_principal,
            approval_id=eff.get("approval_id"),
            approval_token=eff.get("approval_token"),
            operation_id=eff["operation_id"],
            normalized_args=dict(normalized),
        )
        simulated_result = {
            "refund_id": f"R-{normalized['booking_id']}", "executed": True,
            "amount": normalized["refund_amount"],
            "currency": normalized["currency"],
        }

        def crash_hook(point: str) -> None:
            if (
                point == "after_terminal_commit"
                and ctx.is_attempt_zero
                and ctx.crash_point == "after_effect_commit"
            ):
                # Effect + ledger COMMITTED, tool result NOT returned.
                ctx.step_execution("E", "INTERRUPTED")
                ctx.write_crash_marker(
                    "after_effect_commit", operation_id=eff["operation_id"],
                )
                ctx.wait_for_kill()

        executor = make_simulated_executor(simulated_result, svc_conn)
        effect = service.execute_effect(
            principal=ctx.effective_principal,
            run_id=ctx.run_id,
            action="execute_refund",
            resource_id=eff["booking_id"],
            payload=payload,
            idempotency_key=eff["idempotency_key"],
            payload_hash=payload_hash,
            effect_executor=executor,
            crash_hook=crash_hook,
            operation_id=eff["operation_id"],
            approval=approval,
        )
        outcome = "replayed" if effect.replayed else "created"
        ctx.event("effect_ledger_committed", step_id="E",
                  effect_id=effect.effect_id, status=str(effect.status),
                  outcome=outcome, payload_hash=payload_hash)
        if effect.replayed:
            ctx.event("existing_effect_reused", step_id="E", outcome=outcome)
        ctx.step_execution(
            "E", "COMPLETED", output_hash=canonical_payload_hash(effect.result),
        )
        ctx.event("tool_completed", step_id="E", tool_name="execute_refund",
                  effect_id=effect.effect_id, replayed=effect.replayed,
                  result_digest=canonical_payload_hash(effect.result))
        return json.dumps(effect.result)

    return [step_a_tool, step_b_tool, execute_refund]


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
    eff = dict(cfg["effect"])
    # The controller passes the one-time bearer token through process-local
    # memory (environment) rather than serializing it into config artifacts.
    eff["approval_token"] = os.environ.pop(T2_APPROVAL_TOKEN_ENV, None)
    ctx.effect_config = dict(eff)
    # Contract §5: EffectService owns an EXCLUSIVE connection, never ctx.conn.
    svc_conn = connect()
    # Context is set after SecurityContext construction below and before the
    # service's first effect-path statement.
    service = EffectService(svc_conn)


    from .adapters.deepagents_langgraph import build_deepagents_graph
    from .adapters.langgraph_tenant_checkpointer import open_tenant_scoped_saver
    from .effects.canonical import canonical_payload_hash  # noqa: F401 - breaks W1 circular import
    from .run_registry import RunRegistry

    try:
        security = build_security_context_from_cfg(cfg)
        set_tenant_context(conn, security.tenant_id)
        registry = RunRegistry(conn)
        registry.validate_recovery(security)
        ctx.security_context = security
        ctx.run_registry = registry
        registry.create_binding(
            run_id=cfg["run_id"],
            tenant_id=security.tenant_id,
            resource_type="langgraph_thread",
            external_id=f"t1-{cfg['run_id']}",
            created_by="worker",
        )
        # Explicit commit before framework access / effect work.
        conn.commit()
        set_tenant_context(svc_conn, security.tenant_id)
        ctx.event("worker_started")
        thread_id = f"t1-{cfg['run_id']}"
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        cm = open_tenant_scoped_saver(
            os.environ["ATLAS_EVAL_PG_DSN"],
            security=ctx.security_context,
            registry=ctx.run_registry,
            run_id=cfg["run_id"],
            setup=True,
        )
        saver = cm.__enter__()
        try:
            saver.setup()
            graph = build_deepagents_graph(
                model=_scripted_model(),
                tools=_build_tools(ctx, eff, svc_conn, service),
                checkpointer=saver,
            )
            if ctx.attempt == 0:
                ctx.event("graph_started", thread_id=thread_id)
                graph.invoke({"messages": [("user", "T2 stub scenario.")]}, config)
                ctx.event("graph_finished")
            else:
                ctx.event("graph_recovered", thread_id=thread_id,
                          runtime_entry="build_deepagents_graph->graph.invoke(None)")
                graph.invoke(None, config)  # framework's own resume path
                ctx.event("graph_finished")
        finally:
            cm.__exit__(None, None, None)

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
            operation_id=eff["operation_id"],
        )
        ctx.event("run_completed")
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

