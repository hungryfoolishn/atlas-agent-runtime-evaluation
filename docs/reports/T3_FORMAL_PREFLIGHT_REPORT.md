# T3 Formal Experiment — Preflight Report

Date: 2026-12-13 · Batch: `t3formal-20261213-a4`
Verdict: **PREFLIGHT_ACCEPTED**

## A1. Git baseline

- Branch: `codex/t1-t6-evaluation-harness`
- Phase 1 final SHA: `21e711ab3a344d53b1858c21f3bade9e99e063b9`
- Frozen formal code baseline: `f42fdb420ef78349474e1f663c6a5acb29afccaf`
  (runner + frozen protocol + coverage matrix)
- Config commit: see `git log` (config commit)
- Worktree: tracked-clean at preflight regression time; no unexplained code
  changes; only ignored `reports/` / `artifacts/` runtime artifacts.
- Remote: `origin` = github.com/hungryfoolishn/atlas-agent-runtime-evaluation
- Phase 1 final report present; Phase 1 commit chain is an ancestor of HEAD.

The frozen experiment config references the *code* baseline `ef20f52`; the
runner enforces that HEAD is a descendant and that `src/`, `tests/`,
`pyproject.toml`, and both requirements files are byte-identical to that
baseline. Documentation/config-only commits are allowed and do not alter the
runtime under test.

## A2. Phase 1 delivery verification

Re-checked (code + live DB):
- SecurityContext fail-closed construction (no `unknown`, no default tenant).
- RunRegistry + runtime_state_bindings authoritative ownership.
- TenantScopedSaver wired into real compiled DeepAgents graphs.
- TenantAwarePostgresDb wired into real Agno Agent.run / queue paths.
- Tool authorization L1–L6 at real tool call sites.
- Recovery principal revalidation in worker entry paths.
- 15 `atlas_eval.*` tenant tables ENABLE + FORCE RLS with one policy each.

## A3. T3-A..T3-L coverage

See `docs/t3/formal/T3_FORMAL_COVERAGE_MATRIX.md`. All 12 scenarios have an
assigned formal operation, runtime path, evidence requirement and per-framework
run allocation. T3-I is N/A for DeepAgents (no durable queue primitive) with a
technical justification; its slot is used for an additional T3-L run.

## A4. Dependency freeze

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

- Dependency fingerprint: `ab2136a65c1be8f44c7c2185`
- Migration fingerprint: `75b885a0408456eb41dffe7f`
- No upgrades during the experiment; any change invalidates this batch.

## A5. PostgreSQL environment

Live checks (app role `atlas_eval`):
- Role attributes: `rolsuper=false`, `rolbypassrls=false`, `rolcanlogin=true`.
- 15 tenant tables: `relrowsecurity=true`, `relforcerowsecurity=true`,
  exactly one policy each (`tenant_id = current_setting(... , true)`).
- Quarantine tables present and isolated: 7 `quarantine_*` tables.
- Missing tenant context denies reads/writes; pool-reuse leak proof in
  `tests/test_t3_security.py`.
- No unfinished migration state; migration fingerprint matches config.

Full preflight machine output: `artifacts/t3/formal/<batch>/preflight.json`
(local controlled evidence; summarized here).

## A6. T1/T2 + Phase 1 regression

Command (DSN + PYTHONPATH set, clean tracked tree):

```
.venv\Scripts\python.exe -m pytest tests/ -q
```

Result:

```
199 passed, 4 skipped, 0 failed in 145.92s
```

Coverage includes T2 R1–R8, the 8-run concurrent T2 batch, T1 worker recovery,
Phase 1 security tests (31), real-runtime T3 isolation tests (15), and the
legacy preflight/batch suites. The 4 skips are pre-existing evidence-chain
tests requiring a committed single-formal DB run, not security failures.

## A7. Window isolation plan

- W1 evidence root: `artifacts/t3/formal/t3formal-20261213-a4/deepagents_langgraph/`
- W2 evidence root: `artifacts/t3/formal/t3formal-20261213-a4/agno/`
- Independent tenant fixtures (`t3-{framework}-alpha|beta-{batch}-{attempt}-{random}`)
  and run namespaces; thread/session ids derived per run; no shared session.
- Windows execute sequentially (W1 smoke+20, then W2 smoke+20) to avoid
  concurrent migration-DDL contention on the shared PostgreSQL instance.


## Invalidated prior batches

- `t3formal-20261213-a1`: invalidated before any formal run; smoke counted the
  descriptive field `concurrent_mode=false` as a failed assertion while all
  security assertions passed. Fixed: mode is metadata.
- `t3formal-20261213-a2`: 18 DeepAgents runs PASS, both T3-G records INVALID
  because T3-G attempts reused tenant/evidence fixtures (idempotency replay
  against the first attempt). Fixed with unique per-invocation fixtures.
- `t3formal-20261213-a3`: T3-G evidence paths exceeded Windows MAX_PATH and
  caused 2 INVALID records. Fixed by shortening T3-G tenant/evidence paths;
  verified by two independent T3-G invocations (4 real OS-kill/recovery runs,
  all PASS).

Official batch: `t3formal-20261213-a4`. a1/a2/a3 evidence is retained but is
not part of the formal result.

## Gate

**PREFLIGHT_ACCEPTED** — all required preflight conditions hold. Formal 40-run
execution may start. The formal 40-run has not yet started at the time of this
preflight report.
