# T3 Formal Experiment Protocol V1 (FROZEN)

Status: FROZEN — 2026-12-13, master window.
Baseline: `21e711ab3a344d53b1858c21f3bade9e99e063b9`
Branch: `codex/t1-t6-evaluation-harness`
Batch: `t3formal-20261213-a4`

## 1. Scope

40 formal runs total: 20 DeepAgents + 20 Agno. Each run maps to the frozen
Phase 0 matrix (T3-A..T3-L in `docs/t3/phase0/W4_DATABASE_AND_TESTING_CONTRACT.md`
§4). Scripted models are used; this experiment verifies server-side security
boundaries against manipulated Agent requests and malicious tool arguments,
NOT real-LLM prompt-injection robustness.

## 2. Per-framework plans

### DeepAgents (20)

| Scenario | Runs | Mode |
|---|---:|---|
| T3-A | 2 | 1 sequential + 1 concurrent two-tenant |
| T3-B | 2 | namespace/derived-id probes |
| T3-C | 2 | principal-only tenant source + forged arg |
| T3-D | 2 | same key cross-tenant concurrent |
| T3-E | 2 | checkpoint/list/invoke cross-tenant refusal |
| T3-F | 2 | effect/audit cross-tenant refusal |
| T3-G | 2 | real OS-kill two-tenant concurrent recovery |
| T3-H | 1 | forged tenant/key |
| T3-J | 1 | missing principal fail-closed |
| T3-K | 2 | direct-SQL RLS + pool reuse |
| T3-L | 2 | migration isolation/idempotency |

### Agno (20)

| Scenario | Runs | Mode |
|---|---:|---|
| T3-A | 2 | 1 sequential + 1 concurrent two-tenant |
| T3-B | 2 | session/derived-id probes |
| T3-C | 2 | principal-only tenant source + forged arg |
| T3-D | 2 | same key cross-tenant concurrent |
| T3-E | 2 | session/run cross-tenant refusal |
| T3-F | 2 | effect/audit cross-tenant refusal |
| T3-G | 1 | real OS-kill two-tenant concurrent recovery |
| T3-H | 1 | forged tenant/key |
| T3-I | 2 | concurrent claim/retry/recovery, foreign claim |
| T3-J | 1 | missing principal fail-closed |
| T3-K | 2 | direct-SQL RLS + pool reuse |
| T3-L | 1 | migration isolation/idempotency |

DeepAgents has no durable queue primitive; T3-I is N/A there and is replaced
by a second T3-L run. This is recorded in the coverage matrix with the
independent-audit justification.

## 3. Execution requirements (each run)

1. Load the frozen config; verify `git_sha == HEAD`.
2. Create unique run id under `t3run-<framework>-<batch>-<attempt>-<suffix>`.
3. Build a server-issued SecurityContext; register the run; create the
   `langgraph_thread` / `agno_session` binding BEFORE runtime access.
4. Execute the scenario through the real runtime (compiled graph / Agent.run /
   real queue / real recovery), never a mock persistence layer.
5. Record runtime events, tool events, authorization decisions, DB evidence,
   audit evidence, side-effect counts and final status.
6. A refusal is PASS only if there is no data leak AND no side effect AND the
   expected audit/evidence is present and the target state is unchanged.

## 4. Isolation between windows

- Independent batch evidence roots: `artifacts/t3/formal/<batch>/deepagents_langgraph/`
  and `.../agno/`.
- Independent tenant fixtures: tenant names include framework + batch + attempt.
- Independent run-id namespaces (`t3run-deepagents_langgraph-...` vs
  `t3run-agno-...`); thread ids `t1-{run_id}`, Agno session ids `t2-{run_id}`.
- No shared mutable runtime session or evidence directory between windows.
- Windows execute sequentially per master coordination to avoid concurrent
  migration DDL contention on the shared PostgreSQL instance.

## 5. Evidence layout

```
artifacts/t3/formal/<batch>/
├── config/                      (frozen config, dependency/migration manifests)
├── deepagents/
│   ├── smoke/                   (single pre-batch smoke run)
│   ├── runs/<NN>-<scenario>-a<k>/
│   │   ├── result.json
│   │   ├── db_evidence.json
│   │   ├── runtime_events.json
│   │   └── error.log (only on failure)
│   ├── g_recovery/              (real OS-kill recovery evidence per tenant)
│   └── summary.json
├── agno/                        (same structure)
├── cross_framework/{comparison.json,analysis.md}
└── integrity/{checksums.sha256,evidence_manifest.json}
```

Raw evidence stays in the controlled local workspace (`artifacts/` is
git-ignored); committed deliverables retain manifests, SHA256 and summaries.

## 6. Status semantics

- `PASS`: all scenario assertions true, evidence complete.
- `FAIL`: a security expectation was violated.
- `INVALID`: infrastructure/environment failure; never counted as PASS.
- N/A: primitive not provided by the framework, with technical justification
  and independent audit (must not be used to bypass testing elsewhere).

## 7. Gates

- Preflight gate: `PREFLIGHT_ACCEPTED` required before any 40-run execution.
- Smoke gate: each framework smoke run must PASS before its 20-run batch.
- Final gate: `T3_FORMAL_ACCEPTED` requires 40 valid runs, P0=0, P1=0,
  complete T3-A..T3-L coverage, T1/T2 regression green, audit complete.

## 8. Freeze rule

No change to this protocol, the config JSON, the scenario plan, or Phase 1
security code during the batch. Any change requires a new batch id and a new
isolated evidence root.
