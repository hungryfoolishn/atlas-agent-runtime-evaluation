# T3 Preflight — Final Report (Master Consolidation)

**Gate: `REJECTED`** — per the frozen Gate criteria ("存在已证实的 P0"), with a
complete, actionable remediation path; T3 formal experiments MUST NOT start
until the P0 items are closed and the contract re-frozen.

- Audit baseline: `71a0296` — T2 ACCEPTED evidence intact (`9caeb8f`..`9e75db5`).
- Four specialist audits (read-only, independent worktrees): W1 @ `ce97f5a`,
  W2 @ `f2a8c4b5`, W3 @ `d3201d4`, W4 @ `c75cdca` — all merged into this
  branch (docs/t3/preflight/).
- Master spot-checks CONFIRMED every P0/P1: checkpoints/agno_sessions have no
  tenant columns (DB_VERIFIED); authorize_tool zero call sites;
  cfg.get("tenant_id","unknown") fail-open present.

## Consolidated findings

See `docs/t3/T3_RISK_REGISTER.md`: **2 P0** (T3-R-001/002 — framework
persistence layers are tenant-blind, security-by-obscurity isolation),
**7 P1** (T3-R-003..008 — authorization wiring gap, missing-tenant fail-open,
audit_events no tenant column, journal no unique constraint, ledger UPDATE
no tenant filter, thread/session no tenant binding, recovery no
principal re-validation), **6 P2**, **4 P3**.

Counter-evidence (verified): Effect Ledger idempotency uniqueness IS
tenant-scoped; EffectService read paths enforce tenant from principal
fail-closed; replay is same-tenant only; steal path tenant-scoped.

## Gate criteria mapping

| REJECTED criterion | Status |
|---|---|
| 存在已证实的 P0 | **MET** (T3-R-001/002, DB+CODE verified) |
| Principal 可信来源不成立 | No (source exists; wiring gaps only) |
| 关键查询路径可跨租户读写 | MET for runtime state (checkpoint/session); Effect Ledger paths are tenant-filtered |
| 恢复可能跨租户上下文 | Possible (no principal re-validation on recovery) |
| 无法定义可信 T3 测试契约 | NOT met (W4 contract complete) |

## Remediation path (to lift REJECTED)

Phase 0 (protocol): tenant-scoped state-access adapter design frozen
(contract §2 [OPEN]); audit_events/journal tenant columns + constraints;
missing-tenant fail-closed; authorize_tool wiring.
Phase 1: implement per contract; CURRENT_FAIL_OPEN probes flip to PASS.
Re-gate: re-run the four specialist audits on the fixed tree (or master
verification of each P0 fix) before authorizing formal T3 experiments.

## Full report structure

- docs/t3/preflight/W1..W4 (four specialist reports, merged)
- docs/t3/T3_RISK_REGISTER.md (unified findings)
- docs/t3/T3_RUNTIME_ISOLATION_CONTRACT_V1.md (remediation contract draft)
