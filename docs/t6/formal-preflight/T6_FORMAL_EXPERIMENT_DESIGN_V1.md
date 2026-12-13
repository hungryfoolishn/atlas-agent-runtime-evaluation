# T6 Formal Experiment Design V1 — Formal Preflight W4

Status: **DESIGN ONLY — FORMAL EXECUTION NOT AUTHORIZED.** This document designs the future T6 formal experiment. It does not report any executed result and does not authorize execution.
- Base SHA: `b486826` (`codex/t6-formal-preflight-w4-experiment-design`)
- Design date: 2026-12-14 (Asia/Shanghai)
- Frozen inputs: `docs/t6/T6_BUDGET_PROTOCOL_V1.md`, `docs/t6/T6_RUNTIME_INTEGRATION_CONTRACT_V1.md`, `docs/t6/T6_BUDGET_STATE_MACHINE.md`, `docs/t6/T6_BUDGET_TEST_MATRIX.md`, `docs/t6/formal-preflight/BASELINE.md`
- Companion deliverable: `docs/t6/formal-preflight/T6_FORMAL_EXPERIMENT_TEST_MATRIX_V1.md` (scenario-level G1–G20 matrix)
- Design grounding evidence: `docs/t6/formal-preflight/evidence/design_grounding.md`

## 1. Purpose and scope

The T6 Phase 1 implementation (W1 Budget Core, W2 DeepAgents, W3 Agno, W4 Integration) is complete and covered by targeted tests. This design defines how the **future formal experiment** will prove, at PostgreSQL evidence grade, that budget admission, metering, settlement, recovery and isolation hold for **both runtimes** across scenario groups G1–G20.

In scope:

- Experiment architecture, scenario structure, failure injection points, expected evidence, PASS/FAIL semantics.
- Fairness rules across DeepAgents (Candidate A) and Agno (Candidate B).
- Measurement confidence separation for `PROVIDER_REPORTED`, `ESTIMATED`, `UNKNOWN` and `Cost`.
- Sample-size rationale and statistical interpretation.

Out of scope / prohibited:

- Running the formal experiment (requires a separately frozen formal config and explicit authorization).
- Modifying runtime code, database schema or frozen contracts.
- Reusing the preflight stub worker (`src/atlas_eval/_t2_stub_worker.py`) as runtime evidence.

## 2. Runtimes under test and environment freeze

| Item | Freeze requirement |
|---|---|
| Runtime A | DeepAgents + LangGraph, guarded via `BudgetGuardMiddleware` (`wrap_model_call` / `wrap_tool_call` + async symmetric variants) in `src/atlas_eval/budget_integration.py` |
| Runtime B | Agno 3.3.2, guarded via `BudgetGuardedModel` + `budget_tool_hook` + `AgnoBudgetRecovery` in `src/atlas_eval/agno_budget.py` |
| Shared authority | `BudgetService` / `budget.py` + PostgreSQL 16 schema (`budget_policies`, `budget_state`, `budget_reservations`, `budget_usage_records`, audit events) with FORCE RLS |
| Worker path | All runtime scenarios must execute through `src/atlas_eval/t1_worker.py` (real worker path). The preflight stub worker is inadmissible. |
| Models | Scripted deterministic models (as in `tests/test_t6_agno_budget.py::_ScriptedModel` and DeepAgents equivalents). No live provider in the formal batch. |
| Identity | Server-issued `SecurityContext` / `RunRegistry`; budget context resolved strictly by `(tenant_id, run_id)` from PostgreSQL, never reconstructed from serialized config. |
| Versions | Python 3.11.x, PostgreSQL 16.x, deepagents 0.7.x, langgraph 1.3.x, Agno 3.3.x, psycopg 3.3.x — recorded in the formal config; patch drift requires re-baselining. |

## 3. Capability ownership (frozen)

Per `T6_RUNTIME_INTEGRATION_CONTRACT_V1.md` §1:

| Capability | DeepAgents (A) | Agno (B) | Harness / T6 | Database |
|---|---|---|---|---|
| Model seam | `wrap_model_call` middleware | `BudgetGuardedModel` wrapper (primary + every fallback) | `ModelCallGuard` | — |
| Tool seam | `wrap_tool_call` middleware | `tool_hooks` (`budget_tool_hook`) | `ToolCallGuard` | — |
| Checkpoint/replay | LangGraph checkpoint / `graph.invoke(None)` | Agno session/run persistence | worker re-resolves budget | budget tables |
| Durable queue | not native | Agno queue, claim fencing, attempt counter | harness recovery job | budget tables |
| Tenant identity | harness context | `TenantAwarePostgresDb` | `SecurityContext` + `RunRegistry` | RLS |
| Budget state machine | harness guards | harness guards | `BudgetEnforcer`/`BudgetService` | PostgreSQL |

Boundary rule: no budget limit, remaining value, policy version or reservation handle may be read from model output, tool args, job payload or evidence config; budget-shaped caller input is ignored and audited per contract (`budget_param_ignored`). The formal experiment verifies this by construction and by adversarial scenarios (G19).

## 4. Injection-point inventory

Every scenario injects failure at exactly one frozen seam. Injection mechanisms are design-only today; the formal config must name the concrete mechanism per scenario (scripted model exception, kill signal, induced DB failure, policy limit, adversarial input).

| Seam | Location | Mechanism classes | Groups |
|---|---|---|---|
| Server policy | `budget_policies` / `BudgetContext` | limit/deadline/concurrency/retry configuration | G2, G3, G5, G7, G14 |
| Model pre-dispatch | guard reservation path (`reserve` before provider) | budget deny, missing context, missing principal | G2, G3, G5, G7, G19 |
| Model post-dispatch | guard settle path (`settle`, `_extract_total_tokens`, stream completion) | missing usage, stream interruption, provider exception | G1, G5, G6, G9, G13, G16, G20 |
| Tool pre-dispatch | `wrap_tool_call` / `budget_tool_hook` before `next_func` | budget deny, forged args | G7, G8, G17, G19 |
| Tool post-dispatch | tool settle path | crash after execute before settle | G8, G9, G17 |
| Usage reporting | `BudgetService.report_usage` / settlement transaction | duplicate/conflicting usage, audit insert failure, connection drop | G11, G12, G18 |
| State machine | DB triggers / `settle` / `release` / `mark_unknown` / `reconcile` / `sweep_unknown` | illegal transitions, forged handles | G14, G18, G19 |
| Process | worker kill between dispatch and settle | SIGKILL / abnormal exit after reservation | G9, G10, G16 |
| Isolation | RLS + tenant-scoped ledgers | cross-tenant access attempts | G15 |
| Concurrency | reservation transaction (lock order run → tenant, `lock_timeout`) | simultaneous reservations | G4, G17 |
## 5. Measurement confidence separation

Formal claims must be graded by measurement confidence. Every usage-bearing assertion in the matrix carries exactly one of these labels.

### 5.1 PROVIDER_REPORTED (high confidence)

- Definition: token/call consumption extracted from provider usage metadata actually returned by the scripted model (`usage_metadata.total_tokens` or `input_tokens + output_tokens`; extraction path `_extract_total_tokens`).
- Settlement: `measurement_source=provider_report`, `approximate=false`.
- Verifiable exactly: settled amount equals reported amount; reservation transitions to `COMMITTED`; ledger arithmetic is exact.
- Gate weight: full PASS credit for metering accuracy claims.
- Limit: still a scripted provider; "provider-reported" means the scripted model emitted a structured usage payload, not a live vendor response.

### 5.2 ESTIMATED (medium confidence)

- Definition: consumption settled from the server policy estimate because the provider reported nothing (`estimate_fallback`, `approximate=true`, never zero) or because a conservative sweep committed an UNKNOWN hold at estimate (`sweep_keep_estimate`, approximate).
- Verifiable exactly: the *accounting* (reserve → settle → ledger delta → denial behavior) is exact; the *amount* is approximate by design.
- Gate weight: full PASS credit for admission/settlement/denial behavior; token-amount claims must be labeled `APPROXIMATE`.
- Formal gate rule (frozen): missing provider usage or absent cost catalog is a limitation, not a PASS for real-provider accuracy.

### 5.3 UNKNOWN (no consumption confidence)

- Definition: outcome unobservable after dispatch (crash, lost response, interrupted stream). Hold stays frozen in `UNKNOWN`; not terminal; cannot silently refund or retry.
- Verifiable invariants: hold remains counted against headroom; subsequent reservations denied while exhausted; only verifier/sweep transitions occur (`UNKNOWN→COMMITTED` conservative, `UNKNOWN→RELEASED` with proof of non-execution); audit rows exist per transition.
- Gate weight: PASS credit applies to state-machine and denial behavior only. No claim about actual consumption.

### 5.4 Cost (design-supported, APPROXIMATE in this phase)

- Definition: `cost` dimension settled as usage × frozen `price_version` from the frozen catalog.
- Current reality: no real price catalog or real provider meter exists (contract §8.4). Formal scenarios may exercise the cost *mechanics* (reservation requires frozen `price_version`; settlement math; exhaustion `COST_BUDGET_EXHAUSTED`) with a controlled synthetic catalog and controlled usage source.
- Gate weight: PASS credit for mechanics; all cost *values* are labeled `SYNTHETIC / APPROXIMATE`. No real-dollar claim is permitted.

## 6. Fairness across runtimes

1. **Shared authority.** Both runtimes call the same `BudgetService` against the same PostgreSQL schema, policies and RLS. All ledger-level assertions are identical for A and B.
2. **Same worker path.** Both run through `src/atlas_eval/t1_worker.py`; no framework-specific stub shortcuts.
3. **Same policy set.** One frozen default policy set per scenario family; limits differ only when a scenario's premise requires it (e.g., exhaustion thresholds), and then identically for both runtimes.
4. **Same scripted models.** Deterministic scripted models with identical behavior classes (usage-bearing, usage-less, failing, streaming, cache-hit) are used for both runtimes.
5. **Seam placement is the only intended difference.** A injects guards as graph middleware; B wraps the model instance and tool hooks. Fairness requires that the *same logical operation* produces the *same ledger semantics* — not the same framework events.
6. **Runtime-specific capabilities are mapped, not dropped.** Agno-native fallback (G6), Agno queue retry (G5, G10), DeepAgents sub-agent middleware completeness (G1/G17 preconditions) are exercised where the runtime owns the capability; the companion matrix states per group which sub-cases apply to which runtime, and any unsupported sub-case is recorded `UNSUPPORTED`/`APPROXIMATE` rather than silently skipped.
7. **Symmetric async coverage.** Both runtimes' async seams (`awrap_model_call` / `ainvoke_stream`) must appear in at least one positive-control run per scenario family, mirroring the sync path.
8. **Mixed-runtime contention.** G4/G17 include at least one mixed DeepAgents+Agno contention configuration to prove the shared tenant ledger, not just per-runtime behavior.

## 7. Statistical interpretation

The formal experiment is an **invariant conformance test**, not a performance benchmark or an A/B comparison.

- Each scenario execution is binary: PASS or FAIL against the frozen assertions. A FAIL is a defect finding, not a statistical event to be averaged.
- Deterministic scenarios (G1–G3, G5–G8, G11–G15, G18–G20): every repetition must pass. A single FAIL fails the group. Repetition exists to catch environment flakiness and setup-order sensitivity, not to estimate rates.
- Race/timing-sensitive scenarios (G4, G9, G10, G16, G17): repetition has real detection power. If the underlying defect fires with per-run probability `p`, `n` repetitions detect it with probability `1 − (1−p)^n`. The recommended counts below give ≥88% detection at `p = 0.10` and are the minimum; higher `n` is permitted but must be frozen in the formal config.
- Latency/duration measurements (e.g., reservation transaction time under contention) are recorded **descriptively** (median/p95) and never gate PASS/FAIL. Budget deadline behavior is tested functionally via the server deadline, not by wall-clock tuning.
- Aggregation rule: group PASS requires (a) all repetitions PASS, (b) all positive assertions and all negative assertions observed in the required evidence, and (c) no unexplained evidence gaps. Any `UNKNOWN`-classified evidence gap is reported, not smoothed over.

## 8. Sample-size rationale

| Group class | Groups | Recommended repeats per runtime | Rationale |
|---|---|---|---|
| Positive control | G1 | 5 | Confirms the metering pipeline end-to-end incl. async seam; small n sufficient because deterministic. |
| Deterministic deny / state machine | G2, G3, G7, G13, G18, G19, G20 | 3 | Fully deterministic; repetition guards setup-order flakiness only. |
| Retry / fallback / ordering | G5, G6, G8, G11, G12, G14, G15 | 5 | Slightly timing-sensitive (settle-then-retry, reconcile, sweep); moderate repetition. |
| Race-sensitive concurrency | G4, G17 | 20 minimum, 30 preferred | Detection: `1−0.9^20 ≈ 88%` at p=0.10; `1−0.9^30 ≈ 96%`. Also covers mixed-runtime contention. |
| Crash / recovery / streaming | G9, G10, G16 | 10 | Kill-timing sensitivity; `1−(1−p)^10 ≥ 65%` at p=0.10 per configuration; combined with two injection timings (pre-settle, mid-stream) coverage is materially higher. |

Recommended formal scale: approximately **131 scenario executions per runtime** (≈262 total) plus one ample-budget baseline per runtime, one full T1–T5 regression sweep per runtime and positive controls P1–P3 from `T6_BUDGET_TEST_MATRIX.md`. The exact batch is frozen only in the formal config; these numbers are design recommendations, not execution authorization.

## 9. Gate rule

A formal T6 gate may be accepted only when all of the following hold (frozen in `T6_BUDGET_TEST_MATRIX.md` §6):

1. Positive controls and the T1–T5 regression sweep pass first; negative scenarios are meaningful only after that.
2. Every group G1–G20 passes for **both** runtimes, except sub-cases explicitly recorded `UNSUPPORTED`/`APPROXIMATE` in the frozen formal config with a frozen reason.
3. All claimed dimensions are implemented; unimplemented dimensions are reported as limitations, not PASS.
4. Every budget mutation has a same-transaction audit row; every denial produced no effect, no approval consumption and no business execution.
5. Evidence manifest is complete (SHA-256 over raw artifacts, scenario-attributed negative assertions).

## 10. Evidence requirements

Per execution:

- PostgreSQL evidence: budget policy/state rows before and after, reservations with status transitions, usage records with `measurement_source`/`approximate`, audit events (`budget_reserved`, `budget_denied`, `budget_settled`, `budget_released`, `budget_reconciled`, `budget_swept`, `budget_context_rejected`), effect ledger, simulated journal, approval requests, crash markers, run/step tables.
- Runtime evidence: worker logs, framework events, model/tool/effect events, final run marker.
- Negative evidence: queried by scenario-attributed keys (run id, tenant, budget id, reservation id, operation id) asserting absence — global totals are insufficient.
- Manifest: SHA-256 over all raw evidence files (self-hash excluded), stored locally; raw artifacts are not committed as Git evidence.

## 11. Limitations

1. Scripted models: token values are only as real as the scripted usage payload; no live provider in the formal batch.
2. No real price catalog: cost claims are mechanics-only (`SYNTHETIC / APPROXIMATE`).
3. DeepAgents sub-agents bypass parent middleware unless every sub-agent spec is built with guarded middleware; the builder-completeness precondition is part of G1/G17 and must be verified, not assumed.
4. Agno HITL `continue_run` and team/multi-agent paths are outside the harness scenarios; if adopted later they need separate design.
5. UNKNOWN reconciliation for crash scenarios depends on verifier/sweep evidence quality; inconclusive outcomes legitimately remain `UNKNOWN`.
6. Single-host concurrency: G4/G17 contention is bounded by local Postgres lock behavior; distributed contention is out of scope.
7. The `budget_param_ignored` audit event is required by the frozen contract; the formal config must verify Phase 1 emits it for adversarial budget-shaped input (G19) — absence is reported as a gap, never silently treated as PASS.

## 12. Traceability

- Scenario-level definitions: `T6_FORMAL_EXPERIMENT_TEST_MATRIX_V1.md` (G1–G20).
- Code-seam and targeted-test grounding per group: `evidence/design_grounding.md`.
- Contract authority: `T6_BUDGET_PROTOCOL_V1.md` (§4–§8), `T6_RUNTIME_INTEGRATION_CONTRACT_V1.md` (§1–§9), `T6_BUDGET_STATE_MACHINE.md` (§1–§5).
