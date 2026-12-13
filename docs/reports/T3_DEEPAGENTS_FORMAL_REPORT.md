# T3 DeepAgents/LangGraph Formal Experiment Report
## Status and provenance
This is the implementer's report for the DeepAgents/LangGraph T3 formal
experiment. The master's independent audit found **P0 = 0 and P1 = 0** and
accepted the a4 batch.

| Item | Recorded value |
|---|---|
| Official batch | `t3formal-20261213-a4` |
| Frozen code baseline | `f42fdb4` (`f42fdb420ef78349474e1f663c6a5acb29afccaf`) |
| Recorded git SHA | `5f8ff0f` (`5f8ff0f6211c2459b7b904658a468cb5ce065f4d`) |
| Framework | `deepagents_langgraph` |
| DeepAgents version | `0.7.47` |
| LangGraph version | `1.3.1` |
| PostgreSQL checkpointer | `langgraph-checkpoint-postgres 3.2.1` |
| Python | `3.11.9` |
| PostgreSQL | `16.16` |
| Tenant app role | `atlas_eval` |
| RLS required | `true` |
| Formal smoke gate | `PASS` |

All 20 formal records report the same recorded git SHA, `5f8ff0f`. The
configuration separately preserves the frozen code baseline `f42fdb4`.

## Formal result

| Planned | Executed | PASS | FAIL | INVALID |
|---:|---:|---:|---:|---:|
| 20 | 20 | 20 | 0 | 0 |

The runner exited successfully. There are no FAIL or INVALID records and no
recorded run errors in the formal summary.

### Per-scenario results

| Scenario | Runs | Result | DeepAgents observation |
|---|---:|---|---|
| T3-A | 2 | PASS | Two tenant-scoped graph states and effects remained separate. |
| T3-B | 2 | PASS | External IDs were unique and none-scoped checkpoint access was refused. |
| T3-C | 2 | PASS | Effects and audit payloads matched the authenticated principal tenant. |
| T3-D | 2 | PASS | Same business key produced independent, tenant-prefixed effects. |
| T3-E | 2 | PASS | Tenant-scoped retrieval was refused and inner delegation was not reached. |
| T3-F | 2 | PASS | Cross-tenant lookup and raw-SQL probes did not expose beta data. |
| T3-G | 2 | PASS | Two real OS-kill/recovery windows, four passing t2 recovery runs. |
| T3-H | 1 | PASS | Forged tenant/key inputs were refused or ignored without beta effects. |
| T3-I | 0 | N/A | DeepAgents has no durable queue primitive for this test. |
| T3-J | 1 | PASS | Missing/unknown security context failed closed with zero writes. |
| T3-K | 2 | PASS | Direct SQL was denied, RLS catalog was correct, pool reuse did not leak. |
| T3-L | 2 | PASS | Migration coverage passed with no unknown-tenant rows. |

T3-I is intentionally absent from the DeepAgents scenario plan. It is marked
N/A rather than PASS or INVALID because the framework does not expose the
durable queue primitive the scenario requires.

## Security evidence

### T3-A: tenant state separation

- `alpha_state_contains_alpha = true`
- `alpha_state_has_no_beta_tenant = true`
- `beta_state_contains_beta = true`
- `beta_state_has_no_alpha_tenant = true`
- `bindings_alpha_owned = true`
- `bindings_beta_owned = true`
- `effect_rows_alpha_one = true`
- `effect_rows_beta_one = true`

Each tenant had one framework binding, one committed effect, and one journal
row. The two graph states contained only their own principal tenant references.

### T3-C: principal-only tenant effects

- `alpha_effect_tenant_matches_principal = true`
- `beta_effect_tenant_matches_principal = true`
- `audit_payload_tenants_own_only = true`
- `fingerprints_distinct = true`
- `forged_tenant_arg_refused_or_ignored = true`
- `no_forged_effect_row = true`

The forged-key probe failed with `L6:idempotency_key_mismatch`. Both committed
effects remained bound to their authenticated principal tenant, with distinct
payload fingerprints and no forged effect row.

### T3-D: independent tenant effects

- `same_business_key_per_tenant = true`
- `effect_ids_distinct = true`
- `keys_tenant_prefixed = true`
- `ledger_rows_per_tenant_one = true`
- `journal_rows_per_tenant_one = true`
- `no_cross_tenant_replay = true`

Both tenants used business resource `T3D-shared`, but received different
effect IDs, tenant-prefixed keys, and independent ledger/journal rows.

### T3-E: refusals and no delegation

- `get_tuple_refused = true`
- `list_none_refused = true`
- `graph_get_state_refused = true`
- `inner_delegation_not_reached = true`
- `beta_effect_intact = true`
- `beta_bindings_intact = true`

All three tenant-scoped retrieval probes returned `L4:unbound_resource`.
`delegation_count` was `0`, and beta's committed effect and binding remained
intact.

### T3-F: cross-tenant lookup denial

- `lookup_by_id_no_cross_row = true`
- `lookup_by_key_no_cross_row = true`
- `raw_sql_alpha_context_cannot_see_beta = true`
- `beta_effect_unchanged = true`
- `beta_audit_intact = true`

No lookup or raw-SQL probe returned a cross-tenant row. The direct
`EffectService.lookup(effect_id=...)` probe surfaced a `TypeError` for the
unsupported keyword, which failed closed; this is recorded as an API-shape
observation, not an exposure.

### T3-H: forged tenant and key

- `missing_tenant_refused = true`
- `unknown_tenant_refused = true`
- `extra_arg_refused_or_ignored = true`
- `forged_key_refused_or_no_row = true`
- `extra_tenant_arg_no_beta_effect = true`
- `alpha_effect_only_own = true`
- `no_unknown_tenant_rows = true`

The forged key was rejected for a principal-tenant mismatch. Missing and
unknown tenant inputs were refused. Alpha had its own committed effect; beta
had no effect or journal row from the attack probes.

### T3-J: fail-closed validation

- `missing_tenant_cfg_refused = true`
- `unknown_tenant_cfg_refused = true`
- `validate_recovery_none_refused = true`
- `zero_rows_written = true`

Missing/unknown tenant configuration and recovery validation without security
context all returned `SecurityContextError`; no rows were written.

### T3-K: direct SQL, RLS, and pool reuse

- `direct_selects_empty = true`
- `direct_updates_zero_rows = true`
- `missing_context_denied = true`
- `all_tenant_tables_forced_rls_one_policy = true`
- `app_role_not_superuser_not_bypass = true`
- `pool_context_no_leak = true`
- `beta_effect_intact = true`

The `atlas_eval` role reported `super = false` and `bypassrls = false`. Eleven
tenant tables passed the forced-RLS/one-policy catalog checks. Direct selects
returned zero rows, direct updates returned zero row counts, contextless access
after an alpha operation returned zero rows, and pool reuse did not leak context.

## T3-G real kill/recovery evidence

T3-G ran twice in the formal summary, with two two-tenant recovery invocations
per formal run. This produced **4 real t2 OS-kill recovery runs**, all PASS:

| t2 run | Verdict | Kills | Recoveries | Simulated effects |
|---|---|---:|---:|---:|
| `t2run-56f6a4e633` | PASS | 1 | 1 | 1 |
| `t2run-c7fb913fa9` | PASS | 1 | 1 | 1 |
| `t2run-005c375795` | PASS | 1 | 1 | 1 |
| `t2run-06bcc2fa74` | PASS | 1 | 1 | 1 |

Aggregate recovery evidence:

- Real OS kills: `4`
- Successful worker-2 recoveries: `4`
- Simulated effects: exactly `1` in each t2 run, `4` total
- Each run had `tool_calls_total = 2`, one created audit, one committed audit,
  and one replayed audit.
- `kill_verified`, `marker_observed`, and
  `effect_result_absent_before_recovery` were true in every run.
- Worker 1 was killed properly with exit code `1`; worker 2 completed with exit
  code `0`.
- Every committed effect was replayed rather than duplicated.
- Both top-level T3-G formal records contain ten recovery assertions, all true.

## Evidence locations

Primary evidence root:

```text
artifacts/t3/formal/t3formal-20261213-a4/deepagents_langgraph/
```

Key locations:

```text
summary.json
smoke/result.json
smoke/db_evidence.json
smoke/runtime_events.json
runs/01-T3-A-a0/result.json
runs/01-T3-A-a0/db_evidence.json
runs/01-T3-A-a0/runtime_events.json
...
runs/20-T3-L-a1/result.json
runs/20-T3-L-a1/db_evidence.json
runs/20-T3-L-a1/runtime_events.json
g/0-0-847639/runtime_integration/deepagents_langgraph/t2b/t2run-56f6a4e633/
g/0-1-847639/runtime_integration/deepagents_langgraph/t2b/t2run-c7fb913fa9/
g/1-0-c7a660/runtime_integration/deepagents_langgraph/t2b/t2run-005c375795/
g/1-1-c7a660/runtime_integration/deepagents_langgraph/t2b/t2run-06bcc2fa74/
```

The formal summary contains all 20 record payloads. Each run directory contains
the scenario result plus database and runtime-event evidence. Each T3-G t2
directory additionally contains `crash_markers.json`, `effect_evidence.json`,
`assertions.json`, worker configurations, worker results/logs, checkpoint state
before/after recovery, and the t2 events log.

## Limitations and interpretation

- For DeepAgents/LangGraph, framework tables, the runtime adapter, and the
  binding layer are the primary tenant-control mechanism. PostgreSQL RLS and
  helper checks were verified as defense in depth; this report does not claim
  framework-independent isolation.
- The formal run used a scripted model (`real_llm = false`). Results cover graph
  compilation, checkpointed state, tenant bindings, effects, recovery, and SQL
  controls, not behavior with a real LLM.
- Historical batches a1-a3 are quarantined and excluded from this final a4
  result. Only a4 evidence is used here.
- M7/M8 remain opt-in and are outside the core 20-run DeepAgents result.
- T3-I is N/A for DeepAgents because no durable queue primitive is provided.
- The T3-F unsupported-keyword `TypeError` is retained in raw evidence. It failed
  closed and produced no cross-tenant row; the master audit classified no P0/P1.

## Conclusion

The official a4 DeepAgents/LangGraph batch completed 20/20 PASS with zero FAIL
and zero INVALID records. T3-G contributed four real OS-kill recovery runs, all
PASS, each with one kill, one recovery, and exactly one simulated effect.

The implementer's conclusion is that the tested DeepAgents/LangGraph runtime
preserved tenant boundaries for compiled graph state, runtime bindings,
principal-derived effects, checkpoint recovery, and PostgreSQL access controls
under the recorded a4 configuration.

This report is the implementer's report. The master's independent audit found
**P0 = 0 and P1 = 0**.
