# Framework Versions and Capability Boundaries

Version pins are an evaluation baseline, not a claim that these are universally the best production versions. Both candidates must be tested with the same Python minor version and infrastructure profile.

## Baseline pins (2026-12-10)

| Component | Pin | Role |
|---|---:|---|
| Python | 3.11 | Common runtime |
| DeepAgents | 0.7.47 | Agent harness for candidate A |
| LangGraph | 1.3.1 | Graph execution, state and checkpoint runtime for candidate A |
| Agno | 3.3.2 | Agent SDK and AgentOS runtime for candidate B |
| pytest | 8.3.x | Test runner |

The framework packages are installed as separate optional groups so dependency conflicts or transitive changes remain visible.

Local validation environment (2026-12-10): Python 3.11.9 on Windows x64, project venv, pip install -e ".[test,frameworks]", pip check clean, all 8 tests passing.

## Candidate A: DeepAgents + LangGraph

The adapter calls the public `create_deep_agent` factory and supplies a LangGraph checkpointer. For the M1 construction smoke test, an in-memory saver is used only to prove the graph is wired and constructible.

Important safety configuration:

- DeepAgents adds filesystem tools by default. The adapter replaces its filesystem middleware with `FilesystemMiddleware(tools=[])`.
- The default general-purpose subagent is disabled.
- Only explicitly supplied evaluation tools are added.
- These controls limit the model-visible tool surface. They are not a substitute for server-side authorization inside the tool implementation.
- In-memory checkpointing is not crash durability. T1/T2 require a persistent checkpointer and process-level crash injection.

## Candidate B: Agno + AgentOS

The adapter creates an Agno `Agent`, registers it with `AgentOS`, and returns the FastAPI application.

Important storage distinction:

- SQLite is used only for local session/application construction smoke tests.
- Agno Durable Queue requires a supported durable queue store such as PostgreSQL or Redis configured for persistence.
- A durable accepted job is not the same as a durable exactly-once tool side effect.
- The queue's `max_attempts` defaults to one in the evaluation adapter. Raising it can replay the full run, including prior tool calls; tool-level idempotency and reconciliation remain mandatory.
- T1 must test the actual worker/queue recovery behavior with PostgreSQL (or a correctly configured Redis store), not SQLite.

## Why M1 is not a winner decision

M1 verifies imports, construction, and API/graph wiring. It does not establish:

- crash recovery correctness;
- exactly-once side effects;
- tenant isolation under concurrency;
- server-side authorization correctness;
- approval persistence and token binding;
- server-side budget enforcement.

Those are the purpose of M2–M5.

## M2 preflight persistence baseline (2026-12-10)

| Component | Pin | Role |
|---|---:|---|
| langgraph-checkpoint-postgres | 3.2.1 | Postgres checkpointer for candidate A (2.0.x conflicts with langgraph-checkpoint>=4.3 required by langgraph 1.3.1) |
| psycopg[binary] | 3.3.10 | PostgreSQL driver for LangGraph checkpointer, Agno PostgresDb and harness ledger |
| PostgreSQL (test instance) | 16.16 | Unified durable store: framework state, harness effect ledger, crash markers |
