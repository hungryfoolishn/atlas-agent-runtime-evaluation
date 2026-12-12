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

## Local development environment

Validated on Python 3.11.9 (Windows x64). Keep the project isolated in its own `.venv`.

Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[test,frameworks]"
python -m pip check
python -m pytest -q
```

Linux / macOS:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[test,frameworks]"
python -m pip check
python -m pytest -q
```

The framework smoke tests use fake chat models only; they never call a model-provider API.

## Implementation status

**M0/M1 accepted; M2 Preflight passed; T1 runtime-integration accepted (2026-12-11: 40/40 real-runtime process-kill runs, SHA-bound); T2 preflight passed with limitations (docs/t2/T2_PREFLIGHT_REPORT.md) — runtime integration & formal T2 experiments are the next phase.** The branch contains the T1–T6 test contract, architecture boundary, SQLite event/effect/approval/budget primitives, shared adapter protocol, and two framework adapter factories:

- DeepAgents + LangGraph: uses the public `create_deep_agent` API, restricts the filesystem middleware to a read_file-only allowlist, disables the default general-purpose subagent via a HarnessProfile (deepagents 0.7.47 mechanism), and accepts a LangGraph checkpointer.
- Agno + AgentOS: builds an Agno Agent and AgentOS FastAPI app; durable queue setup is explicit and defaults to one attempt.

Pinned versions and adapter construction smoke tests are included. GitHub Actions is currently validating the unit and framework-smoke jobs. No T1–T6 failure experiment has run yet. An M1 smoke-test pass will prove only imports, construction, and wiring—not crash durability, exactly-once effects, tenant isolation, or production readiness.


## Effect Service usage (worker paths — frozen contract `docs/t2/T2_RUNTIME_CONTRACT_V1.md` section 5)

`EffectService` owns an EXCLUSIVE PostgreSQL connection; the harness event
connection (`ctx.conn`) must never carry service work. Runtime tools obtain
the service on a dedicated, service-owned connection:

```python
from atlas_eval.effects import EffectService

with EffectService.for_worker() as svc:            # DSN from ATLAS_EVAL_PG_DSN
    result = svc.execute_effect(principal=..., run_id=..., action=...,
                                resource_id=..., payload=...,
                                effect_executor=...)
```

or `EffectService.for_worker(dsn_or_factory, ensure_schema=True)`. Never
construct `EffectService(ctx.conn)` — the connection guard rejects a shared
connection carrying an open transaction, and executors run strictly outside
any open transaction on the dedicated connection. See
`docs/t2/T2_EFFECT_PROTOCOL_V1.md` for the frozen protocol semantics.
