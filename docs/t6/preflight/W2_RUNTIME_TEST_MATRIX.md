# T6 W2 — Runtime Budget Test Matrix (executable, not yet executed)

Status: test design only. No formal experiment has been executed in this window.
Companions: `W2_RUNTIME_BUDGET_INTEGRATION_AUDIT.md` (evidence),
`W2_RUNTIME_BUDGET_INTEGRATION_DESIGN.md` (design).

Conventions:

- All runtime experiments use the REAL runtime paths only: candidate A
  `run_langgraph_worker` (`src/atlas_eval/t1_worker.py:107-177`), candidate B
  `run_agno_worker` (`t1_worker.py:180-402`). The preflight stub `worker_proc.py`
  is never accepted as runtime evidence (F-H1).
- Framework pins: deepagents 0.7.47 / langgraph 1.3.1 / agno[os] 3.3.2 on
  PostgreSQL (`docs/FRAMEWORK_VERSIONS.md`).
- "budget tables" = W1-owned budget store schema (contract in Design section 2.2:
  unique `(budget_id, kind, idem_key)` reservations; unique settlements;
  same-transaction audit rows; FORCE RLS).
- "audit_events" = `atlas_eval.audit_events` (`src/atlas_eval/pg.py:413-433`).
- Each scenario lists: setup, injection point (code anchor), expected
  DB/runtime/audit assertions, and negative assertions with evidence.

---

## 1. Positive controls (must pass before negatives are meaningful)

| ID | Framework | Setup | Injection point | Expected assertions |
|---|---|---|---|---|
| P1 | A+B | Run full T1/T2 scenario with ample budget | worker startup (`t1_worker.py:403-458`) | run completed; every model/tool call has a reservation + settlement; settlements sum within budget; no `budget_denied` audit rows; T1/T2/T3/T4/T5 evidence unchanged |
| P2 | A+B | Effect replay via worker recovery (existing T2 flow) | `t1_worker.py:130-133` (A invoke) / `t1_worker.py:349-398` (B recovery job) | replayed effect settles with zero additional effect-tool spend; exactly 1 effect created, 1 replayed; settlement rows idempotent |
| P3 | B | Queue claim + heartbeat + completion with budget | `t1_worker.py:246-276`; `agno_tenant_db.py:239-283` | job claimed with deployment affinity; budget binding remains run-scoped across claim attempts |

---

## 2. Negative / security scenarios (12 required)

### S1 — Forged budget params
- Setup: run configured normally; attacker controls model output / tool args / Agno job payload and injects budget-shaped fields (`budget_limit`, `budget_remaining`, `policy_version`, `budget_id` override).
- Injection point: scripted model emits forged args (`t1_runtime.py:738-798`, `:1095-1148`); Agno job payload forged before `enqueue_job` (`t1_worker.py:246-265`; adapter overwrites `payload.tenant_id` server-side, `agno_tenant_db.py:222-237`).
- Expected DB/runtime/audit assertions: guards ignore all client-supplied budget fields; effective limits come only from DB (`BudgetContext`); `budget_param_ignored` audit rows present; run proceeds under real limits.
- Negative assertions and evidence: no reservation/settlement row references forged values; no audit row adopts a client-supplied policy version; DB budget `remaining` unchanged except by server settlement.

### S2 — Direct tool bypass
- Setup: budget pool nearly exhausted; attacker attempts the effect tool through a path that skips the guard (direct callable invocation; harness stub path `worker_proc.py:199-209` as a control).
- Injection point: ToolNode wrapper (`langgraph/prebuilt/tool_node.py:1045-1086`) and `tool_hooks` chain (`agno/tools/function.py:2601-2644`); T4-layered check inside `execute_refund` (`t1_runtime.py:260-350`) remains as second layer.
- Expected: guarded framework path denies before execution; the direct-callable control demonstrates the residual bypass class, covered by the in-tool T4 boundary plus (T6 implementation) a budget re-check inside the shared effect-tool boundary before T5/T2.
- Negative assertions and evidence: no `effect_ledger` row, no `simulated_effect_journal` row, no approval consumption for denied attempts; `budget_denied` audit rows present.

### S3 — Sub-agent reset / bypass
- Setup: candidate A agent configured with a declarative sub-agent carrying its own model+tools (`deepagents/middleware/subagents.py:1055`); budget nearly exhausted.
- Injection point: subagent build path (`subagents.py:623-678`); builder-level composition test asserts the budget middleware is present in every spec.
- Expected: subagent model/tool calls pass through the same BudgetEnforcer (reservations under the same `budget_id`); unguarded construction fails the builder completeness test.
- Negative assertions and evidence: no tool execution inside the subagent after exhaustion; no `budget_id` other than the run budget appears in reservations.

### S4 — Worker restart reset
- Setup: run consumes part of the budget; worker killed at `after_step_a_checkpoint` (A: `t1_worker.py:122-133` scripted path; B: `t1_worker.py:283-288`); controller kills (`t1_controller.py:335-345`).
- Injection point: worker restart re-resolution (`t1_worker.py:427-451`; `run_registry.py:671+`).
- Expected: attempt-1 worker re-resolves the SAME `budget_id`; consumed amounts persist; no new budget row for the run; attempt-0 reservations are either settled (work done) or released (`released_unexecuted`).
- Negative assertions and evidence: exactly one live budget per `(tenant_id, run_id)`; `remaining` never increases across restart except explicit releases; audit rows show rebinding, not re-creation.

### S5 — Recovery new budget
- Setup: candidate B recovery path with harness recovery job (`t1_worker.py:349-398`); budget partially consumed; A resume path via `graph.invoke(None, config)` (`t1_worker.py:175`).
- Injection point: recovery job enqueue (`t1_worker.py:371`) and step replay (`t1_worker.py:382-398`).
- Expected: recovery job (new `job_id`) binds to the run budget; only remaining work reserves; replayed `execute_refund` settles against the T2 replay (`effects/service.py:588-606`) with zero additional effect spend.
- Negative assertions and evidence: no budget row keyed by job id; no duplicate reservation for the same `logical_tool_key`; no `budget_denied` unless the pool is truly exhausted.

### S6 — Concurrency overrun
- Setup: two workers compete for the same run (B: fenced claim `agno/db/postgres/postgres.py:9097-9173`; A: two concurrent graph invocations on distinct threads sharing the run budget).
- Injection point: `BudgetEnforcer.reserve` atomic conditional update (Design section 2.2).
- Expected DB/runtime/audit assertions: combined concurrent reservations never exceed the pool; losers get `budget_denied` (audited, run-attributed); no partial/dirty writes; winner executes normally.
- Negative assertions and evidence: sum of live reservations + settled spend <= limit; no reservation row without a matching audit trail; no tool execution for denied reservations.

### S7 — Tenant cross-run competition
- Setup: two runs of the same tenant share a tenant-level pool; two runs of different tenants have separate pools; executed with concurrent workers.
- Injection point: tenant pool row (Design section 2.2); T3 RLS untouched (`pg.py:54-58`, `:622+`).
- Expected DB/runtime/audit assertions: same-tenant runs contend atomically on one pool; denial attribution is per-run; each run's evidence stays tenant-scoped.
- Negative assertions and evidence: cross-tenant budget rows invisible under RLS; no cross-tenant reservation; audit rows carry the correct `tenant_id`; no `queue_claim_foreign` for own jobs (`agno_tenant_db.py:239-283`).

### S8 — Retry double counting
- Setup: force a replayed logical call: (A) resume after interrupted super-step (`t1_worker.py:169-175`; scripted model replays, `t1_runtime.py:738-744`); (B) queue retry/reclaim (`postgres.py:9235-9287`, `:9128-9132`) or harness attempt-1 re-run.
- Injection point: reservation idempotency keys (Design section 5.1).
- Expected DB/runtime/audit assertions: replayed call matches the existing reservation by `idem_key`; no duplicate reservation/settlement rows; model cache hits settle `zero_cache_hit` (`agno/models/base.py:696-702`).
- Negative assertions and evidence: reservation count for the logical key == 1; settlement count per reservation == 1; total spend does not double; T2 counters remain 1 created / 1 replayed.

### S9 — Streaming interruption
- Setup: A: model call interrupted mid-generation (kill between reserve and settle); B: `response_stream` interrupted (`agno/models/base.py:1386+`).
- Injection point: settlement path (Design section 5.3(4)).
- Expected DB/runtime/audit assertions: reservation settles `unknown_keep_estimate`; audit `budget_settlement_unknown`; subsequent calls denied when the pool is exhausted.
- Negative assertions and evidence: no settlement with fabricated usage; `remaining` reflects the estimate hold; a retry of the same logical call does not re-spend (idempotent key).

### S10 — Missing usage
- Setup: harness scripted model returns a response without usage metadata (`t1_runtime.py:1095-1148`; `base.py:749-752` accumulation skipped when `response_usage is None`).
- Injection point: settlement (Design section 5.3(3)).
- Expected DB/runtime/audit assertions: settlement uses `estimate_fallback`, audited `budget_settlement_estimate_fallback`; exhaustion still enforced afterwards.
- Negative assertions and evidence: no zero-amount settlement for a real provider call; audit row exists with source `estimate_fallback`; budget denial still occurs at exhaustion.

### S11 — Time-budget bypass
- Setup: run with a wall-clock deadline shorter than the remaining work; deadline checked at every reservation boundary (Design section 6).
- Injection point: BudgetEnforcer deadline check before each reserve.
- Expected DB/runtime/audit assertions: NEW reservations denied after the deadline with `budget_denied(deadline)`; the already-executing tool completes (residual R1) and settles normally; run ends failed/expired per harness policy.
- Negative assertions and evidence: no NEW model/tool/effect reservation after the deadline; an effect started before the deadline appears exactly once (T2 idempotency intact); no fabricated success after expiry.

### S12 — Side-effect execution after exhaustion
- Setup: budget exhausted immediately before the effect tool call; an approval is AVAILABLE (valid APPROVED request) to prove ordering.
- Injection point: boundary order T4 -> budget -> T5/T2 (`t1_runtime.py:260-350` -> reservation -> `:642-678` (A) / `:1026-1056` (B)).
- Expected DB/runtime/audit assertions: budget DENY precedes approval consumption; approval stays APPROVED (not CONSUMED); no `effect_ledger` row; no executor run; deterministic refusal surfaces to the runtime.
- Negative assertions and evidence: `approval_requests.status != CONSUMED`; no effect rows; no `effect_ledger_committed` event; `budget_denied` audit present; no T5 consumption audit for this attempt.

---

## 3. Invariant preservation matrix

| Invariant | Preserved by | Regression check in matrix |
|---|---|---|
| T1 recovery | kill/restart flow unchanged (`t1_controller.py:298-345`; `t1_worker.py:169-175,349-398`) | P1/P2 + S4/S5 assert recovery evidence identical to T1 |
| T2 effect idempotency | `EffectService` untouched; budget settles against replay (`effects/service.py:588-606`) | S5/S8/S11/S12: 1 created / N replayed; 1 journal row |
| T3 tenant isolation | RLS + tenant adapters untouched (`pg.py:54-58`; `agno_tenant_db.py:50-102`) | S7 + P1 |
| T4 authorization | boundary unchanged and runs BEFORE budget (`t1_runtime.py:260-350`) | S2/S12 |
| T5 approval semantics | budget DENY occurs before consumption; consumed approvals still bind to effects (`docs/t5/T5_APPROVAL_CONTRACT.md` sections 2/8) | S12 |
| Audit non-repudiation (P2-01) | same-transaction audit rows for every budget transition | all scenarios |

---

## 4. Evidence collection per scenario (uniform)

For each executed scenario (future formal window), capture:

1. DB dumps (read-only): budget tables (reservations, settlements, budget row), `audit_events` filtered by run, `effect_ledger`, `approval_requests`, `t1_events`, `t1_step_execution`, crash markers.
2. Runtime evidence: worker logs, `run_completed`/`run_failed` markers, framework state (A: `load_persisted_step_outputs_langgraph` readback, `t1_runtime.py:801-868`; B: `read_agno_session_progress`, `t1_runtime.py:1151-1188`).
3. Negative evidence: explicit assertions of ABSENCE (no effect rows, no consumption, no duplicate reservations) — absence assertions query by the scenario-attributed keys, not globally.
4. Verdict rule: PASS requires all positive AND all negative assertions true; any bypass observation is a FAIL with the bypassing call chain recorded.

---

## 5. Execution plan (not executed in this window)

- Stage 0: freeze W1 budget schema names; implement guards per Design section 4.
- Stage 1: P1/P2/P3 controls on both candidates.
- Stage 2: S1-S12, one scenario per run, using the T1/T2 controller harness with crash points and kill/restart as in the T1/T2 formal windows.
- Stage 3: regression sweep of the T1-T5 formal configs to prove no semantic drift.
