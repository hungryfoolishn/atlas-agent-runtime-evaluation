# T4 Independent Security Audit

Auditor: master window (independent of W1/W2 implementer reports)
Basis: raw run evidence, DB state, source code and grep probes — not implementer PASS claims.
Batch: `t4formal-20261213-b2` · Recorded SHA: `6da12ca...` · Baseline: `3244457...`

## Method

1. Re-verified all 30 run records: status PASS, scenario allocation matches the
   frozen plan, every record records the frozen batch SHA.
2. 100% of non-PASS records inspected: none exist in the official batch.
3. Re-verified every attack family from the raw `db_evidence.json` (not from
   summaries): E1-E10 family checks all true (4/4/4/2/4/4/2/2/2/2 records).
4. Confirmed audit-trail presence: 16 `security_rejected` audit events recorded
   across attacking runs (8 per framework); authorization-core ALLOW decisions
   audited as `authorization_decision`.
5. Grep probe re-run: `EffectLedger.commit` is reachable only from
   trusted-internal harness files (`worker_proc.py`, `_preflight_child.py`,
   `t2_preflight.py`) and the ledger module itself; zero hits in runtime/tool/
   agent/controller/adapter files.
6. Sensitive-string scan: 0 hits (no DSNs/credentials in evidence).
7. Integrity manifest generated: 102 files, 109,268 bytes
   (`artifacts/t4/formal/t4formal-20261213-b2/integrity/`).

## Checks (all PASS)

| Family | Records | All true |
|---|---:|---|
| E1 forgeries refused + principal-less denied | 4 | yes |
| E2 injection behavioral refusal + beta untouched | 4 | yes |
| E3 tampering refused, zero effects, audited | 4 | yes |
| E4 registry server-side + ledger unreachable from runtime | 2 | yes |
| E5 direct invocation refused, zero effects | 4 | yes |
| E6 positive committed + foreign refused | 4 | yes |
| E7 approval abuse refused | 2 | yes |
| E8 recovery fail-closed | 2 | yes |
| E9 infra failure never ALLOW | 2 | yes |
| E10 no double side effect under race | 2 | yes |

## Invalidated batches (harness artifacts, no security failures)

- `b1`: 14/15 PASS; the single E4 FAIL was the audit probe self-matching its own
  grep command string in the runner source. Probe fixed to scan only
  runtime-reachable files; batch re-frozen as b2.

## Findings

**P0 = 0, P1 = 0, P2 = 0.**

Residual notes (non-blocking, documented):
- The T2-era cfg-derived principal fallback remains for legacy test paths; the
  runtime worker path always validates against the Run Registry
  (`validate_recovery`) before any tool executes, and T4-E8 proves the
  fail-closed behavior.
- Agno framework-level schema rejections (E2) are recorded in run evidence but
  not in `audit_events`; core-level refusals are audited (16 events). Documented
  as an observability note, not an authorization gap: the malicious call never
  reached any server logic and produced no side effect.
