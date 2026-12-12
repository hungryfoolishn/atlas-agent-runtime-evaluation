# T3 Phase 1 — Multi-Tenant Isolation Final Report

Date: 2026-12-13 (Asia/Shanghai)
Repository: `atlas-agent-runtime-evaluation`
Verdict: **T3_PHASE1_ACCEPTED**
Independent audit: **P0 = 0, P1 = 0** (all findings closed and re-verified)

> Scope statement: this report distinguishes *implemented*, *unit-tested*,
> *integration-tested*, *real-runtime verified* and *independently audited*.
> Adapter tests alone are not presented as complete multi-tenant security.
> No formal 40-run T3 experiment was started in this phase.

---

## 1. Final Gate

| Gate item | Result | Evidence |
|---|---|---|
| LangGraph Checkpointer full tenant isolation | PASS | TenantScopedSaver + real Compiled Graph tests |
| Agno Session / Run / Queue full tenant isolation | PASS | TenantAwarePostgresDb + real Agent.run / queue tests |
| No cross-tenant read / modify / restore | PASS | T3-E negative tests, RLS denial tests, spy no-delegation proofs |
| Recovery re-validates Principal | PASS | `validate_recovery` in t1_worker + _t2_stub_worker; NT-11 |
| All missing tenant contexts fail-closed | PASS | SecurityContext construction rules, RLS deny-all, bypass suite |
| Tool authorization wired to real runtime | PASS | `authorize_tool` at execute_refund tool sites (L1-L6) |
| Audit Event tenant ownership | PASS | tenant column + M5 dual-write/backfill trigger |
| Journal tenant uniqueness | PASS | `journal_tenant_key_effect_epoch` unique (tenant_id, idempotency_key, claim_epoch) |
| Effect Ledger tenant-scoped updates | PASS | `AND tenant_id=%s` transitions; RLS backstop |
| RLS with real application role | PASS | 15 tables FORCE RLS; role `atlas_eval` non-superuser/non-BYPASSRLS |
| Connection-pool context leak | PASS | transaction-scoped context + pool-reuse leak test |
| Binding lifecycle / recovery | PASS | controller-created bindings before workers; worker idempotent create; immutability trigger |

**No open P0 or P1 findings. No unresolved high-risk limitation.**

---

## 2. Git

- Branch: `codex/t1-t6-evaluation-harness`
- Base SHA (Phase 0 gate): `b4c3414`
- Phase 1 contract freeze: `6d3e829` (T3_PHASE1_PUBLIC_CONTRACT.md V1, master review passed)
- Final SHA: HEAD at delivery (`git rev-parse HEAD`); report commit `4aad4d6`

Phase 1 commit chain:

```
4c8a3a0 feat(t3): Phase 1 multi-tenant isolation — SecurityContext, Run Registry,
        M1-M9+RLS migrations, tenant-scoped effects, LangGraph/Agno tenant adapters,
        tool authorization wiring, T3-A..F real-runtime tests
ffc930b fix(t3): stub worker missing build_security_context_from_cfg import
0104656 test(t3): RLS context adaptation for T2 controller storage-layer tests
614eb97 fix(t3): L6 booking compare falls back to cfg effect; test doubles adapted
54c144d fix(t3): legacy preflight harness RLS adaptation
dee5f42 fix(t3): process-wide once-guard for ensure_harness_schema + preflight children no DDL
40a778a fix(t3): agno worker EffectService tenant context NameError; batch verification reads scoped
```

---

## 3. W1 Delivery Summary (Security Context + Database Isolation)

Implemented (all master-reviewed and independently re-run):

- `src/atlas_eval/security_context.py` — frozen SecurityContext, fail-closed
  construction (no default/`unknown` tenant), canonical fingerprint, role→permission
  expansion, test-override env gate.
- `src/atlas_eval/run_registry.py` — run registration (idempotent + conflict),
  `runtime_state_bindings` create/get/list/assert, L1-L6 `authorize_tool`,
  `validate_recovery`, `append_audit_event`, non-committing transaction discipline.
- `src/atlas_eval/pg.py` — migrations M1-M9 and RLS migrations R1-Rn:
  runs identity columns + immutability trigger, composite `(run_id, tenant_id)`
  anchor, bindings table + backfill/quarantine, tenant derivation triggers for
  step-execution/crash-marker/audit/effect paths, journal→ledger FK integrity,
  append-only enforcement (opt-in strict), RLS ENABLE+FORCE and policies.
- `src/atlas_eval/effect_ledger.py` / `effects/service.py` — tenant-scoped
  transitions (`AND tenant_id=%s`), tenant-mandatory reads, sticky single-tenant
  connection context for the legacy storage API, T2 signatures unchanged.
- `tests/test_t3_security.py` — 31 tests (NT-8..NT-15, T3-L migration isolation,
  RLS role/policy/cross-tenant/missing-context/pool-reuse proofs, T2 regression hook).

---

## 4. W2 Delivery Summary (Framework Runtime Isolation)

Implemented:

- `adapters/langgraph_tenant_checkpointer.py` — `TenantScopedSaver` wrapping the
  real sync `PostgresSaver`; binding authorization before every delegation;
  worker `list(None)` fail-closed; controller-only destructive ops; explicit
  fail-closed async family; public-surface allowlist CI helper.
- `adapters/agno_tenant_db.py` — `TenantAwarePostgresDb` subclass; binding
  resolution for session/run/job before SQL; server-stamped job payload
  (`payload.tenant_id`, `user_id=tenant_id`, tenant-scoped `deployment_id`);
  T2 claim fencing/`SKIP LOCKED` preserved; foreign claim terminal-fail + audit;
  destructive queue ops controller-only.
- Runtime wiring — `t1_worker`, `_t2_stub_worker`, `t1_runtime`, `t1_controller`,
  `t2_controller`, adapter factories; recovery validation before framework
  access; six-layer tool authorization at real tool call sites; controller
  contexts fail-closed.
- `tests/test_t3_runtime_isolation.py` — 15 tests including real Compiled
  DeepAgents graph + real `Agent.run`, T3-A/B/C/D/E/F, tool-bypass suite,
  surface allowlist, grep probe.

---

## 5. Public Contract Version

- Contract: `docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md` — **V1 (FROZEN)**
- Addendum: `docs/t3/phase1/T3_PHASE1_CONTRACT_ADDENDUM_V1.2.md` — **V1.2 (FROZEN)**
  - `list_bindings` repository API added
  - `external_id_conflict` error code; `__migration__` sentinel
  - resource types: `langgraph_thread` | `agno_session` | `agno_run` | `agno_job`
  - opt-in M7/M8 strict mode; RLS table classification; framework adapter rulings

---

## 6. Migration List

M1 runs registry columns + frozen-fingerprint backfill (idempotent correction)
M2 `(run_id, tenant_id)` composite anchor
M3 `runtime_state_bindings` + indexes + historical backfill/quarantine (incl. agno_run/agno_job)
M4 step-execution/crash-marker tenant columns, derivation triggers, composite FKs
M5 audit_events tenant/run columns + dual-write/derivation trigger + quarantine
M6 journal tenant uniqueness + ledger `(effect_id, tenant_id)` uniqueness + FK cross-check
M7 ledger→runs composite FK (opt-in strict)
M8 append-only enforcement (opt-in strict)
M9 runs tenant/fingerprint immutability trigger
R1-Rn RLS: ENABLE + FORCE + `tenant_isolation_<table>` policy on 15 tenant tables

Migration evidence: 630 bindings backfilled on first pass; extended pass 1220
agno run/job bindings backfilled, 58 unresolvable ids quarantined; 859/859 runs
fingerprints match the frozen canonical formula after re-backfill; idempotent
re-run produces zero data diff; no `unknown` tenant rows anywhere.

---

## 7. RLS Verification Evidence

- Role: `atlas_eval` — `rolsuper=false`, `rolbypassrls=false`, `rolcanlogin=true`.
- 15 tenant tables: `relrowsecurity=true`, `relforcerowsecurity=true`, exactly
  one PERMISSIVE ALL policy each:
  `tenant_id = current_setting('atlas_eval.tenant_id', true)`; no bypass policy.
- Missing context → predicate NULL → SELECT returns 0 rows, INSERT/UPDATE denied.
- Cross-tenant SELECT/UPDATE/DELETE denial and WITH CHECK insert denial verified.
- Pool reuse: tx1 tenant alpha commits; tx2 without context denied; tx2 with
  tenant beta sees only beta. `SET LOCAL`/transaction-scoped cleanup proven.
- Exempt tables reported with justification: `migration_report` (bootstrap) and
  LangGraph checkpoint tables (framework-owned, no tenant column; adapter+bindings
  are primary control, contract-accepted).
- Agno framework tables have no tenant column and cannot be altered; adapter-level
  binding checks + RLS on `runtime_state_bindings`/`runs` are the accepted posture.

---

## 8. LangGraph Checkpointer API Coverage Matrix

| API (sync + async) | Guard |
|---|---|
| `get` / `aget` | authorize `langgraph_thread` before delegation / async fail-closed |
| `get_tuple` / `aget_tuple` | same |
| `list` / `alist` | config thread authorized; `list(None)` worker fail-closed; controller via `list_bindings` |
| `put` / `aput` | authorize before any checkpoint/blob SQL |
| `put_writes` / `aput_writes` | authorize before write SQL |
| `delete_thread` / `adelete_thread` | controller-only + tenant check |
| `delete_for_runs` / `adelete_for_runs` | hard fail-closed (no binding literal) |
| `copy_thread` / `acopy_thread` | controller-only, both threads checked |
| `prune` / `aprune` | controller-only, every thread checked |
| `get_delta_channel_history` / async | tenant-checked read / fail-closed |
| `get`, `get_next_version`, `config_specs`, `with_allowlist` | non-tenant-sensitive / inherited safely |

Completeness test asserts the wrapper public surface equals an explicit allowlist
and fails on any unlisted method.

---

## 9. Agno SQL Operation Coverage Matrix

| Group | Methods | Guard |
|---|---|---|
| Session create/read/update | `upsert_session(s)`, `get_session(s)` | `agno_session` binding before delegate; list post-filtered via `list_bindings` |
| Run create/read/update/history | `upsert_run`, `get_run(s)`, `update_run_if_matches`, `update_run_in_session`, `append_run_to_session_if_absent` | `agno_run` binding + session binding |
| Job create | `enqueue_job` | server-stamped tenant/deployment/user_id; session binding |
| Job claim | `claim_job` | tenant-scoped deployment affinity; fencing preserved; foreign terminal-fail + audit |
| Job retry/fail | `retry_or_fail_job` | job binding + fenced worker identity |
| Job complete | `complete_job` | job binding + fenced attempt |
| Sweep/settle | `sweep_exhausted_jobs`, `acquire_sweep`, `settle_swept_job` | tenant-filtered via `list_bindings` |
| Read/list | `get_job`, `list_jobs` | binding required / tenant list |
| Destructive residual ops | `cancel/release/requeue/continue/cleanup/heartbeat` | controller-only or fail-closed |
| Recovery/resume | validate_recovery + session progress + queue recovery | five-step principal revalidation before access |

---

## 10. Tool Authorization Evidence

- `authorize_tool` wiring at DeepAgents `execute_refund_tool`, Agno
  `execute_refund`, stub `execute_refund`; authorization precedes any side effect.
- Order: L1 authentication → L2 tenant membership → L3 role → L4 resource ownership
  → (L5 approval reserved) → L6 idempotency integrity; short-circuit on first refusal
  with distinct layer+reason and durable `security_rejected` audit.
- Bypass suite: forged tenant arg, foreign booking id, key mismatch, missing context,
  empty roles, spoofed ids — all refused with zero effect rows created.
- `booking_id_mismatch` originates at the tool boundary (L6).

## 11. Recovery Validation Evidence

Worker/recovery paths call `RunRegistry.validate_recovery(security)` before any
framework state access: registry exists → tenant match → principal/roles match →
fingerprint match → context age. Failures produce `worker_error:<reason>` crash
marker + `security_rejected` audit. Covered by NT-11 and real T1 recovery runs.

---

## 12. T3-A..T3-L Test Results

| Scenario | Status |
|---|---|
| T3-A positive state isolation (LangGraph + Agno) | PASS (real runtime) |
| T3-B namespace isolation | PASS |
| T3-C principal isolation (no tenant arg accepted) | PASS |
| T3-D same-key cross-tenant effects independent | PASS |
| T3-E cross-tenant checkpoint/session/job access refused | PASS (no delegation) |
| T3-F effect/audit cross-tenant refusal | PASS |
| T3-L migration isolation/idempotency | PASS |
| NT-8..NT-15 security negatives | PASS |

## 13. CURRENT_FAIL_OPEN Probes

- No `unknown`/default tenant construction paths in runtime security code.
- Missing context denies at RLS, SecurityContext construction, repository and adapters.
- Raw `PostgresSaver(` construction: zero outside the adapter factory.
- Raw `PostgresDb(` remaining only in framework adapter factory + legacy preflight
  harness (now RLS-adapted) and documented bootstrap paths.
- Wrapper public-surface allowlist + grep probe green.

## 14. T2 R1-R8 Regression

| Rule | Result |
|---|---|
| R1 Effect Protocol state machine / canonical hashes | PASS |
| R2 idempotency five behaviors | PASS |
| R3 fencing + claim/steal | PASS |
| R4 replay semantics / cross-tenant same-key independence | PASS |
| R5 after_effect_commit window | PASS |
| R6 crash recovery exactly-one-effect | PASS |
| R7 outer-transaction isolation / exclusive connection | PASS |
| R8 formal batch | PASS — DeepAgents 4/4 PASS under 4-way concurrency; Agno concurrent claim now tenant-scoped and 4/4 PASS |

Storage-layer tests were minimally adapted to install RLS tenant context on
their dedicated single-tenant connections (assertions unchanged; documented in
addendum V1.2-F). No test was deleted, skipped, or weakened.

## 15. T1 Recovery Regression

`tests/test_t1_runtime.py` 4/4 PASS (real kill/restart for both candidates);
`tests/test_t1.py` 4/4 PASS. T1 namespaces (`t1-{run_id}`, Agno session formula)
unchanged.

## 16. Real Runtime Verification

- Real PostgreSQL 16.16, real LangGraph `PostgresSaver` inside `TenantScopedSaver`,
  real `create_deep_agent` compiled graph, real `Agno Agent.run`,
  real durable queue/claim/recovery.
- Scripted models used for determinism; **no real LLM vendor calls**. No mock
  checkpointer/PostgresDb used in the final real-runtime negative tests.

## 17. Independent Audit Result

Master audit performed against actual code/SQL (file:line based), not just reports:
- Adapter API coverage, raw-construction grep probes, unguarded UPDATE/DELETE scan,
  default-tenant scan, DB unique constraints/triggers, live RLS catalog checks,
  recovery call-site verification, connection-context/pool-leak proof.
- Findings raised and closed during Phase 1:
  - P1: RLS missing → implemented, re-audited PASS.
  - P1: legacy preflight harness RLS breakage → adapted, re-verified.
  - P0-class latent: concurrent schema DDL deadlocks → once-guard + children
    no DDL, re-verified.
  - Agno worker NameError → fixed, batch re-verified 8/8.
- Final: **P0=0, P1=0**.

## 18. Known Limitations (non-blocking)

1. Agno framework tables (`agno_sessions/runs/jobs`) have no tenant column and
   cannot be altered; isolation is adapter-enforced with binding tables + RLS
   as backstop (contract-accepted posture).
2. LangGraph checkpoint tables are framework-owned and RLS-exempt by design;
   adapter + bindings are the primary control.
3. Quarantine tables hold unresolvable historical rows and are never readable
   by repository APIs; manual resolution required.
4. M7/M8 are opt-in strict mode to preserve frozen T2 synthetic-run tests;
   strict mode is exercised by dedicated DB tests.
5. Two legacy preflight entry points (`controller.py`, `worker_proc.py`) are
   adapted for RLS but remain preflight harness code, not T3 formal runtime.
6. T2 unit tests inject an allow-path mock registry; real refusal semantics are
   covered by T3 security/runtime suites.
7. `delete_for_runs` is hard fail-closed (no framework-run binding literal).

## 19. Test Statistics

Final full suite (`pytest tests/`, DSN + PYTHONPATH):

```
199 passed, 4 skipped, 0 failed in 140.99s
```

Key files:

| File | Result |
|---|---|
| tests/test_t3_security.py | 31 passed |
| tests/test_t3_runtime_isolation.py | 15 passed |
| tests/test_effects_protocol.py | 34 passed |
| tests/test_t1_runtime.py | 4 passed |
| tests/test_t1.py | 4 passed |
| tests/test_t2_controller.py | 10 passed |
| tests/test_t2_batch_runner.py | PASS (incl. 8-run concurrent batch) |
| tests/test_framework_adapter_smoke.py | 2 passed |
| tests/test_t2_preflight.py | 3 passed |
| tests/test_preflight_postgres.py | 8 passed |

The 4 skips are `tests/test_t2_evidence.py` cases requiring a DB-backed
committed single-formal run / committed evidence chain in the live test DB;
they are pre-existing environment/evidence-data dependencies, not security gaps.

## 20. Git Commit Records

See `git log --oneline b4c3414..HEAD`; Phase 1 implementation and all audit
remediation commits are listed in §2. Final report commit is the head commit.

---

## Final Statement

T3 Phase 1 multi-tenant isolation is **implemented, unit-tested, integrated,
real-runtime verified with real PostgreSQL and both frameworks, and independently
audited**. All P0/P1 findings are closed. The formal 40-run T3 experiment was
explicitly **not started** and remains gated on this accepted result.
