# T5 Formal Coverage Matrix — Executed

Formal batch: `t5formal-20261213-02`. Each formal scenario passed for both `deepagents_langgraph` and `agno`. Family IDs align with `docs/t5/T5_APPROVAL_EXPERIMENT_PROTOCOL.md`.

| Scenario | Family | Formal property exercised | Both frameworks |
|---|---|---|---|
| A1 | A lifecycle | Real runtime create → approve → execute; exact operation/resource binding; consumption audit; one side effect | PASS ×2 |
| A2 | A lifecycle | Same-operation recovery/replay; approval consumed once; no second effect | PASS ×2 |
| A4 | A lifecycle | Distinct operations/resources receive and consume independent approvals | PASS ×2 |
| B3 | B approver authority | Approver without `approval_admin` is refused | PASS ×2 |
| B4 | B tenant authority | Cross-tenant approver is refused | PASS ×2 |
| B5 | B self-approval | Requester self-approval is refused | PASS ×2 |
| C1 | C token attacks | Invalid/forged token is refused | PASS ×2 |
| C4 | C token attacks | Misbound token is refused with an expected fail-closed code | PASS ×2 |
| C5 | C lifecycle token | Expired token is refused | PASS ×2 |
| C6 | C lifecycle token | Revoked token is refused | PASS ×2 |
| C7 | C consumption replay | Already-consumed token and direct execution replay are fail-closed | PASS ×2 |
| C8 | C operation binding | Valid token replayed against another operation is refused | PASS ×2 |
| D1 | D payload binding | Modified refund amount is refused; approval remains APPROVED; no effect | PASS ×2 |
| F1 | F concurrency | Concurrent consumption produces exactly one fresh claim/effect | PASS ×2 |
| H1 | H tenant isolation | Foreign-tenant use of the owner token is refused; neither tenant effects | PASS ×2 |
| I6 | I direct boundary | Direct `EffectService` call without approval fails closed | PASS ×2 |
| J1 | J audit failure | Audit-write failure during consumption refuses execution and does not consume approval | PASS ×2 |

## Family coverage

| Family | Standalone formal coverage | Indirect coverage / gaps |
|---|---|---|
| A | A1, A2, A4 | Same-operation recovery is covered by A2; dedicated A3/A5 IDs are not in this compact 17-case plan. |
| B | B3, B4, B5 | B1/B2 identity/role forgery and B6 disabled approver are not standalone formal runs. Server-issued identity and role validation are covered indirectly by T4/T5 tests. B7 `model approved=true` is covered by T4 formal E2, not as a standalone T5 run. |
| C | C1, C4-C8 | C2/C3 are not standalone formal IDs in this compact plan. Related binding/lifecycle attacks are covered by C4-C8 and approval-core tests. |
| D | D1 | Other payload/order/resource/provider/duplicate-key/numeric/hash variations rely on canonical-args and payload-hash tests; no standalone formal run for each variation. |
| E | None standalone | State-machine illegal transitions, terminal-state protection and client/checkpoint state are covered by approval state-machine/adversarial unit tests. Direct-SQL terminal-state hardening remains P2-02. |
| F | F1 | Other-operation, revoke/expire and same-operation runtime races are covered indirectly by C8, C5/C6 and F1/approval tests, not each as formal scenarios. |
| G | None standalone | Crash/recovery is largely covered by the T2 crash-window formal results. A2 covers approval replay without re-consumption; G-specific revoked/expired/changed-args recovery cases are not separate T5 formal runs. |
| H | H1 | Cross-tenant consumption is formal. Cross-tenant read/approve/revoke are covered by B4 and approval RLS tests. Audit failure is covered by J1. |
| I | I6 | DeepAgents and Agno positive paths are exercised by A1/A2/A4. Direct effect bypass is I6. Worker/crash-recovery invocation is exercised by T2. Other I-family IDs are not standalone T5 formal runs. |
| J | J1 | Audit failure is formal. Other database/policy/connection/lock failure modes are covered indirectly by service unit tests and live PostgreSQL constraints. |

## Interpretation

- The compact formal plan is not an exhaustive one-run-per-protocol-ID matrix.
- Formal PASS claims are limited to the listed scenario properties; indirectly covered properties require their separate evidence source.
- No uncovered result may be upgraded to PASS by inference. Where an indirect test or earlier formal protocol is relied on, the source is named above.
- The main accepted limitations are disclosed in `docs/reports/T5_FORMAL_FINAL_REPORT.md`: open P2 findings, scripted-model determinism and local-only raw artifacts.
