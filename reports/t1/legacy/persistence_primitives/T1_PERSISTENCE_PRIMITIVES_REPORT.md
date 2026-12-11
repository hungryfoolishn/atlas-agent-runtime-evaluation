# T1 Persistence Primitives — Historical Evidence (RECLASSIFIED)

Status: **T1_PERSISTENCE_PRIMITIVES_ACCEPTED** (evidence reclassified, data unchanged)

These 40 runs (commit `279dd9d`, branch `codex/t1-t6-evaluation-harness`) verified
the persistence primitives and OS-level kill/restart scaffolding:

- durable crash markers committed before kill;
- real Popen kill + verified exit for both candidates;
- LangGraph PostgresSaver checkpoint round-trip across processes;
- Agno PostgresDb session persistence + durable queue max_attempts=1 terminal semantics;
- effect-ledger style per-attempt step records.

Known limitation that triggered the runtime-integration rework: the business
steps were executed by harness Python functions and framework state was written
via manual checkpoint/session APIs, NOT by a real compiled graph or Agent.run().
That evidence scope is preserved here unchanged and superseded for runtime
acceptance by `reports/t1/runtime_integration/`.
