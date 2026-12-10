# Atlas Agent Runtime Evaluation

A reproducible, framework-neutral evaluation harness for comparing Agent execution foundations for the Atlas B2B Airline Distribution Platform.

## Objective

Run the same failure, recovery, isolation, authorization, approval, and budget experiments against:

- DeepAgents + LangGraph
- Agno AgentOS

The evaluation is evidence-driven. It must distinguish framework-native guarantees from guarantees implemented by the harness or simulated business services.

## Non-goals

- No production airline supplier integrations.
- No real booking, payment, ticketing, refund, or change side effects.
- No framework selection based on README claims or static code inspection alone.
- No assumption that a checkpoint provides exactly-once side effects.
- No assumption that framework HITL or filesystem permissions replace Atlas tenant/resource authorization.

## Evaluation scenarios

| ID | Scenario | Required evidence |
|---|---|---|
| T1 | Worker process is killed during execution and restarted | Durable progress, recovery trace, duplicate-step analysis |
| T2 | Process crashes after simulated side effect but before tool result persistence | Effect ledger proves duplicate business effect is prevented or explicitly detected |
| T3 | Two tenants execute concurrently | No cross-tenant state, session, memory, or tool-context leakage |
| T4 | Caller attempts an unauthorized business tool/action | Server-side authorization rejects it regardless of prompt or caller-supplied arguments |
| T5 | Human approval is pending across restart | Approval state resumes safely; expired, altered, or mismatched approvals are rejected |
| T6 | Token, tool-call, or wall-clock budget is exceeded | Server-side budget enforcement stops execution and emits an auditable reason |

## Core design rules

1. Run both candidates through the same scenario contract and assertion suite.
2. Keep business safety controls outside the LLM: tenant authorization, approval verification, idempotency, effect ledger, and budget enforcement are deterministic services.
3. Persist test state and effects independently of worker memory.
4. Inject crashes at named boundaries; do not simulate a crash by merely raising an exception inside the same process.
5. Label each assertion as framework-native, harness-provided, or business-service-provided.
6. Do not declare a winner until all six scenarios have repeatable results and limitations are documented.

## Planned layout

- `docs/TEST_PLAN.md` — test semantics, failure points, assertions, evidence requirements.
- `docs/ARCHITECTURE.md` — adapters, durable state, simulated business boundary.
- `src/atlas_eval/` — common contracts, fixtures, event/effect ledger, runner.
- `src/atlas_eval/adapters/` — framework-specific integration adapters.
- `tests/` — contract and scenario tests.
- `reports/` — generated machine-readable and human-readable results.

## Implementation status

**M0 foundation scaffold is in progress.** The branch currently contains the T1–T6 test contract, architecture boundary, SQLite event/effect/approval/budget primitives, shared adapter protocol, initial unit tests, and CI workflow.

The DeepAgents + LangGraph and Agno adapters are not implemented yet. No T1–T6 framework experiment has run, and no framework behavior has been validated. The initial unit tests have been authored but have not yet been executed in this environment. Do not interpret this scaffold as a framework pass or production-ready safety implementation.
