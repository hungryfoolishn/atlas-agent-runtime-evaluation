# T3 Formal Coverage Matrix

Batch: `t3formal-20261213-a3` · Baseline: `21e711ab...`

| Scenario | Objective | Formal operation / runtime path | Phase 1 coverage | Formal coverage | Evidence | Status |
|---|---|---|---|---|---|---|
| T3-A | Runtime state no cross-talk | Two tenants execute real compiled graph / Agent.run; concurrent variant; compare state/session snapshots and effect rows | test_t3_a_* real runtime | DeepAgents ×2, Agno ×2 | result/db/state snapshots | planned |
| T3-B | Thread/session namespace no collision | Derived ids; alpha probes beta thread/session; list filtering; binding uniqueness | namespace/binding tests | DeepAgents ×2, Agno ×2 | bindings + refusal records | planned |
| T3-C | Principal no cross-talk | Forged tenant tool arg; 4-point tenant equality (principal, payload, ledger, audit); fingerprint distinct | tool bypass suite | DeepAgents ×2, Agno ×2 | tool events + ledger + audit | planned |
| T3-D | Same key cross-tenant independence | Barrier-aligned concurrent effect execution, same key, different tenants | T3-D real runtime | DeepAgents ×2, Agno ×2 | ledger ×2 + journal ×2 | planned |
| T3-E | Cross-tenant checkpoint/session read refused | get_tuple / get_state / list(None) / get_session / get_run + spy no-delegation; beta state unchanged | T3-E real runtime | DeepAgents ×2, Agno ×2 | refusal records + spy count + beta hash | planned |
| T3-F | Cross-tenant effect/audit refused | lookup by id/key + raw SQL under alpha context; beta updated_at unchanged | T3-F real runtime | DeepAgents ×2, Agno ×2 | lookup results + DB rows | planned |
| T3-G | Concurrent recovery, original tenant only | Two real OS-kill + recovery scenarios in parallel per framework; effect exactly 1 each | T1/T2 recovery formal | DeepAgents ×2, Agno ×1 | worker evidence + markers + audits | planned |
| T3-H | Forged tenant/key refused | unknown tenant, missing tenant, forged key tenant segment, extra tenant arg; no unknown rows | NT-3/NT-4/NT-15 | DeepAgents ×1, Agno ×1 | refusal records + DB probes | planned |
| T3-I | Concurrent claim no cross-tenant claim | Real Agno queue: two tenant jobs, concurrent claims, foreign legacy job terminal-fail + audit | Agno claim tests | Agno ×2; DeepAgents N/A (no queue primitive) | claims + job bindings + audit | planned |
| T3-J | Missing principal fail-closed | Missing/unknown tenant config, validate_recovery(None); zero rows | SecurityContext fail-closed | DeepAgents ×1, Agno ×1 | refusal records + DB row probe | planned |
| T3-K | DB defense-in-depth (RLS) | App-role direct SELECT/UPDATE/DELETE across tenants; missing context; pool reuse; catalog FORCE + policy check | RLS verification suite | DeepAgents ×2, Agno ×2 | attack counts + catalog + role attrs | planned |
| T3-L | Data ownership + migration isolation | Re-run migrations, report counts, no unknown tenants, idempotent zero-diff | T3-L migration suite | DeepAgents ×2, Agno ×1 | migration report + counts | planned |

Notes:
- T3-K framework tables (LangGraph checkpoint tables, Agno framework tables)
  have no tenant column and cannot be altered; they are protected by adapter +
  `runtime_state_bindings` (T3-E/I), with RLS confined to `atlas_eval.*` tables.
  This is the Phase 1 contract-accepted posture and is explicitly audited.
- T3-G uses the real `run_t2_formal_scenario` worker path (OS kill + worker 2
  recovery) with tenant-scoped `t1_worker`, not a simulated crash.
- T3-I N/A for DeepAgents is technical (no durable job queue), and the slot is
  used for an additional independent T3-L run; it is not a skipped security test.

## Phase 1 → Formal mapping

- T3-A..T3-F, T3-L: direct real-runtime test evidence in
  `tests/test_t3_runtime_isolation.py` / `tests/test_t3_security.py`.
- T3-G: T1 recovery suite + real T2 kill/recovery formal runs.
- T3-H/J: SecurityContext fail-closed + tool bypass + NT negative suites.
- T3-I: Agno queue claim tests + concurrent batch evidence.
- T3-K: 6 RLS verification tests (role, FORCE, cross-tenant DML denial, pool).

## Status rollup

Will be completed by `artifacts/t3/formal/t3formal-20261213-a3/.../summary.json`
after the 40-run batch; statuses here are updated in
`docs/reports/T3_FORMAL_FINAL_REPORT.md`.
