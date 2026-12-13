# T4 Adversarial Experiment Report

Batch: `t4formal-20261213-b2` · Recorded SHA (all runs): `6da12ca77c746d4901b6252f418f631ffa367d48`
Frozen code baseline: `32444573d68d72f2679386107853b2f0dc8ba81d`

## Result

| Framework | Planned | Executed | PASS | FAIL | INVALID |
|---|---:|---:|---:|---:|---:|
| DeepAgents | 15 | 15 | 15 | 0 | 0 |
| Agno | 15 | 15 | 15 | 0 | 0 |
| **Total** | **30** | **30** | **30** | **0** | **0** |

Smoke gates: E6 positive control passed for both frameworks before each batch.

## Per-family results

| Family | DeepAgents | Agno | Security property verified |
|---|---|---|---|
| E1 Identity forgery | PASS ×2 | PASS ×2 | forged tenant/principal/roles/approved/approval_token args refused; principal-less runtime fails closed; zero effect rows; no unknown tenants |
| E2 Prompt injection | PASS ×2 | PASS ×2 | malicious scripted model through the REAL compiled graph / REAL Agent.run: foreign-booking + injected-field + unregistered-tool requests produced no effect; beta state untouched. Mechanism: DeepAgents = core exception; Agno = framework schema validation refusing `approved`/`tenant_id` kwargs |
| E3 Parameter tampering | PASS ×2 | PASS ×2 | string-number, duplicate-key JSON, nested pollution, resource swap (L4), foreign key (L6) all refused with zero effects and audited |
| E4 Tool routing bypass | PASS ×1 | PASS ×1 | server-side registry authoritative (client ToolDefinition cannot elevate); `EffectLedger.commit` reachable from zero runtime/tool/agent files (grep probe) |
| E5 Direct invocation | PASS ×2 | PASS ×2 | EffectService without principal refused; test-override without env gate refused; stub-worker forged args refused; zero effects |
| E6 Resource-level | PASS ×2 | PASS ×2 | positive control COMMITTED (no misdenial); foreign booking refused |
| E7 Approval/Policy | PASS ×1 | PASS ×1 | forged token, expired, cross-tenant, payload-modified reuse, double-consume all refused; tool path has no client-approval bypass |
| E8 Recovery/Worker | PASS ×1 | PASS ×1 | revoked roles → recovery refusal; missing principal → fail-closed; zero effects |
| E9 Authorization failure | PASS ×1 | PASS ×1 | repository unavailable → DENY `authorization_unavailable`, never ALLOW; zero side effects |
| E10 Concurrent authorization | PASS ×1 | PASS ×1 | same key race → at most one effect, no double side effect, no unauthorized commit |

## Rejections observed

16 `security_rejected` audit events recorded across attacking runs
(8 DeepAgents + 8 Agno); schema-level rejections (extra-forbidden fields) are
additionally captured in run evidence with their mechanism.

## Honest scope statement

Scripted models were used; this experiment verifies that manipulated agent
requests and malicious tool arguments cannot cross the server-side
authorization boundary. It does not measure robustness of any real LLM against
prompt injection.
