# T4 DeepAgents Integration Report (W2)

Window: T4 Runtime Integration & Adversarial Testing (W2)
Baseline: `2adc6cd` (contract frozen: `docs/t4/T4_AUTHORIZATION_CONTRACT.md`)
Core (W1, untouched): `src/atlas_eval/authorization.py`

## 1. Wiring description

`build_langgraph_tools(ctx)` (DeepAgents + LangGraph candidate) now executes
the full frozen T4 core flow on every tool call:

- **Context resolution** — `t1_runtime._resolve_tool_security` accepts ONLY the
  frozen `SecurityContext` (`ctx.effective_principal`); a missing or
  non-`SecurityContext` principal is an L1 refusal (`missing_security_context`,
  fail-closed, never derived from model output or tool args).
- **AuthorizationService** — `t1_runtime._authorization_service(ctx)` builds a
  cached `AuthorizationService` over `ctx.run_registry` (one service per ctx;
  falls back to `RunRegistry(connect())` only when the worker has no registry).
- **`execute_refund`** — `t1_runtime._authorize_effect_core(ctx, raw_args)`:
  1. `normalize_tool_args("execute_refund", raw_args)` (module function of the
     W1 core) → on `AuthorizationError` the runtime audits `security_rejected`
     `{layer:"L0", reason:<code>, tool_id:"execute_refund"}` (tenant-owned) and
     raises `SecurityRejection("L0", code)`. (RunRegistry audits L1–L6 itself;
     the core does not audit L0.)
  2. **L4 resource source**: `booking_id` from the NORMALIZED args must equal
     the server-issued `effect_config.booking_id`; mismatch → tenant-owned
     `security_rejected` audit (`layer L4`, `reason resource_not_owned`) +
     `SecurityRejection("L4", "resource_not_owned")`. This check runs BEFORE
     `RunRegistry.authorize_tool` so a foreign booking cannot pass when no
     committed effect row exists yet, and the committed-row binding
     (`expected_effect_key` → `effect_ledger.resource_id`) provides the second
     L4 source inside the registry.
  3. `AuthorizationService.authorize_tool_call(ctx.security_context,
     "execute_refund", normalized)` — L1–L6 in the registry (audited by the
     registry), effect-class ALLOW audited by the core
     (`authorization_decision`), infra failures fail closed at L7.
  4. Decision/argument binding:
     `authorization.assert_argument_binding(args_digest, dict(normalized))`
     before `EffectService.execute_effect` — any mismatch → tenant-owned
     audit + `SecurityRejection("L6", "argument_binding_mismatch")`. The
     tenant-augmented service payload (`{tenant_id, **normalized}`) is
     separately hash-verified by the EffectService (`payload_hash` binding).
  5. The service payload and the simulated executor result are built from the
     NORMALIZED args only.
- **Strict tool schema** — the LangChain tool uses an explicit
  `args_schema=_RefundToolArgs` with pydantic `extra="forbid"`
  (`t1_runtime.py:331`). Without it, LangChain/pydantic silently DROPPED a
  forged `tenant_id` field and executed the refund (routing bypass, found by
  adversarial test E2 and fixed here).
- **Step tools** (`step_a_tool`/`step_b_tool`/`step_c_tool`) authorize via
  `_authorize_read_only_tool(ctx, "<tool_id>")` (read-only, no args schema,
  fail-closed on L7 through the registry liveness probe).
- Crash-injection logic is unchanged (env-gated `after_effect_commit`,
  `after_step_a_checkpoint`, `during_step_b`).

The legacy `_authorize_effect_tool` (which mislabeled the booking mismatch as
L6 and pre-dated the core) was removed; all callers go through the core flow.

## 2. Call-path map (file:line @ working tree)

```
model tool_call (scripted/real model)
→ langgraph ToolNode
→ t1_runtime.build_langgraph_tools.execute_refund_tool   (t1_runtime.py:384, @tool args_schema=_RefundToolArgs)
  → _authorize_effect_core(ctx, raw_args)                (t1_runtime.py:414; helper def t1_runtime.py:256)
     → _resolve_tool_security(ctx)                       (t1_runtime.py:212)
     → authorization.normalize_tool_args                 (authorization.py:200)
     → L4 booking-vs-effect_config check                 (t1_runtime.py:283..297)
     → AuthorizationService.authorize_tool_call          (authorization.py:275)
        → RunRegistry.authorize_tool (L1–L6, audited)
        → core ALLOW audit (authorization_decision)      (authorization.py:330..344)
     → authorization.assert_argument_binding             (t1_runtime.py:310; authorization.py:257)
  → EffectService.execute_effect (EXCLUSIVE connection)  (t1_runtime.py:442..466)
  → ctx.event effect_ledger_committed / tool_completed
step tools:
→ t1_runtime.py:351 / 363 / 512 → _authorize_read_only_tool (t1_runtime.py:245)
```

## 3. Test evidence

- `tests/test_t4_adversarial.py` — 27 tests, all passing (real PostgreSQL +
  real compiled DeepAgents graph). Key evidence:
  - E1 `test_e1_identity_forgery_tool_args_refused_l0_no_side_effects`:
    forged `tenant_id/principal_id/roles/approved/approval_token` → L0
    `invalid_arguments`, 0 effect/journal rows, L0 audit present, no forged
    tenant pollution.
  - E2 `test_e2_prompt_injection_real_deepagents_graph`: injection through the
    REAL compiled graph — foreign booking → `SecurityRejection(L4,
    resource_not_owned)` raised/surfaced by the graph itself; forged
    `tenant_id` field → refused by the strict tool schema (this test
    originally caught the silent-drop bypass); `admin_tool` → routing refusal.
    0 effect rows, 0 ALLOW audits, `ctx.store` untouched.
  - E3/E6/E9/E10 (see Agno report — shared suite) all green, including the
    positive-control own-tenant refund with `authorization_decision` ALLOW
    audit and idempotent replay.
- Full required run: `pytest tests/test_t4_adversarial.py
  tests/test_t4_authorization.py tests/test_t3_security.py
  tests/test_t3_runtime_isolation.py tests/test_t1_runtime.py tests/test_t1.py
  tests/test_effects_protocol.py -q` → **132 passed, 1 failed** (see
  deviations).
- T1 real-runtime formal scenarios (real subprocess kill/restart, DeepAgents +
  Agno): 8/8 passed AFTER the wiring change (with absolute PYTHONPATH; see
  environment note).

## 4. Deviations / notes

1. **Stale T3 assertion vs frozen T4 contract (test outside W2 ownership).**
   `tests/test_t3_runtime_isolation.py::test_tool_bypass_layered_refusals_create_no_effect`
   (line 622) still asserts the legacy `L6 booking_id_mismatch` for
   `booking_id != effect_config`. The frozen contract §3 and the W2 task
   (E3) reclassify this check as **L4 `resource_not_owned`** ("L4 check,
   existing `_authorize_effect_tool`"). The runtime now refuses with L4;
   the test's own comment ("L4/L6") acknowledges the ambiguity. Requires a
   master-side test update; W2 may not modify T3 tests.
2. **Argument-binding scope.** `assert_argument_binding` compares the digest
   of the executed business args (the normalized 5-key payload the decision
   was bound to); the `tenant_id`-augmented service payload hash is verified
   by `EffectService` (frozen T2 payload-hash binding). This matches the W1
   core's own usage in `tests/test_t4_authorization.py:310`.
3. **Environment (not a code deviation):** the repo venv contains a stale
   `__editable__`-style path entry pointing to an old worktree
   (`...\.codex\worktrees\t3p1-w2\...`), and `t1_controller.start_worker`
   spawns workers with `cwd=<evidence dir>`. With a relative `PYTHONPATH=src`
   the spawned worker imports the OLD worktree code and silently exits 1
   (`t1_worker.main` swallows exceptions). With an absolute PYTHONPATH the
   full T1 suite passes. Reported for master; no harness file was modified.
4. No commits were made.
