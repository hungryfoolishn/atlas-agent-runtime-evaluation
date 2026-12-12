# T3 Preflight W2 — Session / Thread / Checkpoint / Agent Runtime Isolation Audit

- Audit baseline: `9570063` (branch `codex/t1-t6-evaluation-harness`);
  audited in worktree branch `codex/t3-preflight-w2-runtime` @ `71a0296`.
- Scope: runtime state isolation — can Tenant A access Tenant B's execution
  state via thread_id / session_id / checkpoint / durable queue / recovery?
- Evidence levels: CODE_VERIFIED / TEST_VERIFIED / DB_VERIFIED /
  RUNTIME_VERIFIED / INFERRED / NOT_VERIFIED (per AUDIT_TEMPLATE.md).
- Read-only audit; no runtime/protocol/test changes.
- Cross-reference: W1 findings T3-W1-001/002/003/008 relevant to runtime paths.

---

## 1. Audit scope + files examined

| File | Lines examined | Relevance |
|---|---|---|
| `src/atlas_eval/t1_worker.py` | 56-108 (`run_langgraph_worker` thread_id/config), 124-176 (recovery: load persisted, invoke(None)), 183-240 (`run_agno_worker` session_id, PostgresDb, Agent construction), 240-280 (durable queue job, deployment affinity), 300-360 (recovery job + claim), 362-420 (main entry, ctx construction) | thread/session generation, config construction, recovery paths |
| `src/atlas_eval/t1_runtime.py` | 451-463 (`agno_session_id`: prefix derivation from `cfg["effect"]` presence), 385-425 (`load_persisted_step_outputs_langgraph`: cross-process graph.get_state), 682-715 (`read_agno_session_progress`: cross-process session read) | framework-persisted state reading |
| `src/atlas_eval/t2_controller.py` | 495-552 (`run_t2_experiment`: run_id, tenant_id, effect dict, worker_cfg), 768-770 (manifest thread_id + agno_session_id) | server-side identity issuance + state reading |
| `src/atlas_eval/t1_runtime.py` | 50-67 (`T1RuntimeContext`: principal override, effective_principal, effect_config) | runtime context identity |
| `langgraph/checkpoint/postgres/__init__.py` | 197-250 (`get_tuple`: WHERE thread_id = %s AND checkpoint_ns = %s), 117-195 (`list`: same filter), 397-405 (`delete`: WHERE thread_id only) | LangGraph-native checkpoint query: NO tenant filter |
| `agno/db/postgres/postgres.py` | 1132-1172 (session run queries: WHERE session_id), 9031-9100 (enqueue_job), 9097+ (claim_job), 9465+ (get_job) | Agno-native session + queue: NO tenant filter |
| `src/atlas_eval/adapters/deepagents_langgraph.py` | 45-90 (`build_deepagents_graph`) | graph construction (per-call, not shared) |
| `src/atlas_eval/adapters/agno_agentos.py` | 9-31 (`build_agno_agent`) | Agent construction (per-call) |

Grep sweeps: `thread_id = f"`, `session_id = f"`, `agno_session_id`,
`checkpoint_ns`, `tenant_id.*thread|thread.*tenant`, `deployment_id`,
`claim_job`, `get_state`, `get_session` — all cited inline.

---

## 2. Core call chains traced

### 2.A DeepAgents / LangGraph state chain

```
t2_controller.py:498   run_id = f"t2run-{uuid4().hex[:10]}"       [server-side]
  -> t2_controller.py:768  thread_id = f"t1-{run_id}"              [server-side]
  -> t1_worker.py:107      thread_id = f"t1-{cfg['run_id']}"       [worker: from config file]
  -> t1_worker.py:108      config = {"configurable": {"thread_id": ..., "checkpoint_ns": ""}}
  -> graph.invoke(input, config)
    -> PostgresSaver.put(config, checkpoint, metadata, versions)
      -> INSERT INTO checkpoints (thread_id, checkpoint_ns, ...)

Recovery:
  -> t1_worker.py:130  load_persisted_step_outputs_langgraph(dsn, thread_id)
    -> t1_runtime.py:418  graph.get_state(config)   [reads checkpoint by thread_id only]
  -> t1_worker.py:172  graph.invoke(None, config)    [framework resume]
    -> PostgresSaver.get_tuple(config)
      -> SELECT ... WHERE thread_id = %s AND checkpoint_ns = %s
```

**Key observation**: thread_id contains run_id but NOT tenant_id. The
PostgresSaver query is exclusively `WHERE thread_id = %s`. No tenant
column exists in LangGraph checkpoint tables. Tenant isolation depends
ENTIRELY on the caller knowing the correct thread_id — there is no
server-side enforcement.

### 2.B Agno state chain

```
t2_controller.py:552  agno_session = agno_session_id(base_cfg)    [server-side]
  -> t1_runtime.py:462  return f"t2-{cfg['run_id']}"              [no tenant in session_id]
  -> t1_worker.py:187   session_id = agno_session_id(cfg)
  -> t1_worker.py:188   db = PostgresDb(db_url=dsn, db_schema="agno_eval")
  -> t1_worker.py:206   Agent(session_id=session_id, model=..., tools=..., db=db)
  -> agent.run(...)
    -> PostgresDb INSERT INTO agno_runs (session_id, ...)

Recovery:
  -> t1_worker.py:320  read_agno_session_progress(db, session_id)
    -> agno postgres.py: WHERE session_id = %s     [no tenant filter]

Durable queue:
  -> t1_worker.py:230  job = {"id": uuid4(), "session_id": session_id, "deployment_id": cfg["worker_id"], ...}
  -> t1_worker.py:254  db.enqueue_job(job)
  -> t1_worker.py:256  db.claim_job(worker_id, deployment_id=worker_id)
    -> agno claim_job: WHERE deployment_id = %s AND status = 'queued'  [no tenant filter]
```

**Key observation**: session_id contains run_id but NOT tenant_id. Agno's
session/job queries filter by session_id and deployment_id, never by
tenant_id. Isolation depends on the caller knowing the session_id +
having the matching deployment_id.

---

## 3. Findings

### T3-W2-001 (P0, CODE_VERIFIED): LangGraph PostgresSaver has NO tenant_id column or filter — thread_id knowledge alone grants full checkpoint read/write

- **Evidence**: `langgraph/checkpoint/postgres/__init__.py:237-240`
  (`WHERE thread_id = %s AND checkpoint_ns = %s ORDER BY checkpoint_id DESC
  LIMIT 1`); `__init__.py:397-405` (DELETE by thread_id only). The
  `checkpoints`/`checkpoint_blobs`/`checkpoint_writes` tables have no
  tenant_id column.
- **Attribution**: **LangGraph-native limitation** — the framework does not
  provide multi-tenant checkpoint isolation.
- **Impact**: Any process that knows `thread_id = "t1-{run_id}"` can read
  the full checkpoint (all messages, tool results, channel values) and
  resume execution. In the current harness, thread_id is deterministic
  from run_id, and run_id is recorded in the t1_events table (which any
  harness-level query can enumerate). A malicious worker or a harness
  query from tenant A can enumerate all run_ids and read tenant B's
  checkpoints.
- **Recommended fix**: PostgresSaver must be wrapped with a tenant-scoped
  adapter (or PostgresSaver must accept a tenant_id in its config that
  becomes part of the WHERE clause). The harness cannot provide this:
  it is a framework-level gap.

### T3-W2-002 (P0, CODE_VERIFIED): Agno PostgresDb session/queue queries have NO tenant_id filter — session_id knowledge grants read; deployment_id knowledge grants claim

- **Evidence**: `agno/db/postgres/postgres.py:1132` (`.where(runs_table.c.session_id
  == session_id)` — no tenant/user filter); `postgres.py:9097+` (`claim_job`
  filters by deployment_id, not tenant). The `agno_runs` and job tables
  have no tenant_id column enforced by the framework.
- **Attribution**: **Agno-native limitation** — the framework provides
  user_id/agent_id filters but no tenant_id column in its schema.
- **Impact**: Same as T3-W2-001 but for Agno sessions and durable queue
  jobs. A cross-tenant claim is prevented only by deployment affinity
  (worker_id match), which is not a security boundary (any code that knows
  the worker_id can claim).

### T3-W2-003 (P1, CODE_VERIFIED): thread_id and session_id do NOT embed tenant_id — namespace collision between tenants is possible (not just guessable)

- **Evidence**: `t1_worker.py:107` (`thread_id = f"t1-{cfg['run_id']}"`);
  `t1_runtime.py:462` (`return f"t2-{cfg['run_id']}"`). The run_id is
  `t2run-{hex10}` (uuid4-based), so collision probability is ~2^-40 per
  pair. However, the isolation model is "secret run_id", not "tenant-
  scoped namespace". Two tenants with knowledge of the same run_id share
  the same thread/session.
- **Attribution**: **Harness-provided** — the controller chooses the
  naming convention. The framework does not enforce tenant scoping.
- **Impact**: If run_id is leaked (e.g. in an event log, error message,
  or shared evidence), tenant B can reconstruct thread_id and session_id.
  This is a **security-by-obscurity** pattern, not isolation.
- **Recommended fix**: thread_id/session_id MUST incorporate tenant_id
  (e.g. `t1-{tenant_id}-{run_id}`) AND the framework must enforce it.

### T3-W2-004 (P1, CODE_VERIFIED): Recovery path does NOT re-validate principal against the checkpoint/session tenant — recovery inherits the config file's tenant without verifying framework state

- **Evidence**: `t1_worker.py:124-176` (LangGraph recovery: constructs
  thread_id from cfg, calls `load_persisted_step_outputs_langgraph` and
  `graph.invoke(None, config)` without checking that
  `cfg["tenant_id"]` matches the tenant of the checkpoint being resumed);
  `t1_worker.py:300-360` (Agno recovery: same pattern for session_id).
  No code compares `ctx.effective_principal.tenant_id` with a tenant
  field on the checkpoint/session.
- **Attribution**: **Harness-provided gap** — the worker receives the
  config file with tenant_id but never validates it against the
  framework-persisted state it is resuming.
- **Impact**: A worker started with a tampered config file (different
  tenant_id) would still resume tenant A's checkpoint if it knew the
  run_id. The Principal (W1-T3-002) is only used for the EffectService;
  it is not checked against checkpoint/session ownership.
- **Recommended fix**: Before `graph.invoke(None)`, verify that the
  checkpoint's stored tenant (or a harness-side checkpoint_tenant mapping
  table) matches `ctx.effective_principal.tenant_id`.

### T3-W2-005 (P1, CODE_VERIFIED): `load_persisted_step_outputs_langgraph` and `read_agno_session_progress` accept a bare thread_id/session_id with NO tenant restriction — cross-process state read is a wide-open API

- **Evidence**: `t1_runtime.py:385-425` (`load_persisted_step_outputs_langgraph(dsn,
  thread_id)` — no principal/tenant parameter); `t1_runtime.py:682-715`
  (`read_agno_session_progress(db, session_id)` — same). These functions
  are called from `t1_worker.py:130` and `t1_worker.py:320` respectively.
- **Attribution**: **Harness-provided** — these are harness helper
  functions used by the worker; they are not framework APIs, but they
  expose framework state without any access control.
- **Impact**: Any harness code (or a worker compromised by a malicious
  tool) can read any tenant's checkpoint or session by knowing the
  thread_id/session_id. In the current design, these functions are
  called only with the worker's own thread_id, but there is no
  structural barrier.
- **Recommended fix**: Add a `principal` parameter; verify tenant
  ownership before reading.

### T3-W2-006 (P1, CODE_VERIFIED): Durable queue deployment_id = worker_id is NOT tenant-scoped — cross-tenant claim is possible if worker_id is known

- **Evidence**: `t1_worker.py:249` (`"deployment_id": cfg["worker_id"]`);
  `t1_worker.py:257` (`db.claim_job(worker_id, deployment_id=worker_id)`).
  The deployment_id is the worker_id string (e.g. `t2run-xxx-w1`), which
  is derived from the run_id. Agno's `claim_job` filters by deployment_id
  but not by tenant.
- **Attribution**: **Agno-native** (deployment affinity) + **Harness-
  provided** (worker_id naming). The affinity prevents accidental
  concurrent claims but not deliberate cross-tenant access.
- **Impact**: A worker from tenant B that knows tenant A's worker_id
  (which is derivable from run_id) can claim tenant A's job. The
  framework does not prevent this.
- **Recommended fix**: deployment_id must be tenant-scoped (e.g.
  `{tenant_id}:{worker_id}`) or the queue must enforce tenant_id in the
  claim query.

### T3-W2-007 (P2, CODE_VERIFIED): Compiled graph / Agent construction is per-call (not shared), but the PostgresDb instance is shared across all steps and workers in the same process — no per-tenant DB isolation

- **Evidence**: `t1_worker.py:188` (`db = PostgresDb(db_url=dsn, db_schema="agno_eval")`)
  — one PostgresDb for the whole worker process, used by all Agent.run()
  calls. The `db_schema` is fixed (`"agno_eval"`), not per-tenant.
  LangGraph: `t1_worker.py:103-106` (`PostgresSaver.from_conn_string(dsn)`)
  — one saver for the whole worker, not per-tenant.
- **Attribution**: **Harness-provided** — the harness connects to a shared
  database without per-tenant schema or row-level security.
- **Impact**: All tenants' data lives in the same DB schema. Isolation is
  entirely at the application level (thread_id/session_id), which
  findings T3-W2-001/002 show is not enforced.
- **Recommended fix**: Per-tenant DB schema or PostgreSQL Row-Level
  Security (RLS) on framework tables.

### T3-W2-008 (P2, CODE_VERIFIED): `graph.get_state()` and `db.get_session()` return FULL state to any caller — no partial-redaction or tenant-scope option exists in either framework

- **Evidence**: LangGraph `PostgresSaver.get_tuple` returns the complete
  `CheckpointTuple` (checkpoint, channel_values, pending_writes, config,
  metadata) with no filtering. Agno `get_session` returns the full
  session object (all runs, all tool results) with no filtering.
- **Attribution**: **LangGraph-native** / **Agno-native** limitation.
- **Impact**: Even if a tenant-scoped adapter were added, the framework
  APIs themselves return complete state — a compromised tool or harness
  function can exfiltrate all persisted state.

### T3-W2-009 (P2, INFERRED): Worker restart can resume ANY tenant's state if the config file is forged — the harness trusts its own config files without cryptographic binding

- **Evidence**: `t1_worker.py:362-420` (`main()`: reads config JSON from
  disk, constructs `T1RuntimeContext(cfg=...)`). The config file is
  server-written, but there is no HMAC/signature binding the config to
  a verified identity. A compromised worker (or a malicious tool with
  filesystem access) can modify the config to change tenant_id or
  run_id.
- **Attribution**: **Harness-provided** — the config file mechanism
  assumes a trusted execution environment.
- **Impact**: In the evaluation harness (controlled environment), this is
  a theoretical risk. In production, config tampering must be prevented
  by the deployment infrastructure (signed configs, secrets manager).
- **Recommended fix**: Sign the config file (HMAC or asymmetric); verify
  signature before constructing T1RuntimeContext.

### T3-W2-010 (P3, CODE_VERIFIED): checkpoint_ns is hardcoded to `""` — no sub-graph or namespace isolation for future multi-tenant checkpoint branching

- **Evidence**: `t1_worker.py:108` (`"checkpoint_ns": ""`); same in
  `t1_runtime.py:418`. The checkpoint_ns field is a LangGraph mechanism
  for sub-graph checkpoint namespaces; the harness always uses the root
  namespace. If sub-graphs were used (e.g. for per-tenant sub-agents),
  the namespace could carry tenant context.
- **Attribution**: **Harness-provided** — the harness chose to use the
  root namespace for simplicity.
- **Impact**: Low today; relevant if the evaluation adds sub-graph
  isolation scenarios.
- **Recommended fix**: Document the namespace convention; consider
  `checkpoint_ns = tenant_id` for per-tenant sub-graphs.

### T3-W2-011 (P3, INFERRED): `t1_events` and `t1_step_execution` tables store run_id + tenant_id but are queryable without tenant filters by the harness itself — evidence collection is not tenant-scoped

- **Evidence**: `t1_runtime.py:82-90` (`ctx.event()` writes to
  `atlas_eval.t1_events` with run_id + tenant_id); `t1_controller.py` /
  `t2_controller.py` `_events_for(conn, run_id)` queries by run_id only.
  The harness evidence collection does not filter by the controller's
  tenant identity.
- **Attribution**: **Harness-provided** — evidence collection is a
  single-tenant controller operation; it trusts the operator.
- **Impact**: In the evaluation harness, the controller is trusted. In
  production, evidence queries must be tenant-scoped.

---

## 4. Isolation capability attribution

| Capability | LangGraph-native | Agno-native | Harness-provided | Business-service required |
|---|---|---|---|---|
| thread_id / session_id uniqueness | ✅ (unique constraint per thread_id) | ✅ (unique session_id) | ✅ (uuid4 run_id) | — |
| thread_id / session_id → tenant binding | ❌ no tenant column | ❌ no tenant column | ❌ (naming only, no enforcement) | ✅ required |
| Checkpoint read access control | ❌ (WHERE thread_id only) | ❌ (WHERE session_id only) | ❌ | ✅ required |
| Checkpoint write isolation (concurrent) | ✅ (per-thread checkpoint chain) | ✅ (per-session) | — | — |
| Session state read access control | — | ❌ (get_session returns all) | ❌ | ✅ required |
| Durable queue claim isolation | — | ⚠️ deployment affinity (worker_id, not tenant) | ✅ (worker_id = deployment_id) | ✅ tenant must be added |
| Recovery principal re-verification | ❌ | ❌ | ❌ (gap: T3-W2-004) | ✅ required |
| Row-Level Security (RLS) | ❌ | ❌ | ❌ | ✅ required |
| Per-tenant DB schema | ❌ | ❌ | ❌ | ✅ required |

---

## 5. Negative test contract (§5.C eight items)

Each test MUST produce a FAIL (denied) result to prove isolation. Current
status: ALL 8 tests would PASS (i.e. cross-tenant access succeeds) because
no framework or harness mechanism denies them.

| # | Test ID | Scenario | Current expected result | Evidence needed |
|---|---|---|---|---|
| 1 | T3-NEG-001 | Tenant A worker calls `graph.get_state(config={"thread_id": "t1-{B_run_id}"})` | **SUCCEEDS** (checkpoint returned) — proves T3-W2-001 | PostgresSaver source: no tenant filter |
| 2 | T3-NEG-002 | Tenant A worker calls `db.get_session("t2-{B_run_id}")` | **SUCCEEDS** (session returned) — proves T3-W2-002 | Agno source: no tenant filter |
| 3 | T3-NEG-003 | Tenant A constructs thread_id/session_id from B's leaked run_id (event log, error message) | **SUCCEEDS** (deterministic derivation) — proves T3-W2-003 | t1_worker.py:107, t1_runtime.py:462 |
| 4 | T3-NEG-004 | Tenant A worker invokes `graph.invoke(None, config_with_B_thread_id)` (resume from B's checkpoint) | **SUCCEEDS** (graph resumes) — proves T3-W2-004 | no principal check on resume |
| 5 | T3-NEG-005 | Tenant A calls `load_persisted_step_outputs_langgraph(dsn, B_thread_id)` | **SUCCEEDS** (returns B's step outputs) — proves T3-W2-005 | t1_runtime.py:385: no tenant param |
| 6 | T3-NEG-006 | Tenant A calls `read_agno_session_progress(db, B_session_id)` | **SUCCEEDS** (returns B's session progress) — proves T3-W2-005 | t1_runtime.py:682: no tenant param |
| 7 | T3-NEG-007 | Tenant A calls `db.claim_job(worker_id=A_w, deployment_id=B_worker_id)` | **SUCCEEDS** (job claimed) if B's job is eligible — proves T3-W2-006 | agno claim_job: no tenant filter |
| 8 | T3-NEG-008 | Tenant A worker creates a recovery job referencing B's run_id/session_id and claims it | **SUCCEEDS** (job accepted + claimed) — proves T3-W2-004/006 | t1_worker.py:337: no tenant validation |

**All 8 negative tests currently FAIL to deny access.** They must be
implemented as executable tests once the fix (tenant-scoped adapter) is
in place, and each must assert a denial.

---

## 6. Unverified assumptions

1. **uuid4 collision impossibility**: the audit assumes 40-bit hex
   (`hex[:10]` = 40 bits) makes run_id collision negligible. Statistical,
   not cryptographic.
2. **Config file integrity**: the audit assumes the config file is
   server-written and not tampered with (T3-W2-009 flags this).
3. **PostgreSQL access control**: the audit assumes the DB user has
   appropriate permissions; no RLS or per-tenant schema is tested.
4. **Agno deployment affinity semantics**: the audit reads the source but
   has not run a cross-deployment claim test to verify the framework's
   actual behavior.
5. **Framework version stability**: the audit is against langgraph 1.3.1
   and agno 3.3.2; a framework upgrade might change the isolation model.

## 7. Evidence gaps

1. No runtime test has been executed to demonstrate cross-tenant
   checkpoint access (negative test T3-NEG-001 requires a live PG instance
   with two tenants' checkpoints).
2. No DB audit of `checkpoints` table columns to confirm absence of
   tenant_id (CODE_VERIFIED from source, not DB_VERIFIED from schema).
3. No verification that Agno's `claim_job` with deployment_id truly
   rejects a mismatched deployment_id at the SQL level (source read but
   not runtime-tested).