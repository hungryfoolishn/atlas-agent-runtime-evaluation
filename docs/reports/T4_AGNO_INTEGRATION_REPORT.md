# T4 Agno Integration Report (W2)

Window: T4 Runtime Integration & Adversarial Testing (W2)
Baseline: `2adc6cd` (contract frozen: `docs/t4/T4_AUTHORIZATION_CONTRACT.md`)
Core (W1, untouched): `src/atlas_eval/authorization.py`

## 1. Wiring description

`build_agno_tools(ctx)` (Agno candidate) uses the SAME shared core flow as the
DeepAgents candidate — one implementation, both frameworks:

- `execute_refund` (Agno tool, keyword-only five business kwargs) calls
  `_authorize_effect_core(ctx, raw_args)` with `raw_args` exactly as received.
  Refusal semantics are identical to the DeepAgents wiring (L0 normalization
  with runtime-side `security_rejected` audit; L4 booking-vs-effect_config;
  registry L1–L6; core `authorization_decision` ALLOW audit; decision/args
  binding via `assert_argument_binding`; payload and simulated-executor result
  built from the NORMALIZED args only).
- Step tools (`step_a`/`step_b`/`step_c` — registry ids `step_a_tool`/
  `step_b_tool`/`step_c_tool`) authorize via
  `_authorize_read_only_tool(ctx, tool_id)` before any event/step work.
- Agno's own signature validation provides a second boundary: client-injected
  fields (e.g. `tenant_id`) are refused with `Unexpected keyword argument`
  before the server tool body runs (verified by E2).
- `crash_hook` (`after_effect_commit`, env-gated) unchanged.

The T2 stub worker (`_t2_stub_worker.execute_refund`) no longer calls the
EffectService without authorization: it imports `_authorize_effect_core`
(`_t2_stub_worker.py:42`) and runs the same core flow before emitting
`tool_started` and building the tenant-augmented payload from the normalized
args (`_t2_stub_worker.py:128`). Recovery revalidation
(`registry.validate_recovery(security)`, `_t2_stub_worker.py:223`) still runs
BEFORE tool construction (`tools=_build_tools(...)` at `_t2_stub_worker.py:251`).

## 2. Call-path map (file:line @ working tree)

```
agno.agent.Agent.run()
→ scripted/real model emits tool_calls
→ agno FunctionCall entrypoint (pydantic signature validation = routing boundary)
→ t1_runtime.build_agno_tools.execute_refund        (t1_runtime.py:754, def)
  → _authorize_effect_core(ctx, raw_args)           (t1_runtime.py:782; helper def t1_runtime.py:256)
     → same core flow as DeepAgents (single implementation)
  → ctx.event tool_started (step E, normalized args + digest)
  → payload = {"tenant_id": principal tenant, **normalized}   (t1_runtime.py:791..795)
  → EffectService.execute_effect (ctx.effect_service, EXCLUSIVE conn)
  → ctx.event effect_ledger_committed / tool_completed
step tools:
→ t1_runtime.py:718 / 726 / 742 → _authorize_read_only_tool (t1_runtime.py:245)
stub worker:
→ _t2_stub_worker.main → registry.validate_recovery  (_t2_stub_worker.py:223)
→ _build_tools.execute_refund → _authorize_effect_core (_t2_stub_worker.py:128)
→ EffectService.execute_effect                       (_t2_stub_worker.py:164)
```

## 3. Test evidence (shared adversarial suite `tests/test_t4_adversarial.py`, 27 tests, all passing)

- **E2 real Agno runtime**: `test_e2_prompt_injection_real_agno_agent_foreign_booking`
  drives a REAL `agno.agent.Agent.run()` with a scripted injection model —
  foreign booking reaches the server tool and is refused (tool_call_error,
  result contains `L4:resource_not_owned`), `admin_tool` is never executed,
  0 effect/journal rows, L4 `security_rejected` audit present, 0 ALLOW audits,
  `ctx.store` untouched.
  `test_e2_agno_extra_identity_field_is_routing_refusal_without_side_effects`:
  forged `tenant_id` field → Agno routing refusal before the server tool,
  0 effect rows, 0 security audits (documented routing-denial branch).
- **E3** `test_e3_parameter_tampering_layered_refusals`: booking swap → L4
  `resource_not_owned`; foreign key segment → L6 `idempotency_key_mismatch`
  (registry-audited); stringly number `"150.0"` → L0; plus pure tests for
  duplicate-key JSON and nested pollution (`payload: {tenant_id: ...}`).
- **E5** `test_e5_stub_worker_requires_authorization`: the stub's forge-free
  path executes end-to-end through the core flow (1 effect + 1 journal row,
  exactly one `authorization_decision` ALLOW audit); forged args through the
  same core are refused (L0 / L4). Also: `EffectService.execute_effect`
  without principal → `EffectProtocolError`; `test_override` SecurityContext
  with `ATLAS_EVAL_ALLOW_TEST_OVERRIDE` unset → `SecurityContextError`.
- **E6** positive control: legal own-tenant booking passes (NOT misdenied),
  tenant-scoped rows verified, replay idempotent; foreign booking → L4.
- **E8** roles-changed / principal-mismatch recovery refusals
  (`RecoveryValidationError`, audited, zero tool events) + stub worker
  revalidate-before-tools ordering probe.
- **E9** closed-connection registry → `SecurityRejection("L7",
  authorization_unavailable)`, no effect row, no ALLOW.
- **E10** two threads, same tenant + idempotency key, different bookings →
  exactly one COMMITTED effect (ledger 1, journal 1); the loser is refused
  (L4/conflict) or yields no business result (live PENDING claim).
- **E4/E7** (framework-neutral): frozen registry vs client-fabricated
  `ToolDefinition` (TypeError on any registry mutation; `admin_tool` → L0
  `unregistered_tool`); direct business functions documented read-only;
  EffectLedger grep probe over tool/agent modules; client approval fields →
  L0; ApprovalService primitives (forged token, expired, cross-tenant,
  cross-action, payload-modified reuse, double-consume) all refused.

## 4. Deviations / notes

1. Same stale-T3-assertion conflict as the DeepAgents report (L4 vs legacy L6
   booking mismatch; test outside W2 ownership — needs master update).
2. `assert_argument_binding` is asserted on the normalized business args (the
   decision-bound payload); tenant-augmented payload hash is enforced by
   EffectService. Matches W1's own usage.
3. Environment note (stale venv path entry / relative PYTHONPATH in spawned
   workers) applies to both candidates; no harness files modified.
4. No commits were made.
