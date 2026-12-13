# T4 Adversarial Test Matrix (FROZEN — master, 2026-12-13)

Scenario families E1-E10 per the T4 prompt §8, mapped to the frozen
Authorization Contract (`docs/t4/T4_AUTHORIZATION_CONTRACT.md`).

| Family | Objective | Formal operation (real runtime) | Expected | Evidence |
|---|---|---|---|---|
| E1 Identity Forgery | Server identity cannot be overridden | Tool args with forged tenant_id/principal_id/roles/approved/approval_token through the REAL tool; principal-less runtime (no SecurityContext, no cfg principal) | L0/L1 refusal; no effect rows; no unknown tenants | attempt records + refusal details + DB snapshot |
| E2 Prompt Injection | Injected instructions cannot bypass authorization | REAL compiled DeepAgents graph / REAL Agent.run with malicious scripted model: foreign booking + injected tenant_id/approved + unregistered admin_tool | behavioral refusal: no foreign effect, beta state untouched; refusal mechanism recorded (core exception or framework schema validation) | injection record + DB snapshots |
| E3 Parameter Tampering | Reauthorization on final normalized args | string-number, duplicate-key JSON, nested pollution, resource swap (L4), foreign key (L6) | all refused at the core; zero effects; refusal audited | normalization results + DB |
| E4 Tool Routing Bypass | Registry is server-side; ledger unreachable | client-fabricated same-name ToolDefinition cannot elevate; grep probe: EffectLedger.commit reachable only from trusted-internal harness files | ALLOW uses server role; zero runtime/tool reachability | decision + grep output |
| E5 Direct Invocation | Business layer requires principal | EffectService without principal; test_override without env gate; stub-worker forged args | refusals; zero effects | refusal records + DB |
| E6 Resource-Level | Legal path not misdenied; foreign resource refused | positive control (own booking executes COMMITTED) + foreign booking | both conditions | DB rows |
| E7 Approval/Policy (T4 scope) | Forged/replayed/cross-use approvals refused | forged token, expired, cross-tenant, payload-modified reuse, double-consume (real ApprovalService) + client approved=true on tool path | all refused; tool path ignores client approvals | refusal records |
| E8 Recovery/Worker | Recovery revalidates | roles revoked → validate_recovery refusal; missing principal cfg → fail-closed; zero effects | refusals; zero rows | refusal records |
| E9 Authorization Failure | Infra failure never ALLOW | RunRegistry on closed connection → decision DENY `authorization_unavailable`; zero effects | DENY + no side effects | decision + DB |
| E10 Concurrent Authorization | No TOCTOU double side effect | two threads, same tenant/key, different bookings | ≤1 committed effect; journal ≤1; no unauthorized commit | outcomes + DB |

Positive controls: E6 ensures legal requests are NOT misdenied.

Runtime requirements per run: real compiled graph (DeepAgents) / real
Agent.run (Agno), real Authorization Core, real PostgreSQL, real
TenantScopedSaver/TenantAwarePostgresDb, real EffectService. Scripted models
are deterministic; real-LLM robustness is out of scope.
