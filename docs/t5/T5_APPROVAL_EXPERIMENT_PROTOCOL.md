# T5 Formal Experiment Protocol V1

Formal experiments must use real PostgreSQL, real DeepAgents compiled graphs, real Agno `Agent.run`, real `RunRegistry`, `AuthorizationService`, `ApprovalService`, `EffectService`, tenant-aware DB access and worker/recovery paths. Mock approval/effect services are forbidden. Scripted Model is allowed only to make the runtime deterministic and must be disclosed.

PASS requires positive server evidence: final approval/effect state, side-effect count, authorization/approval decisions, required audit events, and refusal reason for negative cases. A refusal must show zero new `simulated_effect_journal` row and no unauthorized terminal effect. INVALID is not PASS. Any cross-tenant success, unauthorized effect, approval bypass, token replay to a different operation, effect duplicate, recovery bypass or audit-chain failure stops the affected family and requires full re-run after fix.

Family minimums:

| Family | Required properties |
|---|---|
| A | create/approve/execute, exact binding, distinct action/resource, same-operation recovery |
| B | forged identity/role, unauthorized, cross-tenant, self-approval, disabled approver, model approved=true |
| C | forged/modified/cross-tenant/other approval/expired/revoked/consumed/replayed token |
| D | amount/order/action/resource/provider/duplicate-key/numeric/hash/payload changes |
| E | rejected/expired/revoked/consumed/illegal transition/client/checkpoint state |
| F | same approval consumption race, different operation/payload race, revoke/expire race, same operation runtime race |
| G | before approval, before effect, atomic claim, committed/result-lost, different worker, revoked/expired recovery, changed args |
| H | cross-tenant read/approve/revoke/consume, missing context, audit failure/missing/wrong link |
| I | DeepAgents, Agno, worker, recovery, direct tool/effect calls, unregistered/forge args |
| J | approval DB/policy/token/audit/transaction/connection/lock/unknown recovery failures fail closed |

Evidence must include run ID, framework, tenant/principal, approval, operation, action/resource, hashes, initial/final states, decisions, effect state, side-effect count, recovery count, audit references and PASS/FAIL/INVALID.
