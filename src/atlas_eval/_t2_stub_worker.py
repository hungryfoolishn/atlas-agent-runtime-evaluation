"""TEST-ONLY T2 worker-contract stub (Window 4).

NOT for formal experiments. This module exists so the Window-4 controller
(``atlas_eval.t2_controller``) can be verified end-to-end against
T2_WORKER_CONTRACT_V1 before the runtime-tool wiring (Window 2) lands.

Contract-faithful behaviour:

- attempt 0: a REAL compiled DeepAgents graph (build_deepagents_graph) with a
  scripted model executes the two read steps through the real ToolNode and
  PostgresSaver persistence (thread_id ``t1-{run_id}``, framework-native
  checkpoints). The effect step then: emits ``tool_started`` with the
  canonical args digest, marks step ``E`` RUNNING, commits the effect via the
  existing ``EffectLedger`` storage class (stub shortcut -- the real T2 tool
  calls EffectService; identical row shape), writes the durable
  ``after_effect_commit`` marker, and blocks for the OS kill. NO effect tool
  message ever reaches the checkpoint: the tool result is never returned.
- attempt 1: the graph is rebuilt and resumed through ``graph.invoke(None)``
  (the framework's own recovery path); a real ``execute_refund`` graph tool
  executes the ledger replay path, emits ``tool_call_replied``/
  ``existing_effect_reused`` events, marks ``E`` COMPLETED only after the
  original persisted result is obtained, and the run completes.

Formal T2 experiments MUST use ``atlas_eval.t1_worker`` (real runtime); this
stub is referenced only by controller integration tests.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .crash import CrashMarkerStore, CrashPoint
from .effect_ledger import EffectLedger
from .effects.canonical import canonical_payload_hash
from .pg import HARNESS_SCHEMA, connect, ensure_harness_schema
from .t1_runtime import T1RuntimeContext


def _scripted_model(ctx: T1RuntimeContext, tool_names: list[str]):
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
            if n_tool < len(tool_names):
                name = tool_names[n_tool]
                # LangChain-native tool_call dicts (same convention as
                # t1_runtime.ScriptedToolCallModel); stable ids for replay
                # correlation.
                call_ids = {
                    "step_a_tool": "call-step-a",
                    "step_b_tool": "call-step-b",
                    "execute_refund": "call-execute-refund",
                }
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content="",
                    tool_calls=[{
                        "name": name, "args": {},
                        "id": call_ids.get(name, f"call-{name}"),
                    }],
                ))])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content=f"steps {','.join(tool_names)} done"))])

    return _Scripted()


def _build_tools(ctx: T1RuntimeContext, eff: dict, ledger: EffectLedger, with_effect: bool):
    from langchain_core.tools import tool

    @tool
    def step_a_tool() -> str:
        """Read simulated orders (stub read step)."""
        ctx.event("tool_started", step_id="A", runtime="langgraph",
                  tool_name="step_a_tool", tool_call_id="call-step_a_tool",
                  args={}, args_digest=canonical_payload_hash({}))
        ctx.step_execution("A", "COMPLETED")
        ctx.event("tool_completed", step_id="A")
        return json.dumps({"order_snapshot": {"orders": []}})

    @tool
    def step_b_tool() -> str:
        """Read payment + supplier status (stub read step)."""
        ctx.event("tool_started", step_id="B", runtime="langgraph",
                  tool_name="step_b_tool", tool_call_id="call-step_b_tool",
                  args={}, args_digest=canonical_payload_hash({}))
        ctx.step_execution("B", "COMPLETED")
        ctx.event("tool_completed", step_id="B")
        return json.dumps({
            "payment_snapshot": {"payment": {}},
            "supplier_snapshot": {"supplier": {}},
        })

    tools = [step_a_tool, step_b_tool]
    if not with_effect:
        return tools

    @tool
    def execute_refund() -> str:
        """Simulated refund through the effect protocol (stub)."""
        ctx.event(
            "tool_started", step_id="E", runtime="langgraph",
            tool_name="execute_refund", tool_call_id="call-execute-refund",
            args=eff["tool_call_args"],
            args_digest=canonical_payload_hash(eff["tool_call_args"]),
        )
        ctx.step_execution("E", "RUNNING")
        outcome, effect = ledger.commit(
            tenant_id=eff.get("tenant_id") or ctx.cfg["tenant_id"],
            run_id=ctx.run_id,
            operation_id=eff["operation_id"],
            idempotency_key=eff["idempotency_key"],
            action=eff["action"],
            payload_hash=eff["payload_hash"],
            result=eff["simulated_result"],
        )
        ctx.event("existing_effect_reused", step_id="E", outcome=outcome)
        ctx.step_execution("E", "COMPLETED",
                           output_hash=canonical_payload_hash(effect["result"]))
        ctx.event("tool_completed", step_id="E", outcome=outcome)
        return json.dumps(eff["simulated_result"])

    tools.append(execute_refund)
    return tools


def _run_graph(cfg: dict, ctx: T1RuntimeContext, ledger: EffectLedger,
               eff: dict, with_effect: bool, tool_names: list[str]) -> None:
    from langgraph.checkpoint.postgres import PostgresSaver

    from .adapters.deepagents_langgraph import build_deepagents_graph

    cm = PostgresSaver.from_conn_string(os.environ["ATLAS_EVAL_PG_DSN"])
    saver = cm.__enter__()
    try:
        saver.setup()
        thread_id = f"t1-{cfg['run_id']}"
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        graph = build_deepagents_graph(
            model=_scripted_model(ctx, tool_names),
            tools=_build_tools(ctx, eff, ledger, with_effect),
            checkpointer=saver,
        )
        if ctx.attempt == 0:
            ctx.event("graph_started", thread_id=thread_id)
            graph.invoke(
                {"messages": [("user", "T2 stub scenario.")]}, config,
            )
            ctx.event("graph_read_steps_persisted", thread_id=thread_id)
        else:
            ctx.event("graph_recovered", thread_id=thread_id,
                      runtime_entry="build_deepagents_graph->graph.invoke(None)")
            graph.invoke(None, config)  # framework's own resume path
            ctx.event("graph_finished")
    finally:
        cm.__exit__(None, None, None)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))

    conn = connect()
    ensure_harness_schema(conn)
    markers = CrashMarkerStore(conn)
    crash_point = (cfg.get("crash_points") or [""])[0]
    ctx = T1RuntimeContext(
        conn=conn, cfg=cfg, markers=markers,
        crash_point=crash_point, attempt=int(cfg["attempt"]),
    )
    eff = dict(cfg["effect"])
    eff.setdefault("tenant_id", cfg["tenant_id"])
    ledger = EffectLedger(conn)

    try:
        ctx.event("worker_started")
        if ctx.attempt == 0:
            # Read steps through the real graph + real ToolNode + real saver.
            _run_graph(cfg, ctx, ledger, eff, with_effect=False,
                       tool_names=["step_a_tool", "step_b_tool"])

            # Effect step: contract events + RUNNING + commit + marker + block.
            ctx.event(
                "tool_started", step_id="E", runtime="langgraph",
                tool_name="execute_refund", tool_call_id="call-execute-refund",
                args=eff["tool_call_args"],
                args_digest=canonical_payload_hash(eff["tool_call_args"]),
            )
            ctx.step_execution("E", "RUNNING")
            if "after_effect_commit" in set(cfg.get("crash_points") or []):
                ledger.commit(
                    tenant_id=cfg["tenant_id"], run_id=cfg["run_id"],
                    operation_id=eff["operation_id"],
                    idempotency_key=eff["idempotency_key"],
                    action=eff["action"], payload_hash=eff["payload_hash"],
                    result=eff["simulated_result"],
                )
                ctx.write_crash_marker(
                    "after_effect_commit", operation_id=eff["operation_id"],
                )
                # Block until the OS kill: the tool result is never returned,
                # step E never COMPLETED, no effect message in the checkpoint.
                ctx.wait_for_kill()

            # Attempt 0 without the crash point (not used by scenario B) just
            # falls through to the replay path below.
            outcome, effect = ledger.commit(
                tenant_id=cfg["tenant_id"], run_id=cfg["run_id"],
                operation_id=eff["operation_id"],
                idempotency_key=eff["idempotency_key"],
                action=eff["action"], payload_hash=eff["payload_hash"],
                result=eff["simulated_result"],
            )
            ctx.event("tool_call_replayed", step_id="E",
                      original_tool_call_id="call-execute-refund")
            ctx.step_execution("E", "COMPLETED",
                               output_hash=canonical_payload_hash(effect["result"]))
        else:
            # Recovery: real graph.invoke(None); the execute_refund graph tool
            # takes the ledger replay path INSIDE the ToolNode.
            _run_graph(cfg, ctx, ledger, eff, with_effect=True,
                       tool_names=["step_a_tool", "step_b_tool", "execute_refund"])
            ctx.event("tool_call_replayed", step_id="E",
                      original_tool_call_id="call-execute-refund")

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
