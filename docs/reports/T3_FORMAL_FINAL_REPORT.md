# T3 Formal Experiment — Final Gate Report

Date: 2026-12-13 (Asia/Shanghai)
Batch: `t3formal-20261213-a4`
Branch: `codex/t1-t6-evaluation-harness`
Frozen code baseline: `f42fdb420ef78349474e1f663c6a5acb29afccaf`
Recorded experiment SHA (all 40 run records): `5f8ff0f6211c2459b7b904658a468cb5ce065f4d`
**Final Gate: T3_FORMAL_ACCEPTED**
Independent audit: **P0 = 0, P1 = 0, P2 = 0**

---

## 1. Preflight and frozen artifacts

- Preflight report: `docs/reports/T3_FORMAL_PREFLIGHT_REPORT.md` — **PREFLIGHT_ACCEPTED**
- Protocol: `docs/t3/formal/T3_FORMAL_EXPERIMENT_PROTOCOL.md`
- Frozen config: `docs/t3/formal/T3_FORMAL_EXPERIMENT_CONFIG.json`
- Coverage matrix: `docs/t3/formal/T3_FORMAL_COVERAGE_MATRIX.md`
- DeepAgents report: `docs/reports/T3_DEEPAGENTS_FORMAL_REPORT.md`
- Agno report: `docs/reports/T3_AGNO_FORMAL_REPORT.md`
- Cross-framework analysis: `docs/reports/T3_CROSS_FRAMEWORK_ANALYSIS.md`
- Evidence manifest (committed): `docs/reports/T3_FORMAL_EVIDENCE_MANIFEST.json`

Preflight regression on the frozen tree:

```
pytest tests/  ->  199 passed, 4 skipped, 0 failed
```

The 4 skips are pre-existing evidence-chain tests that require a DB-backed
committed single-formal run; they are not security failures.

## 2. Environment and dependency freeze

| Component | Version |
|---|---|
| Python | 3.11.9 |
| deepagents | 0.7.47 |
| langgraph | 1.3.1 |
| langgraph-checkpoint | 4.3.2 |
| langgraph-checkpoint-postgres | 3.2.1 |
| agno | 3.3.2 |
| psycopg | 3.3.10 |
| SQLAlchemy | 2.1.10 |
| pytest | 8.4.2 |
| PostgreSQL | 16.16 |
| Application role | `atlas_eval` (non-superuser, non-BYPASSRLS) |

Dependency fingerprint: `ab2136a65c1be8f44c7c2185`
Migration fingerprint: `75b885a0408456eb41dffe7f`
Migrations: M1–M9 + R1–Rn RLS (15 tenant tables ENABLE + FORCE, one policy each).
No dependency upgrade occurred during the batch.

## 3. 40-run statistics

| Metric | Result |
|---|---:|
| Planned runs | 40 |
| Valid runs | 40 |
| PASS | 40 |
| FAIL | 0 |
| INVALID | 0 |
| Cross-tenant data leakage | 0 |
| Unauthorized state mutation | 0 |
| Unauthorized recovery | 0 |
| Unauthorized side effects | 0 |
| Missing tenant fail-open | 0 |
| RLS context leakage | 0 |
| Security audit missing | 0 |
| T2 regression failures | 0 |

Framework allocation:

| Framework | Planned | Valid | PASS | FAIL | INVALID |
|---|---:|---:|---:|---:|---:|
| DeepAgents | 20 | 20 | 20 | 0 | 0 |
| Agno | 20 | 20 | 20 | 0 | 0 |

## 4. T3-A..T3-L coverage results

| Scenario | DeepAgents | Agno | Key evidence |
|---|---|---|---|
| T3-A | PASS ×2 | PASS ×2 | own-tenant-only state/session snapshots; 1 effect each |
| T3-B | PASS ×2 | PASS ×2 | derived ids distinct; foreign thread/session reads refused |
| T3-C | PASS ×2 | PASS ×2 | forged tenant arg has no effect; ledger/audit/payload tenant == principal |
| T3-D | PASS ×2 | PASS ×2 | 2 ledger + 2 journal rows; tenant-prefixed keys; no cross replay |
| T3-E | PASS ×2 | PASS ×2 | all cross-tenant reads refused; DeepAgents inner delegation count 0 |
| T3-F | PASS ×2 | PASS ×2 | lookup by id/key returns no foreign row; beta rows unchanged |
| T3-G | PASS ×2 (4 real recovery runs) | PASS ×1 (2 real recovery runs) | kill=1, recovery=1, simulated effect=1 per run |
| T3-H | PASS ×1 | PASS ×1 | unknown/missing tenant refused; forged key no foreign row |
| T3-I | N/A (no durable queue primitive) | PASS ×2 | own-job claims, server-stamped payload/deployment, foreign job terminal-failed + audited |
| T3-J | PASS ×1 | PASS ×1 | runtime missing tenant fails closed; zero rows |
| T3-K | PASS ×2 | PASS ×2 | direct SELECT/UPDATE denied; missing context denied; pool leak 0; catalog 15/15 |
| T3-L | PASS ×2 | PASS ×1 | no unknown tenant rows; idempotent migration re-run |

T3-I N/A for DeepAgents is a documented primitive limitation, not a skipped
security test; its slot is used for an additional T3-L run. This is audited in
the coverage matrix and framework reports.

## 5. Recovery verification

Six real OS-kill/recovery runs were executed through `run_t2_formal_scenario`
with tenant-scoped `t1_worker`:

| Framework | Real recovery runs | All PASS | kill=1 | recovery=1 | effect=1 |
|---|---:|---:|---:|---:|---:|
| DeepAgents | 4 | yes | yes | yes | yes |
| Agno | 2 | yes | yes | yes | yes |

Each T3-G invocation ran two tenants concurrently. Recovery revalidated the
Principal, resumed the framework's own persisted state, and produced exactly one
effect per run.

## 6. Security audit and evidence integrity

Master independent audit (based on raw evidence and DB state, not the
implementers' PASS conclusions):

- 100% of FAIL/INVALID records inspected: none in the official batch.
- Sampled every attack class:
  - T3-E refusals: 6 DeepAgents + 4 Agno crossed-tenant probes, all refused;
    DeepAgents inner-saver delegation count 0.
  - T3-F: 4/4 runs with no foreign effect/audit lookup.
  - T3-K: 4/4 runs with zero direct-SQL cross-tenant SELECT/UPDATE effects,
    missing-context denial, and no pool-reuse leakage.
  - T3-D: 4/4 runs with independent ledger/journal rows.
  - T3-I: 2/2 runs with no cross-tenant claim.
  - T3-A: 4/4 runs with strict own-tenant state separation.
- Sensitive-string scan: 0 hits for DSNs/credentials.
- Evidence integrity: 237 files, 522,061 bytes, SHA256 manifest generated.
- All 40 run records record the frozen batch SHA `5f8ff0f`.
- Removing the descriptive-mode audit false positive left **P0=0, P1=0, P2=0**.

## 7. Cross-framework analysis summary

Both frameworks passed all applicable scenarios. DeepAgents' isolation boundary
is `TenantScopedSaver` + bindings; Agno's is `TenantAwarePostgresDb` + bindings,
with tenant-scoped durable queue deployment stamps. Neither framework persists a
tenant column in its own tables; adapter + binding control is primary and
`atlas_eval.*` RLS is defense-in-depth. Timing was recorded but is exploratory
only — this is not a performance benchmark.

## 8. Invalidated prior batches (no formal security failures)

- `a1`: smoke counted the descriptive field `concurrent_mode=false` as a failed
  assertion while all 8 security assertions passed.
- `a2`: 18 DeepAgents runs PASS; both T3-G records INVALID because fixture reuse
  across attempts caused idempotency replay.
- `a3`: T3-G evidence paths exceeded Windows MAX_PATH; 2 INVALID records.
- `a4` is the official batch: 40/40 PASS, 0 INVALID.

These are infrastructure/testing-harness issues, fully fixed and re-verified;
none involved cross-tenant leakage or unauthorized side effects.

## 9. Known limitations

1. Agno/LangGraph framework storage tables have no tenant column and cannot be
   altered; isolation relies on adapters + `runtime_state_bindings`, with RLS
   on `atlas_eval.*` as the DB backstop (Phase 1 contract-accepted posture).
2. T3-I is N/A for DeepAgents (no durable queue).
3. Quarantined historical rows remain for manual resolution and are never
   readable by repository APIs.
4. M7/M8 remain opt-in strict mode; dedicated strict-mode tests pass.
5. Scripted models were used; this experiment does NOT assert robustness against
   real-LLM prompt injection, only resistance to manipulated Agent requests and
   malicious tool arguments.
6. 40-run is a security/recovery experiment; no production performance claim is
   made.

None of these limits invalidate the core security conclusion.

## 10. Raw evidence location

Raw evidence is retained locally (controlled workspace, git-ignored):

```
artifacts/t3/formal/t3formal-20261213-a4/
├── config/
├── deepagents_langgraph/
├── agno/
├── cross_framework/
└── integrity/checksums.sha256 + evidence_manifest.json
```

Committed evidence proof: `docs/reports/T3_FORMAL_EVIDENCE_MANIFEST.json`
(contains file list, sizes, SHA256 digests and the checksums manifest hash).

## 11. Final Gate

**T3_FORMAL_ACCEPTED**

Conditions satisfied:
- 40 valid runs (20 + 20), 0 FAIL, 0 INVALID.
- T3-A..T3-L covered (N/A only for the documented DeepAgents queue primitive).
- P0 = 0, P1 = 0, P2 = 0.
- T1/T2 regression green (199 passed / 4 skipped).
- Evidence chain complete, frozen SHA recorded in every run, independent audit
  completed.

T3 Formal Experiment is complete. No formal 40-run retry is required.
