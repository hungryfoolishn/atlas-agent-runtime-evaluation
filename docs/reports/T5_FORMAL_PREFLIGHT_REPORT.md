# T5 Formal Preflight Report

- Report date: 2026-12-13 (Asia/Shanghai)
- Branch: `codex/t5-approval-core`
- Report HEAD: `b75fc5cbf9a269191ad8dab8d048b13e0ff3eabc` (`b75fc5c`)
- Frozen code/config SHA: `6896099b5ed76f4a8f24382025616021d80703bb` (`6896099`)
- Formal protocol: `T5_FORMAL_PROTOCOL_V1`
- Batch ID: `t5formal-20261213-02`
- Evidence root: `artifacts/t5/formal/t5formal-20261213-02/`
- Artifact integrity manifest: `artifacts/t5/formal/t5formal-20261213-02/SHA256_MANIFEST.json`

## Preflight result

**Verdict: `T5_PREFLIGHT_ACCEPTED`.**

The frozen SHA is an ancestor of the report HEAD and `git diff --name-only 6896099 HEAD -- src tests` returned an empty code diff. The configuration-only commit `b75fc5c` refreshes the recorded frozen SHA after the approval-token handoff fix.

| Check | Result |
|---|---|
| HEAD | `b75fc5cbf9a269191ad8dab8d048b13e0ff3eabc` |
| Frozen source SHA | `6896099b5ed76f4a8f24382025616021d80703bb` |
| Frozen ancestry | PASS |
| Code diff since frozen | `[]` |
| Database role superuser | `false` |
| Database role `bypassrls` | `false` |
| Gate | `T5_PREFLIGHT_ACCEPTED` |

## Environment

- Database: PostgreSQL 16.16, compiled by Visual C++ build 1944, 64-bit.
- DSN host/database: local `atlas_eval_test`.
- `PYTHONPATH`: `D:\all\pythoncode\atlas-agent-runtime-evaluation\src`.

| Dependency | Version |
|---|---|
| Python | 3.11.9 |
| deepagents | 0.7.47 |
| langgraph | 1.3.1 |
| langgraph-checkpoint | 4.3.2 |
| langgraph-checkpoint-postgres | 3.2.1 |
| agno | 3.3.2 |
| psycopg | 3.3.10 |
| pytest | 8.4.2 |

## Scope and disclosure

- Approval decisions, effects, authorization, PostgreSQL state, audit rows and tenant isolation used real services/database components; no approval or effect mocks were used.
- Runtime positive paths use the real DeepAgents compiled graph and Agno `Agent.run`; model prompts are scripted for determinism.
- This evidence therefore does not establish LLM prompt-injection robustness. T4 formal E2 remains the separately reported injection experiment.
- Raw formal artifacts are intentionally not committed to Git; they remain under the evidence root above and are covered by the SHA-256 manifest.
