# T6 Formal Preflight — Independent Gate Audit (INDEPENDENT_GATE_AUDIT)

- **Audit ID:** T6FP-GATE (final independent gate review, not a fifth window audit)
- **Date:** 2026-12-14 (Asia/Shanghai)
- **Worktree:** `D:\all\pythoncode\atlas-agent-runtime-evaluation-t6-formal-preflight`
- **Branch / HEAD reviewed:** `codex/t6-formal-preflight` @ `e3d6da4` (merge: T6 formal preflight W4 experiment design), i.e. before any main-window final docs.
- **Deliverable scope:** this document + `evidence/INDEPENDENT_GATE_AUDIT_evidence.json`. Runtime code, existing tests and existing audit reports were **not modified**. No formal experiment and no full regression were run.
- **Machine-readable evidence:** `docs/t6/formal-preflight/evidence/INDEPENDENT_GATE_AUDIT_evidence.json`

## 1. Method

1. Read the four audit/report inputs: `W1_BUDGET_CORE_INDEPENDENT_AUDIT.md`, `W2_DEEPAGENTS_INDEPENDENT_AUDIT.md`, `W3_AGNO_AND_METERING_INDEPENDENT_AUDIT.md`, `T6_FORMAL_EXPERIMENT_DESIGN_V1.md` (+ `T6_FORMAL_EXPERIMENT_TEST_MATRIX_V1.md`), plus the consolidated `T6_FINDINGS_REGISTER.md`, `INTEGRATION_REVIEW.md`, the frozen `T6_RUNTIME_INTEGRATION_CONTRACT_V1.md` (§5 tool ordering, §7 replay/recovery, §8 limits), and the relevant source at HEAD (`budget_integration.py`, `agno_budget.py`, `budget.py`, `budget_schema.py`, `pg.py`, `t1_worker.py`).
2. Confirmed via `git log`/`git diff b486826..HEAD -- src/` that **no runtime code changed** between the preflight baseline and HEAD; all audit findings therefore still apply to the code at HEAD.
3. Ran targeted, real-PostgreSQL spot checks (commands in §2) and re-verified the three P1 findings against source and reproducing tests.
4. Assessed three W4 formal-experiment scenario definitions for actual executability against the current code.

Environment for every run:
`ATLAS_EVAL_PG_DSN=postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test`, `PYTHONPATH=<worktree>\src`, pytest = `D:\all\pythoncode\atlas-agent-runtime-evaluation\.venv\Scripts\pytest.exe`, Python 3.11.9, pytest 8.4.2.

## 2. Exact tests run (16 tests, 16 passed, 0 failed)

| # | Scope | Test (node id) | Result |
|---|---|---|---|
| 1 | W1 atomicity (concurrent admission invariant) | `tests/test_t6_budget_core.py::test_atomic_concurrent_reservation_never_overruns` | PASS |
| 2 | W1 atomicity (audit failure rollback) | `tests/test_t6_budget_core.py::test_audit_failure_rolls_back_state_mutation` | PASS |
| 3 | W1 tenant isolation (FORCE RLS) | `tests/test_t6_budget_core.py::test_budget_tables_are_force_rls` | PASS |
| 4 | W1 tenant isolation (service deny) | `tests/test_t6_budget_core.py::test_cross_tenant_access_denied` | PASS |
| 5 | W1 tenant isolation (runtime-level RLS) | `tests/test_t6_phase1_integration.py::test_cross_tenant_isolation_under_rls` | PASS |
| 6 | W1/W3 UNKNOWN handling (reconcile + sweep) | `tests/test_t6_budget_core.py::test_unknown_reconciliation_paths` | PASS |
| 7 | W2 sub-agent coverage (builder completeness) | `tests/test_t6_deepagents_budget.py::test_builder_completeness_subagent_middleware` | PASS |
| 8 | W2 tool side-effect pre-interception (refusal before execution) | `tests/test_t6_deepagents_budget.py::test_tool_budget_exhaustion_returns_structured_refusal_never_executes` | PASS |
| 9 | W2 tool side-effect pre-interception (approval/effect untouched) | `tests/test_t6_phase1_integration.py::test_side_effect_denied_after_exhaustion_deepagents` | PASS |
| 10 | W2-001 contrast (Agno T4-before-T6 ordering works) | `tests/test_t6_agno_budget.py::test_tool_call_guard_reserves_settles_and_orders_t4_before_budget` | PASS |
| 11 | W2-001 contrast (Agno effect path) | `tests/test_t6_phase1_integration.py::test_side_effect_denied_after_exhaustion_agno` | PASS |
| 12 | W2-002 reproduction (identical-message invocation replays committed reservation) | `tests/audit_t6_w2_deepagents_probes.py::test_audit_distinct_invocation_identical_messages_reuses_reservation` | PASS |
| 13 | W3 Agno fallback (fallback wrapped/metered, primary UNKNOWN) | `tests/test_t6_agno_budget.py::test_fallback_models_are_wrapped_metered_and_primary_unknown` | PASS |
| 14 | W3-001 reproduction (same-count distinct invocation undercounts) | `tests/audit_t6_w3_identity_usage_edges.py::test_audit_same_count_identical_usage_silent_replay_undercounts` | PASS |
| 15 | W3-004 reproduction (streaming usage settled 2x) | `tests/audit_t6_w3_streaming.py::test_audit_sync_stream_usage_delta_double_counts` | PASS |
| 16 | W4 G16 executability probe (interrupted stream → UNKNOWN keep-estimate, never zero) | `tests/audit_t6_w3_streaming.py::test_audit_sync_stream_interrupted_keeps_unknown_never_zero` | PASS |

Note: rows 12/14/15 are audit-only probe tests that **pass while asserting the defect exists** — i.e., the P1/P2 defects reproduce at HEAD.

## 3. Agreement / disagreement with the four audit inputs

| Input | Verdict reviewed | Independent result |
|---|---|---|
| W1 Budget Core audit | Core sound; P1-001/002 P2 non-blocking (concurrency-count race, per-tool policy PK); tenant isolation verified | **Agree.** Atomicity, FORCE RLS, cross-tenant deny and UNKNOWN reconciliation all re-confirmed by direct tests. No new W1-scope defect found. |
| W2 DeepAgents audit | Coverage/exhaustion/replay/isolation verified; T6FP-W2-001 (no T4 before budget) HIGH/blocking; W2-002 identical-message replay undercount | **Agree.** Sub-agent middleware completeness and pre-execution tool refusal re-confirmed. `wrap_tool_call`/`awrap_tool_call` (`budget_integration.py:613-648`, `650+`) reserve before `handler(request)`; `grep authorize src/atlas_eval/budget_integration.py` → **0 hits**; `BudgetGuardMiddleware.__init__` has no `authorize` parameter, while Agno's hook does (`agno_budget.py:803-832`). W2-002 reproduces via the audit probe. |
| W3 Agno/Metering audit | Fallback wrap verified; T6FP-W3-001 (message-count step identity) HIGH/blocking; T6FP-W3-004 (streaming double count) HIGH/blocking | **Agree.** `_step_identity` = `step-<len(messages)>` (`agno_budget.py:73-81`), `_call_identity` = `(run_id, message count)` (`:636-645`), idempotency keys derive from it (`:293-318`); `response_stream` sums `_event_usage` over **all** events (`:705-734`, async `:763-792`). Both reproduce deterministically (rows 14/15). Fallback wrapping re-confirmed (row 13). |
| W4 Formal experiment design (design-only) | G1–G20 scenario matrix; assumes code paths can support all groups | **Partially disagree (with the design's executability, not its structure).** See §4: at least G8-DA, G16-AG and G20-AG cannot PASS as written against current code. This matches the integration review's caveat ("affected groups are blocked until P1/P2 findings are fixed"). |

No disagreement found with any factual finding in the four inputs. The consolidated register (`T6_FINDINGS_REGISTER.md`) and integration review are consistent with the source and tests.

## 4. W4 formal scenario executability spot check (3 scenarios)

| Scenario | Verdict against current code | Evidence |
|---|---|---|
| **G8-DA** — tool side effect + exhaustion, ordering boundary T4 → T6 → T5/T2 | **NOT EXECUTABLE as specified.** The PASS criterion "frozen ordering respected" cannot be demonstrated for Candidate A: the DeepAgents tool seam has no T4 hook and reserves budget before invoking the tool handler, so budget denies occur **before** any authorization by construction. | `budget_integration.py:613-648` (reserve → `handler(request)`); no `authorize` symbol in the file; contract §5 requires T4 first. Agno contrast passes (rows 10-11). |
| **G16-AG** — streaming failure + streaming control | **Mechanically executable, PASS criteria unachievable.** The interruption path is correct (UNKNOWN `unknown_keep_estimate`, never zero — row 16 passes), but the control call's "exact reported usage / `provider_report`" criterion is impossible for usage-bearing providers: streamed usage is settled at **2x** as exact `provider_report` (row 15). | `agno_budget.py:705-734` (sums `_event_usage` across all events); `tests/audit_t6_w3_streaming.py::test_audit_sync_stream_usage_delta_double_counts`. |
| **G20-AG** — same-count distinct invocation (four distinct reservations) | **Mechanically executable, FAILS as designed.** Step identity is message count only, so two distinct same-count invocations under one `(tenant_id, run_id)` merge into one reservation: identical usage → silent replay undercount (row 14); differing usage → `budget_usage_conflict` after the provider call. The expected "no dedup by amount or count" outcome cannot be met. | `agno_budget.py:73-81, 636-645, 293-318`; `tests/audit_t6_w3_identity_usage_edges.py::test_audit_same_count_identical_usage_silent_replay_undercounts`. |

Corollary: G16-DA (streaming) inherits the same double-count exposure via the DeepAgents metering path only where usage metadata exists; and G20-DA's identical-message replay defect (T6FP-W2-002) also collides with the "same logical key must reuse / distinct calls must not merge" dual assertion whenever message content is identical.

## 5. P1 findings — are they real, and do they block formal authorization?

| Finding | Real? | Verified how | Blocks formal authorization? |
|---|---|---|---|
| **T6FP-W2-001** — DeepAgents tool path lacks T4 authorization before the T6 budget seam | **Yes** | Source: `budget_integration.py:613-648` reserves before `handler(request)`; no `authorize` hook anywhere in the file; `BudgetGuardMiddleware.__init__` has no authorize parameter. Contract §5 (frozen) requires T4 → T6 → T5/T2 for effect-class tools; only Agno implements the order (`agno_budget.py:803-832`, test row 10). | **Yes.** The W4 matrix requires the frozen ordering for G8-DA (and Candidate A ordering claims generally); the order cannot be demonstrated or fixed by experiment configuration. |
| **T6FP-W3-001** — Agno `_step_identity` is message count only; distinct same-count invocations conflate with replay | **Yes** | Source lines above; deterministically reproduced on real Agno + real PG (row 14): second real provider call executes but consumes zero budget (identical usage) or fails `budget_usage_conflict` (different usage). | **Yes.** It breaks per-call metering/accounting evidence integrity (model_call counts and token usage) for ordinary — not just adversarial — scenario traffic, including the W4 G20 group and any group asserting per-call reservations. |
| **T6FP-W3-004** — streaming usage double-counted 2x in sync/async/structured paths | **Yes** | Source: `_event_usage` summed over every event and settled as the total (`agno_budget.py:705-734, 763-792`); reproduced (row 15): provider 40 tokens → settled 80 as exact `provider_report`, `approximate=false`. | **Yes.** Any streaming scenario (W4 G16 and any streaming portion of other groups) would produce invalid, systematically wrong metering evidence marked as exact. |

All three are **real and unresolved at HEAD** (`git diff b486826..HEAD -- src/` is empty). Because the W4 design's scenario set G1–G20 explicitly includes the affected capabilities (Candidate A ordering, streaming metering, same-count invocation identity), these findings are not isolatable to optional sub-claims: formal authorization of the batch as designed would generate evidence that is provably wrong or unobtainable for required groups. None of them can be waived by experiment configuration; each requires a code change plus regression/frozen-suite promotion.

## 6. Gate decision

**`T6_FORMAL_EXPERIMENT_PREFLIGHT_REJECTED`**

Rationale:

1. Three unresolved, independently re-verified P1 findings (T6FP-W2-001, T6FP-W3-001, T6FP-W3-004) directly invalidate required W4 scenario groups (G8-DA, G16-AG, G20-AG) and general per-call/streaming metering evidence.
2. `ACCEPTED` is impossible: required frozen-contract ordering (§5) is violated on Candidate A and streaming measurement is factually wrong.
3. `ACCEPTED_WITH_LIMITATIONS` is not appropriate: a limitations note can re-scope *claims*, but it cannot make the designed G8/G16/G20 groups executable or their evidence valid, and the metering-identity defect corrupts evidence outside the explicitly "streaming/identity" groups. Fixing or formally re-scoping the design (with a new frozen config) is a required precondition, not a residual caveat.
4. This matches the consolidated findings register ("Gate consequence: unresolved P1 findings require REJECTED") and the integration review ("no formal-preflight acceptance"), both of which I independently confirm.

Unblocking path (for the main window; no code changed by this audit): fix W2-001 (add T4 hook before reservation on the DeepAgents tool seam), W3-001 (invocation-stable step identity, replay-token driven), W3-004 (single usage authority per stream iteration); then promote streaming + identity regressions into the frozen suites and resolve/waive the P2 findings before re-running this gate.

## 7. Limitations of this audit

- Targeted sampling only (16 tests); the four audits' full suites were not re-run and no full regression or formal batch was executed.
- W4 scenario executability was assessed for 3 representative scenarios (G8-DA, G16-AG, G20-AG); other groups were assessed only via their dependence on the re-verified findings.
- Source line numbers refer to HEAD `e3d6da4` and may shift after remediation.
