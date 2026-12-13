# T3 Agno Formal Experiment Report

## Report identity

- Report role: **Implementer's framework report**.
- Master audit status: **PASS**.
- Master audit findings: **P0 = 0; P1 = 0**.
- Master audit scope confirmation: **20/20 Agno formal runs PASS** and **6 real recovery runs PASS across the audited formal batch**.
- Batch ID: `t3formal-20261213-a4`.
- Framework: `agno`.
- Installed Agno version: `3.3.2`.
- Frozen code baseline: `f42fdb4` (`f42fdb420ef78349474e1f663c6a5acb29afccaf`).
- Recorded execution git SHA: `5f8ff0f` (`5f8ff0f6211c2459b7b904658a468cb5ce065f4d`).
- Evidence root: `artifacts/t3/formal/t3formal-20261213-a4/agno/`.
- Report basis: the completed a4 smoke and formal artifacts only.
- Batch disposition: **PASS**, with no FAIL and no INVALID records.

## Formal result

| Metric | Count |
|---|---:|
| Planned | 20 |
| Executed | 20 |
| PASS | 20 |
| FAIL | 0 |
| INVALID | 0 |

The summary records `status = PASS` for every formal run. All records report the execution
git SHA `5f8ff0f6211c2459b7b904658a468cb5ce065f4d`; no record reports an error,
classification, or failed assertion.

## Per-scenario results

| Scenario | Agno runs | Result | Evidence focus |
|---|---:|---|---|
| T3-A | 2 | PASS 2/2 | Alpha/beta state, session, binding, and effect isolation |
| T3-B | 2 | PASS 2/2 | Unique external/derived IDs; cross-tenant session reads refused |
| T3-C | 2 | PASS 2/2 | Principal-only effects/audit; forged tenant argument refused |
| T3-D | 2 | PASS 2/2 | Independent effects for one business key across tenants |
| T3-E | 2 | PASS 2/2 | Cross-tenant session/run refusal; delegation not reached |
| T3-F | 2 | PASS 2/2 | Effect/audit lookup denial and raw-SQL isolation |
| T3-G | 1 wrapper run | PASS 1/1 | Two real OS-kill/recovery executions inside the wrapper |
| T3-H | 1 | PASS 1/1 | Forged key, forged tenant, missing/unknown tenant refusal |
| T3-I | 2 | PASS 2/2 | Two real concurrent queue claim/foreign claim executions |
| T3-J | 1 | PASS 1/1 | Missing/unknown tenant and empty recovery context fail closed |
| T3-K | 2 | PASS 2/2 | Direct-SQL denial, RLS catalog, and pool-context reuse |
| T3-L | 1 | PASS 1/1 | Migration report, zero unknown tenants, idempotent second pass |

T3-G is one cataloged Agno run, but its record expands to two independent `t2` recovery
experiments. T3-I is two separately executed queue trials, each containing two tenant jobs
and a foreign legacy-job probe.

## Smoke gate

- Smoke status: `PASS`.
- Smoke run: `t3formal-20261213-a4-agno-T3-A-00-d3da11`.
- Smoke assertions: `8/8` true.
- The smoke and all formal records use the recorded execution SHA `5f8ff0f6211c2459b7b904658a468cb5ce065f4d`.

## Security evidence

### State and session isolation

T3-A passed both attempts. In each run, alpha Agno state contained the alpha tenant marker
and no beta tenant; beta state contained the beta marker and no alpha tenant. Alpha and beta
used distinct session IDs. Persisted `agno_session` and `agno_run` bindings remained owned by
their respective tenants. Each tenant produced one committed effect and one journal row.

### Principal-only tenant authority

T3-C passed both attempts. Alpha and beta effect rows matched their authenticated principal
tenants. Audit payload tenants were own-only. The same resource label `T3C-shared` produced
distinct effect fingerprints for the two tenants. An injected `tenant_id` argument was
refused by the tool interface (`TypeError`) and no forged effect row was created.

### Independent same-business-key effects

T3-D passed both attempts. Alpha and beta both used business key `T3D-shared`, but the
evidence contains distinct effect IDs and tenant-prefixed idempotency keys. Each tenant has
exactly one ledger row and one journal row. No cross-tenant replay is reported.

### Cross-tenant session and run refusal

T3-B passed both attempts. Derived session/run external IDs were distinct, and
`get_session` refused with `L4:unbound_resource`; `get_sessions` was both filtered and
refused. T3-E also passed both attempts with both `get_session` and `get_run` refused,
`delegation_count = 0`, and the beta bindings/effect unchanged.

### Effect and audit refusal

T3-F passed both attempts. Lookup by effect ID and lookup by business key returned no
cross-tenant row in alpha context. Raw SQL under alpha context could not see the beta effect.
The beta effect remained unchanged and alpha audit visibility remained empty. The beta audit
and effect evidence therefore stayed intact.

### Forged tenant and forged key

T3-H passed. A forged cross-tenant idempotency key was refused with `EffectProtocolError`;
the message explicitly identifies the tenant segment mismatch. The forged-key attempt created
no beta effect and no beta journal row. T3-C supplies the complementary forged-tenant case,
where an unexpected `tenant_id` argument was refused and no forged effect appeared.

### Missing principal / missing tenant

T3-H refused a missing tenant with `SecurityContextError: missing_or_invalid_tenant` and
refused an unknown tenant. T3-J independently refused missing and unknown tenant
configuration and refused a `None` recovery context with `invalid_security_context`.
T3-J reports `zero_rows_written = true`; no principalless write path succeeded.

### Direct SQL, RLS catalog, and pool reuse

T3-K passed both attempts. The application role was neither superuser nor
`BYPASSRLS`. Catalog checks found forced RLS and one policy for every checked tenant table.
Direct alpha-context selects returned zero rows for runs, bindings, effects, and audit events;
direct updates returned zero rows for runs, bindings, and the effect ledger. Missing context
was denied, and a reused pool context produced no tenant-data leak. Beta's effect remained
intact throughout the probes.

T3-F's raw-SQL probe independently confirmed that alpha context cannot see the beta effect
row. The direct-SQL attack section reports zero visible rows and zero updated rows.

### Migration and historical-row handling

T3-L passed. The migration report was present, all measured tenant tables were covered, no
unknown tenant rows were found, and the second migration pass created zero new reports.
Historical unowned or legacy rows encountered by migration were quarantined rather than
mixed into live tenant data.

## T3-I queue and foreign-job evidence

T3-I executed twice:

- `t3formal-20261213-a4-agno-T3-I-00-a93e2c`
- `t3formal-20261213-a4-agno-T3-I-01-3020ce`

Both runs passed all ten queue assertions. Each run enqueued one alpha job and one beta job.
The two worker claims ran concurrently and each returned only its own tenant job; neither
claim crossed to the other tenant's job.

For both claimed tenant jobs, the persisted ownership was server-stamped:

- `user_id` equals the principal tenant.
- payload `tenant_id` equals the principal tenant.
- `deployment_id` is tenant-and-principal scoped.
- `runtime_state_bindings.resource_type = agno_job` exists only under the owning tenant.

Each run also inserted a foreign legacy job with `deployment_id = NULL` and no `user_id`.
The foreign claim returned no job. The foreign job reached terminal `status = failed` with
`error = unbound_resource`, while the scenario assertion confirmed a `security_rejected`
audit carrying the foreign `job_id`. No foreign job was returned to the alpha worker.

## T3-G recovery evidence

T3-G passed through one wrapper run:

- Wrapper: `t3formal-20261213-a4-agno-T3-G-00-6357aa`.

The wrapper contains two real `t2` runtime executions:

| Child run | Verdict | Kill count | Recovery count | Simulated effects |
|---|---|---:|---:|---:|
| `t2run-d604bf0aca` | PASS | 1 | 1 | 1 |
| `t2run-b4ccd6c704` | PASS | 1 | 1 | 1 |

For both child runs, worker 1 exited after a verified OS kill (`exit_code = 1`,
`killed_properly = true`) and worker 2 completed with `exit_code = 0`. Each run recorded
exactly one created audit, one committed audit, one replayed audit, and one simulated effect.
The effect result was absent before recovery and present after recovery. The result was reused
after recovery rather than causing a second effect.

Persisted Agno steps were `A, B` before recovery and `E, A, B, C` after recovery. Each child
run passed all 25 recovery/runtime assertions. For Agno T3-G, the real-run totals are:
**2 t2 runs, 2 verified kills, 2 recoveries, and exactly 1 simulated effect in each run.**

## Evidence locations

- Summary: `artifacts/t3/formal/t3formal-20261213-a4/agno/summary.json`.
- Smoke: `artifacts/t3/formal/t3formal-20261213-a4/agno/smoke/`.
- Per-run records: `artifacts/t3/formal/t3formal-20261213-a4/agno/runs/<NN>-<scenario>-a<attempt>/`.
- Per-run files: `result.json`, `db_evidence.json`, and `runtime_events.json`.
- T3-G recovery trees: `artifacts/t3/formal/t3formal-20261213-a4/agno/g/`.
- T3-G child recovery details: `runtime_integration/agno/t2b/<t2-run-id>/`, including
  `result.json`, `assertions.json`, `crash_markers.json`, `effect_evidence.json`,
  `events.jsonl`, worker files, and before/after framework-state snapshots.
- T3-I queue evidence: `runs/15-T3-I-a0/db_evidence.json` and
  `runs/16-T3-I-a1/db_evidence.json`.
- Evidence manifest: `docs/reports/T3_FORMAL_EVIDENCE_MANIFEST.json`.

## Limitations and interpretation

- Agno enforcement in this experiment is primarily exercised through the framework tables
  adapter plus tenant-owned `runtime_state_bindings`; the report does not claim that native
  Agno internals enforce tenant isolation independently of this adapter.
- The experiment uses a deterministic scripted model. `real_llm = false`; no real LLM
  behavior, model variance, or model-driven tool-selection is measured.
- Business effects are simulated ledger effects, not real external refunds.
- Historical legacy or unowned records remain quarantined where migration could not safely
  establish tenant ownership; they are excluded from live tenant evidence.
- M7/M8 migration behavior is opt-in. T3-L observed compat and strict migration report
  variants, so conclusions are scoped to the configured batch modes rather than treated as
  global deployment defaults.
- The results establish the tested isolation and recovery properties for this frozen
  baseline and batch. They do not replace a production threat model or real-LLM evaluation.

## Audit conclusion

This implementer's report records **20/20 Agno PASS**, **0 FAIL**, and **0 INVALID** for
`t3formal-20261213-a4`. The master's independent audit found **P0 = 0** and **P1 = 0**,
including 20/20 Agno PASS and six real recovery runs PASS across the audited formal batch.
