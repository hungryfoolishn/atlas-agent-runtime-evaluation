# T5 Formal Final Report

- Report date: 2026-12-13 (Asia/Shanghai)
- Branch: `codex/t5-approval-core`
- Report HEAD at experiment: `b75fc5cbf9a269191ad8dab8d048b13e0ff3eabc` (`b75fc5c`)
- Frozen code/config SHA: `6896099b5ed76f4a8f24382025616021d80703bb` (`6896099`)
- Formal batch: `t5formal-20261213-02`
- Evidence root: `artifacts/t5/formal/t5formal-20261213-02/`
- Artifact manifest: `artifacts/t5/formal/t5formal-20261213-02/SHA256_MANIFEST.json`

## Formal result

**Verdict: `T5_FORMAL_PASS` — 34/34 PASS, 0 FAIL, 0 INVALID.**

| Framework | Planned | Executed | PASS | FAIL | INVALID |
|---|---:|---:|---:|---:|---:|
| DeepAgents / LangGraph | 17 | 17 | 17 | 0 | 0 |
| Agno | 17 | 17 | 17 | 0 | 0 |
| **Total** | **34** | **34** | **34** | **0** | **0** |

Scenario plan for both frameworks: A1, A2, A4, B3, B4, B5, C1, C4, C5, C6, C7, C8, D1, F1, H1, I6, J1. Each run directory contains `result.json`, `db_evidence.json` and `runtime_events.json`; framework summaries are `deepagents_langgraph/summary.json` and `agno/summary.json`.

The preflight gate was `T5_PREFLIGHT_ACCEPTED`. Raw artifacts are not committed; the local evidence directory contains a SHA-256 manifest with 105 hashed evidence files. The manifest itself is excluded from self-hashing as documented.

## Regression gate

Full regression after the final runtime token fix:

```text
274 passed, 4 skipped in 2m45s
```

The four skips are documented PostgreSQL-backed evidence tests requiring a committed single formal run context. Before the final fix, the long T2 concurrency regression exposed that the formal real-runtime worker did not bind the process-local approval token into `T1RuntimeContext.effect_config`. Commit `6896099` fixes that gap; the authoritative formal evidence above was rerun at the fixed source SHA.

## Audit and remediation status

Independent audit: `docs/reports/T5_INDEPENDENT_SECURITY_AUDIT.md`.

- **P0 findings:** none.
- **P1-01:** closed. The plaintext approval token is no longer serialized into worker config or final formal config. It is delivered through the `ATLAS_EVAL_T2_APPROVAL_TOKEN` child-process environment and bound into process-local effect configuration by `6896099`.
- **P2-01:** open — lazy expiration lacks an explicit `approval_expired` audit event.
- **P2-02:** open — direct SQL insertion can create a malformed terminal approval state.
- **P2-03:** open, accepted internal limitation — approval handle shape is broad, while identity, connection, binding and consumption are rechecked server-side.

The historical audit table still marks P1 as open because it is a frozen audit report; the remediation status is recorded here and in the commit history (`8eeb583`, `f730354`, `6896099`).

## Environment disclosure

- PostgreSQL 16.16, compiled by Visual C++ build 1944, 64-bit.
- Python 3.11.9; deepagents 0.7.47; langgraph 1.3.1; langgraph-checkpoint 4.3.2; langgraph-checkpoint-postgres 3.2.1; agno 3.3.2; psycopg 3.3.10; pytest 8.4.2.
- Real components: PostgreSQL, RLS, RunRegistry, AuthorizationService, ApprovalService, EffectService, DeepAgents compiled graph, Agno `Agent.run`, runtime tool boundary and recovery paths.
- Scripted model disclosure: positive runtime paths are deterministic through scripted model/tool calls. This evidence does not claim LLM prompt-injection robustness; prompt-injection behavior is covered by T4 formal E2 separately.

## Final gate

**`T5_ACCEPTED_WITH_LIMITATIONS`.**

Acceptance basis: P0=0, P1=0 after remediation, full regression green, formal matrix 34/34 PASS, accepted preflight and complete local evidence. The limitations are the three disclosed open P2 findings, scripted-model-only runtime determinism, and raw evidence retained outside Git rather than committed to the repository.
