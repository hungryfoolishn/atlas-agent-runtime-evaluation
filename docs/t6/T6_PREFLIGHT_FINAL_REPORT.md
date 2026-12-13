# T6 Preflight Final Report

Status: **`T6_PREFLIGHT_ACCEPTED_WITH_LIMITATIONS`**
Result: Phase 1 implementation approved. Formal T6 execution is not approved.
Base SHA: `7434e0024fc43b07a4917aa9a224dbe8bff63dda`
Contract bundle SHA: `fc1516795b9f7c80ad0934eebf3a11fb66c3a998`
Final report commit follows this contract bundle.

## 1. Baseline and integrity

| Item | Result |
|---|---|
| Branch | `codex/t1-t6-evaluation-harness` |
| Required base | `7434e00` |
| Base verification | local HEAD and `origin/codex/t1-t6-evaluation-harness` were in sync at start |
| Initial dirty state | clean |
| T5 reports | present and unchanged |
| Runtime/test code changes | none in this phase |
| Historical evidence changes | none |

Environment: Python 3.11.9, PostgreSQL 16.16, deepagents 0.7.47, langgraph 1.3.1, Agno 3.3.2, psycopg 3.3.10.

## 2. Sub-window deliverables

| Window | Branch | Commit | Deliverables |
|---|---|---|---|
| W1 Budget Protocol / Accounting / Quota | `codex/t6-w1-budget` | `bec667d` | `W1_BUDGET_PROTOCOL_AUDIT.md`, `W1_BUDGET_PROTOCOL_DESIGN.md`, `W1_BUDGET_RISK_REGISTER.md` |
| W2 DeepAgents / Agno Runtime Integration | `codex/t6-w2-runtime` | `90b10e8` | `W2_RUNTIME_BUDGET_INTEGRATION_AUDIT.md`, `W2_RUNTIME_BUDGET_INTEGRATION_DESIGN.md`, `W2_RUNTIME_TEST_MATRIX.md` |

Both windows were documentation-only and reported clean worktrees. Main-window merges:

- `a55dd4a`: T5 P2 → T6 mapping.
- `b889a9f`: merge W1.
- `2f9bf4d`: merge W2.
- `fc15167`: freeze unified T6 contracts.

## 3. Code and database audit result

### Existing capability

- The only budget code found is legacy SQLite `BudgetGuard` / `run_budgets`. It is caller-configured, post-hoc, SQLite-only, lacks audits and is not connected to the Postgres runtime.
- The Postgres schema contains no budget, quota, usage, cost, rate-limit or reconciliation table.
- `RunStatus.BUDGET_EXCEEDED` and `CrashPoint.AFTER_BUDGET_EXCEEDED` are currently dead code.
- Strong reusable primitives exist: T2 claim fencing/transactions, T3 recovery validation and FORCE RLS, T4 authorization layers, T5 versioned approval state machine and audit discipline.

### Read-only database verification

Verified against `atlas_eval_test` as non-superuser/non-`bypassrls` role `atlas_eval`:

- Present tables include `runs`, `effect_ledger`, `approval_requests`, `audit_events`, crash/runtime/effect tables and quarantine tables.
- No `budget`, `quota` or `usage` table exists.
- `runs`, `effect_ledger` and `approval_requests` all have `relrowsecurity=true` and `relforcerowsecurity=true`.
- `approval_requests` currently has only the existing `BEFORE UPDATE` lifecycle trigger, consistent with T5 P2-02.
- Database version: PostgreSQL 16.16.

## 4. Cross-window consistency check

| Topic | W1 | W2 | Unified decision |
|---|---|---|---|
| Enforcement layer | server L7 after T4 | server L7 after T4 and before T5/T2 | accepted; order is T4 → budget → approval/effect |
| State machine | `RESERVED / COMMITTED / RELEASED / UNKNOWN` | same states plus settlement outcomes | accepted; `UNKNOWN` is verifier-gated, never a generic retry state |
| Reservation key | `(tenant_id, idempotency_key)` | `(budget_id, kind, idempotency_key)` shorthand | accepted; canonical DB uniqueness is `(tenant_id, idempotency_key)`, and the key embeds budget/dimension |
| Recovery inheritance | controller-created run scope | run-scoped context, not job-scoped | accepted |
| Audit | same-transaction audit rows | same-transaction audit rows | accepted; audit failure rolls back mutation |
| Tenant isolation | RLS + composite run identity | RLS + tenant adapters | accepted |
| T5 approval | DENY before approval consumption | DENY before approval consumption | accepted |

No unresolved interface, transaction, recovery or tenant-isolation conflict was found.

## 5. Answers to the preflight gate questions

1. **Does a budget implementation exist?** No usable Postgres implementation exists; only legacy SQLite primitives.
2. **Reusable components?** Yes: RunRegistry, SecurityContext, RLS, T2 fencing/transaction patterns, T4 authorization and T5 versioned state/audit patterns.
3. **Can both runtimes integrate?** Yes. DeepAgents uses `wrap_model_call`/`wrap_tool_call`; Agno uses a harness model wrapper plus `tool_hooks`.
4. **Un-interceptable model paths?** The current harness paths are guardable. Future/production risk remains for unregistered direct invocation, Agno fallback if unwrapped, DeepAgents sub-agents if not guarded, and HITL/team continuations.
5. **Can token be truly metered?** The protocol can settle provider usage, but current scripted harness models emit no usage. Without adapter instrumentation, token must be reported as approximate.
6. **Is cost traceable?** Schema/version design supports traceability, but no real price catalog or provider cost meter exists. Real-cost PASS is not available now.
7. **Is atomic reservation possible?** Yes, using PostgreSQL row locking, conditional headroom updates, unique idempotency and audit-coupled transactions.
8. **Does recovery inherit budget?** Yes by design: budget is bound to `(tenant_id, run_id)`; attempts/jobs never reset it.
9. **Reset/double-count vulnerabilities?** The design closes known replay/retry/restart paths. Residual risk remains for already-running tools at deadline, future sub-agents/HITL and missing usage.
10. **Are T5 P2s handled?** Yes, mapped in `docs/t6/T5_P2_TO_T6_MAPPING.md`; T6 must avoid the same audit, insert-hardening and broad-handle defects.
11. **T1-T5 protection?** Frozen services are unchanged in this phase; the test matrix preserves recovery/idempotency/isolation/authorization/approval ordering and requires regression.
12. **Formal repeatability/evidence?** The test matrix defines evidence and manifest rules, but no formal batch was run. Formal reproducibility remains to be proven after Phase 1.

## 6. Risk status

- **P0:** none.
- **P1:** implementation gates include absent budget enforcement, caller-supplied legacy limits, Agno model seam, DeepAgents sub-agent guard, missing provider usage, absent price catalog, recovery binding, concurrency and streaming/UNKNOWN handling.
- **P2:** audit coupling, terminal-state hardening, typed handles, deadline cancellation limits, HITL/team future paths, cache hits, stub-worker evidence, RLS migration, contention and run-status amendment.

Full details: `docs/t6/T6_RISK_REGISTER.md`.

## 7. Final gate

**`T6_PREFLIGHT_ACCEPTED_WITH_LIMITATIONS`.**

Reason: the design is implementable and preserves T1-T5 invariants, but token/cost are not truly metered today, sub-agent/HITL integration is incomplete, no formal T6 evidence exists, and T5 P2s remain open as disclosed design carryovers.

## 8. Phase authorization

**Approved:** T6 Phase 1 Implementation, in the order specified by `T6_RISK_REGISTER.md`.

**Not approved:** T6 formal batch execution, historical evidence modification, or any runtime change outside the frozen contract.

Next action waits for explicit user confirmation before starting Phase 1.
