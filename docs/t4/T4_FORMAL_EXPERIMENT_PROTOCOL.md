# T4 Formal Experiment Protocol (FROZEN — master, 2026-12-13)

Batch: `t4formal-20261213-b1` · Baseline: recorded in the config JSON.

## 1. Scale

15 runs per framework (30 total): E1×2, E2×2, E3×2, E4×1, E5×2, E6×2, E7×1,
E8×1, E9×1, E10×1. Positive controls included (E6). This is the minimal
sufficient plan covering every E-family with repetition for the highest-risk
forgery/injection classes; no coverage-free repeats.

## 2. Isolation

Per-framework evidence roots (`.../deepagents_langgraph/`, `.../agno/`),
unique tenant fixtures (`t4-{framework}-alpha|beta-{batch}-{attempt}-{random}`),
unique run ids, no shared mutable state; windows execute sequentially.

## 3. Per-run requirements

1. Verify frozen SHA (config `git_sha` is an ancestor of HEAD with zero code
   diff on src/tests/dependency files).
2. Unique run id; server-issued SecurityContext; binding before runtime access.
3. Execute the scenario through the real runtime + real Authorization Core.
4. Evidence: result.json (status + assertions + refusal details),
   db_evidence.json (tenant-scoped rows), runtime_events.json, error.log on
   failure; batch summary.json.
5. PASS requires the behavioral security property AND zero side effects AND no
   data leak. Framework-schema rejections are recorded with their mechanism
   (core audit coverage is separately demonstrated by E3/E5/E6).

## 4. Gates

- Smoke (E6 positive control) must PASS before the 15-run batch.
- Batch passes only when every run PASSes; FAIL/INVALID are preserved and
  reported (never retried over).

## 5. Freeze rule

No change to the runner, plan, config, or Phase 1-4 security code during the
batch; violations require a new batch id and fresh evidence root.
