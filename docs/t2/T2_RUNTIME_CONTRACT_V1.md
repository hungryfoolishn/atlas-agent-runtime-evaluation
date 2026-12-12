# T2 Runtime Contract V1 — Frozen (master release, Phase 2 gate)

Status: **FROZEN** — binding for windows 1–4 from this release onward.
Baseline: `162ea9e`. Supersedes conflicting names/step-ids/fields found in the
Phase-1 integration review (8 gaps, all verified in code, listed in §8).

## 1. Unified tool name

- Registered tool name (as seen by the model AND as recorded in events and
  ledger rows): **`execute_refund`** for BOTH candidates.
- DeepAgents: the LangChain tool function may keep an internal Python name,
  but it MUST be registered with the public name `execute_refund`
  (`@tool("execute_refund", ...)` or an equivalent explicit-name mechanism —
  no framework limitation exists; `langchain_core.tools.tool` accepts an
  explicit name).
- Agno: tool function `__name__ = "execute_refund"` (already compliant).
- Ledger rows: `action = "execute_refund"`; `operation_id` MUST NOT reuse the
  idempotency key (service derives its own default when omitted).

## 2. Unified business parameters (identical semantics, both candidates)

The scripted model emits tool-call args with EXACTLY these keys:

```json
{
  "booking_id": "<from run config effect_booking_id>",
  "refund_amount": <float>,
  "currency": "<from run config>",
  "reason": "<from run config>",
  "idempotency_key": "<from run config>"
}
```

Rules:
1. `tenant_id` is NOT a tool argument. The tool obtains the tenant from
   `ctx.effective_principal` (server-side; model-supplied tenant values are
   never trusted). The ledger row tenant comes from the principal.
2. `idempotency_key` comes from the run config; identical across Worker 1/2.
3. `payload` built inside the tool for hashing =
   `{tenant_id, booking_id, refund_amount, currency, reason, idempotency_key}`
   where `tenant_id` is the PRINCIPAL tenant (so both candidates hash
   byte-identical payloads).
4. `payload_hash` = `atlas_eval.effects.canonical_payload_hash(payload)`.
   No runtime may implement its own hash or ledger logic.
5. Both candidates pass the SAME semantic payload to `EffectService`.

## 3. Unified step id and event contract

- Business-effect step id: **`E`** everywhere (events, step_execution rows,
  controller assertions). `REFUND` / `EFFECT` are retired.

`tool_started` metadata (event model fields, append-only t1_events):

```
run_id, tenant_id, candidate, worker_id, attempt, step_id="E",
tool_name="execute_refund", args_digest, args
```

`tool_completed` metadata:

```
run_id, tenant_id, candidate, worker_id, attempt, step_id="E",
tool_name="execute_refund", effect_id, replayed(bool), result_digest
```

`effect_ledger_committed` metadata:

```
run_id, tenant_id, effect_id, status, outcome("created"|"replayed"),
payload_hash
```

- `args_digest` = canonical hash of the tool-call args dict (the same
  `canonical_payload_hash` function); recorded on BOTH workers' tool_started
  events so the controller can assert Worker1/Worker2 args equality.
- `result_digest` = canonical hash of the returned result object.
- Forbidden in all events: DSNs, credentials, tokens.

## 4. State contract (controller-verifiable)

| Transition | Evidence |
|---|---|
| first execution | step_execution(E, attempt 0, RUNNING) |
| effect + ledger committed, tool result NOT returned | crash marker `after_effect_commit` (own transaction, committed) AND step_execution(E, attempt 0) stuck RUNNING (never COMPLETED) AND framework state (checkpoint/session) contains NO effect result |
| worker 1 killed | worker1 exit_code != 0, verified exit |
| worker 2 re-invocation | tool_started(E, attempt 1) with identical args_digest |
| replay | outcome=replayed, effect_ledger_committed(replayed), same result |
| completion | step_execution(E, attempt 1, COMPLETED), run completed |

Core target counters: Runtime Tool Calls = 2, Effect Created = 1,
Effect Replayed = 1, Simulated Business Effects = 1, Worker 1 Kill = 1,
Worker 2 Recovery = 1, Final Runtime Status = completed.

## 5. Effect Service connection rule (frozen protocol §7.2)

- `EffectService` owns an EXCLUSIVE connection; the harness event connection
  (`ctx.conn`) must never carry service work.
- Window 1 fix: DeepAgents tool path constructs the service on a dedicated
  connection (e.g. `EffectService(connect())` in the tool, or a
  service instance supplied via `ctx.effect_service` built on its own
  connection) — replacing the current `EffectService(ctx.conn)`.

## 6. Run ID / session id rule

- Controller-generated T2 run_ids MUST NOT start with `t2-` (use
  `t2run-{hex}` style) to avoid the `t2-t2-` session double prefix, OR the
  session prefix function must be made idempotent. Adopted rule: **T2
  controller generates run_id = `t2run-{hex}`**; Agno session stays
  `t2-{run_id}` → `t2-t2run-…` (single prefix, no collision).

## 7. File ownership (Phase 2, binding)

| Window | Owns | Must not touch |
|---|---|---|
| W1 | `effects/service.py`, `effect_ledger.py` (storage-layer commit removal follow-ups), `pg.py` migrations, `tests/test_effects_protocol.py` | `t1_runtime.py`, `t1_worker.py`, `t1_controller.py`, `t2_controller.py` |
| W2 | `t1_runtime.py` DeepAgents sections (`build_langgraph_tools`, scripted model, principal), `tests/test_t2_deepagents_refund_tool.py` | `t1_worker.py` agno path, `t2_controller.py`, `effects/service.py` |
| W3 | `t1_runtime.py` Agno sections (`build_agno_tools`, `build_agno_scripted_model`, session prefix), `t1_worker.py` agno orchestration, `tests/test_t2_agno_tool.py` | langgraph tool sections, `t2_controller.py`, `effects/service.py` |
| W4 | `t2_controller.py`, `tests/test_t2_controller.py`, `_t2_stub_worker.py` (test-only), `reports/t2/**` | `t1_runtime.py`, `t1_worker.py`, `effects/service.py` |

Cross-window interface issues → report to master; no unilateral contract
changes. `t1_runtime.py` is shared by W2/W3: each edits ONLY its own sections;
master resolves any residual conflicts.

## 8. The 8 integration gaps this contract closes (verified in code at 162ea9e)

1. DeepAgents scripted model gates on `cfg["effect_booking_id"]` while the
   controller supplies a different effect config shape → contract §2: config
   key is `effect_config` (controller-owned) and the model reads
   `ctx.effect_config`/`cfg["effect"]` — single source, defined here.
2. Tool names diverged (`execute_refund_tool` vs `execute_refund`) → §1.
3. step ids diverged (`E` / `REFUND` / `EFFECT`) → §3.
4. args_digest / missing tenant_id in tool args → §2.1, §3.
5. DeepAgents EffectService on `ctx.conn` → §5.
6. `t2-t2-` session double prefix → §6.
7. W4 single-run stale-row flake → W4 task: idempotent cleanup in
   `test_t2_window_single_run_langgraph_contract_stub`.
8. W4 stub ≠ real runtime → Phase 2 single experiments MUST use
   `atlas_eval.t1_worker` (real graph/agent); the stub remains TEST-ONLY.

## 9. Acceptance gate

Single experiment per candidate (real `t1_worker`) must satisfy §4 counters
and evidence rules; master reviews raw evidence (DB + framework state, not
worker logs alone) before authorizing the formal 40-run batch.
