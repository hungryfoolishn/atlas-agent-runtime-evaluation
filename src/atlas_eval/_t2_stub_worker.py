"""TEST-ONLY T2 worker-contract stub (Window 4).

NOT for formal experiments. This module exists so the Window-4 controller
(``atlas_eval.t2_controller``) can be verified end-to-end against
T2_WORKER_CONTRACT_V1 before the runtime-tool wiring (Window 2) lands:

- writes a REAL LangGraph PostgresSaver checkpoint (cross-process readable
  through the framework's own get_state);
- records the contracted ``t1_events`` (tool_started with args digest);
- records step ``E`` RUNNING before the effect and never COMPLETED pre-kill;
- creates the effect row via the existing ``EffectLedger`` storage class
  (stub shortcut; the real T2 worker calls EffectService -- identical row
  shape for evidence purposes);
- writes the ``after_effect_commit`` crash marker (own transaction) then
  blocks for the OS kill (attempt 0), never returning a tool result;
- attempt 1 re-reads the checkpoint, replays the effect through the ledger
  replay path, extends the checkpoint with the effect tool message, and
  completes with the ``run_completed`` marker.

Formal T2 experiments MUST use ``atlas_eval.t1_worker`` (real runtime); this
stub is only referenced by controller integration tests.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from pathlib import Path

from .crash import CrashMarkerStore, CrashPoint
from .effect_ledger import EffectLedger
from .effects.canonical import canonical_payload_hash
from .pg import HARNESS_SCHEMA, connect, ensure_harness_schema
from .t1_runtime import T1RuntimeContext


def _checkpoint(channel_values: dict) -> dict:
    import time as _time

    return {
        "v": 1,
        "id": uuid.uuid4().hex,
        "ts": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
        "channel_values": channel_values,
        "channel_versions": {k: 1 for k in channel_values},
        "versions_seen": {},
        "updated_channels": list(channel_values),
    }


def _persist_checkpoint(cfg: dict, messages: list) -> None:
    from langgraph.checkpoint.postgres import PostgresSaver

    cm = PostgresSaver.from_conn_string(os.environ["ATLAS_EVAL_PG_DSN"])
    saver = cm.__enter__()
    try:
        saver.setup()
        config = {"configurable": {"thread_id": f"t1-{cfg['run_id']}", "checkpoint_ns": ""}}
        saver.put(
            config,
            _checkpoint({"messages": messages, "run_id": cfg["run_id"]}),
            {"source": "input", "step": cfg["attempt"]},
            {},
        )
        got = saver.get_tuple(config)
        if got is None:
            raise RuntimeError("checkpoint read-back failed right after put")
    finally:
        cm.__exit__(None, None, None)


def _read_messages(run_id: str) -> list:
    from langgraph.checkpoint.postgres import PostgresSaver

    cm = PostgresSaver.from_conn_string(os.environ["ATLAS_EVAL_PG_DSN"])
    saver = cm.__enter__()
    try:
        config = {"configurable": {"thread_id": f"t1-{run_id}", "checkpoint_ns": ""}}
        got = saver.get_tuple(config)
        if got is None:
            raise RuntimeError(f"cross-process read: no checkpoint for t1-{run_id}")
        return got.checkpoint.get("channel_values", {}).get("messages", []) or []
    finally:
        cm.__exit__(None, None, None)


def _tool_messages() -> list:
    from langchain_core.messages import ToolMessage

    return [
        ToolMessage(
            content=json.dumps({"order_snapshot": {"orders": []}}),
            tool_call_id="call-step-a",
            name="step_a_tool",
        ),
        ToolMessage(
            content=json.dumps({
                "payment_snapshot": {"payment": {}},
                "supplier_snapshot": {"supplier": {}},
            }),
            tool_call_id="call-step-b",
            name="step_b_tool",
        ),
    ]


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
    eff = cfg["effect"]
    ledger = EffectLedger(conn)
    from langchain_core.messages import ToolMessage

    try:
        ctx.event("worker_started")
        attempt = ctx.attempt
        if attempt == 0:
            _persist_checkpoint(cfg, _tool_messages())
        else:
            existing = _read_messages(cfg["run_id"])
            if len(existing) < 2:
                raise RuntimeError(
                    f"recovery: expected persisted read-step messages, have {len(existing)}"
                )
            messages = list(existing) + [
                ToolMessage(
                    content=json.dumps(eff["simulated_result"]),
                    tool_call_id="call-execute-refund",
                    name="execute_refund",
                ),
            ]
            _persist_checkpoint(cfg, messages)

        ctx.event(
            "tool_started", step_id="E", runtime="langgraph",
            tool_name="execute_refund", tool_call_id="call-execute-refund",
            args=eff["tool_call_args"], args_digest=canonical_payload_hash(eff["tool_call_args"]),
        )
        ctx.step_execution("E", "RUNNING")

        if attempt == 0 and "after_effect_commit" in set(cfg.get("crash_points") or []):
            ledger.commit(
                tenant_id=cfg["tenant_id"], run_id=cfg["run_id"],
                operation_id=eff["operation_id"], idempotency_key=eff["idempotency_key"],
                action=eff["action"], payload_hash=eff["payload_hash"],
                result=eff["simulated_result"],
            )
            ctx.write_crash_marker("after_effect_commit", operation_id=eff["operation_id"])
            # Block until the OS kill: no tool result returned to any runtime,
            # no further checkpoint write, step E never COMPLETED.
            ctx.wait_for_kill()

        # Attempt 1 (recovery): ledger replay path returns the ORIGINAL result.
        outcome, effect = ledger.commit(
            tenant_id=cfg["tenant_id"], run_id=cfg["run_id"],
            operation_id=eff["operation_id"], idempotency_key=eff["idempotency_key"],
            action=eff["action"], payload_hash=eff["payload_hash"],
            result=eff["simulated_result"],
        )
        ctx.event("tool_call_replayed", step_id="E",
                  original_tool_call_id="call-execute-refund")
        ctx.event("existing_effect_reused", step_id="E", outcome=outcome)
        ctx.step_execution("E", "COMPLETED", output_hash=canonical_payload_hash(effect["result"]))
        ctx.event("tool_completed", step_id="E", outcome=outcome)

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
        ctx.event("run_completed", outcome=outcome)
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
