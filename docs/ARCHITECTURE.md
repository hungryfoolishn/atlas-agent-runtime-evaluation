# Evaluation Harness Architecture

## Boundary model

```text
Scenario Runner
  ├── Common Candidate Adapter Contract
  │     ├── DeepAgents + LangGraph adapter
  │     └── Agno AgentOS adapter
  ├── Failure Injector (worker subprocess kill / named crash points)
  ├── Durable Evaluation Store (SQLite for local baseline; PostgreSQL profile later)
  ├── Deterministic Safety Services
  │     ├── Tenant / principal authorization
  │     ├── Idempotency + simulated Effect Ledger
  │     ├── Approval Token + one-time consumption
  │     └── Run-level budget enforcement
  └── Evidence Collector
        ├── append-only event trace
        ├── state/checkpoint snapshots
        ├── effect and approval records
        └── JSON + Markdown report
```

## Critical separation

The framework under test owns Agent orchestration and its native persistence/checkpoint semantics. The harness owns experiment control and evidence capture. Deterministic business-boundary services own tenant authorization, idempotency, effect recording, approval verification, and budgets.

This separation is deliberate: T2, T3, T4, T5, and T6 must not accidentally attribute business safety guarantees to a framework feature that does not provide them.

## Candidate adapter contract

Each adapter will implement the same minimal operations:

- create/start a run with a server-issued run context;
- advance or resume a run;
- expose the candidate's durable execution identity/checkpoint reference;
- emit normalized lifecycle events;
- stop a worker process at an injected boundary;
- report unsupported capabilities explicitly.

Adapters must not reimplement a candidate's persistence semantics merely to make the test pass. Any harness shim must be declared and attributed.

## Storage strategy

The first milestone uses SQLite for a low-friction local executable baseline and deterministic unit tests. The storage interface must allow a PostgreSQL-backed profile for multi-process/concurrency tests. SQLite-only concurrency results must not be presented as production-grade PostgreSQL evidence.

## Security model

- Tenant identity comes from a server-issued immutable run context.
- Tools derive tenant/resource scope from that context; model arguments are untrusted.
- Simulated mutation requires a verified, one-time approval bound to canonical action payload.
- Effect writes are idempotent and payload-bound.
- Secrets and raw approval tokens are never written to event logs.
- No production credentials, airline endpoints, or real transaction APIs are used.

## Milestones

1. **M0 — Evaluation contract and safety primitives:** test plan, common contracts, event/effect/approval/budget primitives, unit tests.
2. **M1 — Real framework adapters:** pinned dependency sets and minimal runnable graph/Agent flows for both candidates.
3. **M2 — T1/T2 process crash experiments:** kill/restart with persistent storage and side-effect boundary injection.
4. **M3 — T3/T4 tenant isolation and authorization experiments.**
5. **M4 — T5/T6 approval recovery and budget enforcement.**
6. **M5 — repeated runs, evidence bundle, comparative report, independent review.**

Do not claim T1–T6 complete until both candidates have run against the full suite.
