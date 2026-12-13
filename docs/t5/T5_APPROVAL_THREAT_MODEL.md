# T5 Approval Threat Model V1

## Assets

Approval request integrity, tenant scoping, token/digest secrecy, approver identity/role, policy decision, T2 operation binding and audit chain.

## Actors

| Actor | Trust |
|---|---|
| Scripted/real model | untrusted |
| Framework runtime | untrusted for identity/approval decisions |
| Client/tool caller | may submit approval ID/token; cannot declare role/state |
| Worker/recovery process | must rebuild trusted SecurityContext |
| PostgreSQL | enforces transaction, constraints, RLS |

## Attack controls

| Class | Controls |
|---|---|
| B1-B7 forged approver/role/self-approval/model approved | server SecurityContext, same tenant, policy role, requester != approver, no client state |
| C1-C8 token forgery/misbinding/lifecycle/replay | random token, digest-only storage, full binding, one-time atomic consumption |
| D1-D9 payload/resource/hash attacks | strict normalization, server hashes, rebuilt payload, atomic binding check |
| E1-E7 illegal state/client/checkpoint writes | DB terminal state machine, trigger, RLS, no approval state in checkpoint |
| F1-F6 concurrent consumption/payload races | unique approval-operation, conditional UPDATE, effect idempotency, same-transaction binding |
| G1-G8 crash/recovery | atomic approval+PENDING effect; replay validates original binding; context rebuilt |
| H1-H9 tenant/audit attacks | FORCE RLS, tenant-scoped updates, audit fail-closed |
| I1-I8 framework/worker/direct bypass | unified tool boundary; approval-required EffectService path; worker revalidation |
| J1-J8 infrastructure failures | no policy/failure => DENY; no audit => fail closed; no silent retry |

## Residual limitations

Test identities are harness-issued, not production IAM. Business effects are simulated and not supplier exactly-once. Scripted model integration does not prove real-LLM prompt-injection robustness. Framework-owned storage remains outside `atlas_eval` RLS; adapter/binding controls handle it as in T3/T4.
