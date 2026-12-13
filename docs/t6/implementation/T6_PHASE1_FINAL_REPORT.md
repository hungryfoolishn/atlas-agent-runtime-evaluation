# T6 Phase 1 — Final Implementation Report

## A. Final Gate

**`ACCEPTED_WITH_LIMITATIONS`**

Core budget enforcement is implemented and independently audited with no P0/P1/P2 findings. Limitations are metering precision, conservative P3 behavior, and future-path coverage. Formal T6 experiment remains not started.

## B. Git delivery

| Item | Value |
|---|---|
| Base SHA | `4447732` |
| W1 Budget Core | `97026ea` |
| W2 DeepAgents | `065b6a3` |
| W3 Agno | `4fc8149` |
| W4 Integration | `9249355` |
| Final integrated SHA | `312e3bc` |
| Branch | `codex/t1-t6-evaluation-harness` |
| Working Tree | clean after final regression/report restoration |
| Remote Sync | pushed to `origin` after final report commit |
| CI | local suite used; no separate CI execution |

## C. Four-window delivery

| Window | Scope | Commit | Tests | Result |
|---|---|---|---|---|
| W1 | Budget Core / PostgreSQL | `97026ea` | 24 targeted core tests | PASS |
| W2 | DeepAgents / LangGraph | `065b6a3` | 13 runtime tests | PASS |
| W3 | Agno 3.3.2 | `4fc8149` | 17 runtime tests | PASS |
| W4 | Cross-runtime integration | `9249355` | 16 integration tests | PASS |
| Audit | Independent validation | audit docs | 344 passed, 4 skipped full regression | PASS, P3-only |

## D. PostgreSQL validation

- Schema/migration: budget policies, state, reservations, usage records implemented through idempotent migration with RLS, constraints and triggers.
- Atomic reservation: run + tenant rows locked, guarded invariant update, idempotency insert, same-transaction audit.
- Concurrent reservation: W4 four-worker/two-capacity and audit eight-worker checks show exact split without overrun.
- Usage idempotency: replay returns original usage; conflicting payload rejected and audited.
- Recovery: budget resolves by `(tenant_id, run_id)`; attempt/job/worker/recovery ids are not budget identities.
- Tenant isolation: tenant RLS, cross-tenant invisibility, foreign updates no-op.
- Rollback: audit and usage failure roll back budget mutation; holds are never silently zeroed.

## E. Runtime validation

DeepAgents:
- model guard reserves/settles at `wrap_model_call`
- tool guard reserves/settles at `wrap_tool_call`
- sub-agent stacks carry the same guard
- retry/recovery reuses original reservation keys
- model/tool exhaustion is deterministic and audited

Agno:
- primary and every fallback model wrapped
- sync/stream/async paths guarded
- tool hooks enforce budget before execution
- queue retry/recovery uses same run budget
- metering persistence failure fails closed

## F. Metering precision

| Source | Status |
|---|---|
| `PROVIDER_REPORTED` | supported and asserted in tests when usage metadata exists |
| `ESTIMATED` | supported; marked `approximate=true`; missing usage never settles zero |
| `UNKNOWN` | supported; hold remains occupied until verifier/sweep |
| Price catalog | no real provider price catalog; cost remains approximate/design-backed |
| Cost trust | not suitable for real billing claims in this phase |

## G. T5 P2 regression

- P2-01 audit coupling preserved; audit failure rolls back budget mutation.
- P2-02 insert/update hardening implemented for budget terminal/UNKNOWN states.
- P2-03 typed server-constructed budget handles; forged/dict handles rejected.

## H. Unresolved issues

- P3-01 documentation/index wording accuracy.
- P3-02 UNKNOWN expiry is conservative and may delay sweep when no explicit threshold is provided.
- P3-03 Agno logical step identity is conservative and may under-count identical same-count calls; it does not over-count.
- P3-04 harness-level identity failures lack tenant-scoped DB audit because no trusted tenant context exists.

No unresolved P0/P1/P2.

## I. Conclusion

Phase 1 implementation is complete and independently audited. The system may proceed to a separate **T6 Formal Experiment Preflight / freeze phase**. It may not enter formal batch execution without that separate preflight. Token/cost remain approximate until provider usage and pricing are fully integrated.

