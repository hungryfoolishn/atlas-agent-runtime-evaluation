# T5 Preflight Report V1

- Date: 2026-12-13.
- Branch: `codex/t1-t6-evaluation-harness`.
- HEAD at start: `b3789c76b338ee946097778fd0c6eb2a688a0b2d`.
- Git status at start: clean; T4 Final SHA exists in history.
- PostgreSQL: PostgreSQL 16.16 local test DSN; application role `atlas_eval`; RLS/FORCE RLS infrastructure present.
- T4 gate tests re-run before implementation: 45 passed (T4 authorization + adversarial).

## Existing capabilities

- T1 real DeepAgents/LangGraph and Agno runtime tools with scripted models.
- T2 EffectService: PENDING/COMMITTED/UNKNOWN/REJECTED, claim epoch, owner token, TTL fencing, replay, simulated journal and crash hooks.
- T3 SecurityContext, run registry, runtime-state bindings, tenant context and FORCE RLS on `atlas_eval.*`.
- T4 frozen Tool Registry, strict normalization/args digest, L1-L6 authorization, fail-closed L7, effect tool wiring in both runtime frameworks.
- T4 had an L5 reservation; no approval service, schema, token, lifecycle or atomic consumption existed.

## Missing for T5

- approval requests table/state machine/token digest storage;
- approval policy and approver permission checks;
- approval consumption atomically bound to effect creation;
- approval replay/recovery validation;
- T5 audits and formal evidence runner.

## Constraints / compatibility

- T2 state machine remains authoritative for effect uncertainty.
- T4 direct `EffectLedger.commit` remains trusted-internal and is not a tool path.
- Tool args are extended only to permit approval ID/token; all other security fields remain forbidden.
- `execute_refund` becomes approval-required; existing tests use the T5 approval fixture rather than weakened assertions.

**Gate: T5_PREFLIGHT_ACCEPTED.**
