# T5 P2 → T6 Mapping

## Source evidence

- Historical audit: `docs/reports/T5_INDEPENDENT_SECURITY_AUDIT.md`
- Final acceptance: `docs/reports/T5_FINAL_REPORT.md`
- Formal acceptance: `docs/reports/T5_FORMAL_FINAL_REPORT.md`
- Formal coverage: `docs/t5/formal/T5_FORMAL_COVERAGE_MATRIX.md`
- T5 base SHA: `7434e0024fc43b07a4917aa9a224dbe8bff63dda`

## Mapping

| T5 finding | Original issue | Does it affect T6? | Required T6 handling | Evidence |
|---|---|---|---|---|
| P2-01 | Lazy approval expiration updates the row but emits no `approval_expired` audit event; the state is fail-closed but the audit chain has a gap. | Yes | T6 must not replicate lazy state mutation without an atomic audit event. Every budget expiration, reservation release, UNKNOWN settlement and exhaustion transition must write its audit row in the same PostgreSQL transaction as the state change. Audit failure must roll back the budget transition, not be swallowed. | Audit text at `docs/reports/T5_INDEPENDENT_SECURITY_AUDIT.md` §6; lazy mutation at `src/atlas_eval/approval.py:374-411`; formal audit-failure precedent J1 in `docs/t5/formal/T5_FORMAL_COVERAGE_MATRIX.md`. |
| P2-02 | Direct SQL can insert a malformed `CONSUMED` approval row with missing effect metadata because the existing lifecycle trigger is `BEFORE UPDATE` only. Runtime paths remain fail-closed. | Yes | T6 budget tables must enforce state metadata on both `INSERT` and `UPDATE`. Application inserts must only create initial states; terminal/committed states must require complete reservation, operation, usage, settlement and identity fields. Database triggers/check constraints must reject malformed terminal rows. | Audit text at `docs/reports/T5_INDEPENDENT_SECURITY_AUDIT.md` §6 and §7; trigger scope at `src/atlas_eval/pg.py:1983-1991`. |
| P2-03 | `EffectService._approval_parts()` accepts broad dict/tuple/object approval handles. Identity, connection, binding and consumption are rechecked server-side, so the risk is accepted internal design flexibility. | Yes | T6 must avoid broad budget handles. `BudgetReservation` / settlement handles should be typed, server-constructed, non-serializable objects with private construction markers. Client/model/tool input may reference a budget id but cannot supply limits, consumed values, policy version, owner claims or reservation handles. | Audit text at `docs/reports/T5_INDEPENDENT_SECURITY_AUDIT.md` §6; broad handle parser at `src/atlas_eval/effects/service.py:807-833`. |

## Cross-cutting T6 requirements

1. Budget authorization remains server-side and is layered after T4 authorization and T5 approval; it cannot merge those decisions into one boolean.
2. A budget reservation may only be consumed for the exact run, tenant, operation binding and policy version for which it was created.
3. Recovery and retry must look up and reuse the run's budget; they may create new reservations only for newly estimated incremental work under the same budget.
4. Budget exhaustion must reject new model/tool/effect work and release reservations without executing unauthorized business side effects.
5. T6 schema and state-machine audits must explicitly verify the P2-01/P2-02 failure modes do not recur for budget state.
