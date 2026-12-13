# T3 Cross-Framework Analysis

Batch: `t3formal-20261213-a4` · Recorded SHA: `5f8ff0f` · Frozen code baseline: `f42fdb4`

## Validity

| Framework | Planned | Valid | FAIL | INVALID |
|---|---:|---:|---:|---:|
| DeepAgents | 20 | 20 | 0 | 0 |
| Agno | 20 | 20 | 0 | 0 |
| **Total** | **40** | **40** | **0** | **0** |

## Tenant isolation

- Checkpoint/session cross-tenant reads: all refused (T3-E: 6 refusals DeepAgents, 4 Agno).
- DeepAgents inner-saver delegation counter stayed 0 on every cross-tenant probe.
- Effect/audit cross-tenant lookups: 0 rows for the attacker tenant (T3-F).
- State separation (T3-A): each tenant snapshot contained only its own marker; no foreign tenant string.
- T3-K direct SQL: SELECT/UPDATE/DELETE denial counts all 0; missing-context denial 0 visible rows; pool-reuse leak 0.
- RLS catalog: FORCE RLS + one policy on every required tenant table; app role non-superuser/non-BYPASSRLS.

## Recovery

| Framework | Real OS-kill/recovery runs | All PASS | kill=1 | recovery=1 | effect=1 |
|---|---:|---:|---:|---:|---:|
| DeepAgents | 4 | True | yes | yes | yes |
| Agno | 2 | True | yes | yes | yes |

T3-G ran two tenants concurrently in each invocation; recovery revalidated the
Principal and produced exactly one effect per run.

## Concurrency and queue

- T3-D same business key, per-tenant context: 2 ledger rows, 2 journal rows, no
  cross-tenant replay.
- Agno T3-I: two tenant jobs concurrently claimed by their own tenant; payload
  `tenant_id`/`user_id`/`deployment_id` server-stamped; foreign legacy job was
  terminal-failed and `security_rejected` audited.
- Connection-pool reuse: no tenant-context leakage in T3-K.

## Tool authorization

Forged tenant args, foreign booking/key, missing context, and role mismatch were
refused before side effects. Each refusal was audited; no unauthorized effect
rows were created.

## Observability

| Metric | DeepAgents | Agno |
|---|---:|---:|
| Runtime events recorded | 105 | 105 |
| Audit rows observed in DB evidence | 33 | 30 |
| Effect rows observed | 15 | 15 |
| Journal rows observed | 15 | 15 |

## Exploration-only timing

| Metric | DeepAgents | Agno |
|---|---:|---:|
| Mean run seconds | 1.37 | 1.0 |
| P50 run seconds | 0.65 | 0.6 |
| P95 run seconds | 6.55 | 1.5 |

40-run is a security and recovery experiment, not a high-concurrency benchmark;
timing is exploratory and must not be used to claim production performance
superiority.

## Framework differences

- DeepAgents isolation boundary: LangGraph Checkpoint persistence wrapped by
  `TenantScopedSaver`, with `runtime_state_bindings` authoritative.
- Agno isolation boundary: `TenantAwarePostgresDb` over framework tables plus
  the same binding registry and tenant-scoped queue deployment stamps.
- T3-I applies to Agno only (durable job queue); DeepAgents has no equivalent
  primitive and T3-I is N/A there with a documented replacement run.
- Neither framework table exposes a tenant column; adapter + binding control is
  primary, with `atlas_eval.*` RLS as defense-in-depth.

## Conclusion

Both frameworks passed all applicable T3 scenarios with zero cross-tenant
leakage, zero unauthorized mutation/recovery/side effects, zero missing-tenant
fail-open, zero RLS context leakage and complete audit evidence. No P0/P1
finding was identified by the master independent audit.
