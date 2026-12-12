# T3 Phase 0 W3 — Agno Session / Queue Persistence Isolation Architecture Design

Status: **DESIGN PROPOSAL — no implementation.** Baseline `22126fd`
(branch `codex/t3p0-w3-agno-isolation`). Inputs: `T3_PREFLIGHT_REPORT.md`
(gate REJECTED — T3-R-001/002 P0), `T3_RISK_REGISTER.md`
(T3-R-002 P0, T3-R-008, T3-R-012), `T3_RUNTIME_ISOLATION_CONTRACT_V1.md`
(§2 [OPEN] adapter design, §4 recovery binding),
`docs/t3/phase0/W1_TENANT_SECURITY_CONTEXT_DESIGN.md` @ 384d1fe
(SecurityContext, Run Registry, `runtime_state_bindings`), W2 design
@ d737063 (Tenant-Aware Checkpointer Decorator — style alignment),
`docs/t3/preflight/W3_DATABASE_EFFECT_AUDIT.md` (my DB-layer audit).

All framework interface references are verified against the INSTALLED
pinned source: **agno 3.3.2** (`.venv/Lib/site-packages/agno/db/postgres/
postgres.py`, `agno/agent/agent.py`, `agno/agent/_run.py`,
`agno/agent/_session.py`, `agno/os/job_queue.py`).

---

## A. Real API audit (agno 3.3.2 installed sources)

### A.1 Session store — `agno/db/postgres/postgres.py`

| Method | Location | Signature | Effective SQL / key | Tenant parameter |
|---|---|---|---|---|
| `get_session` | :1918 | `(session_id, session_type=None, user_id=None, deserialize=True, runs_limit=None)` | `SELECT … WHERE session_id = :1` (:1955) + optional `user_id` (:1957-1958); attaches `agno_runs` rows by `session_id` (:1966-2000) | **NO** — `user_id` is optional and unused by the harness |
| `upsert_session` | :2224 | `(session, deserialize=True)` | `INSERT … ON CONFLICT DO UPDATE … WHERE user_id matches or NULL` (keyed by `session_id` PK); runs persisted SEPARATELY via `upsert_run` (:2230-2233 docstring) | **NO** |
| `delete_session` | :1573 | `(session_id, user_id=None)` | `DELETE WHERE session_id` + optional `user_id` (:1597-1599); cascades `agno_runs` deletes (:1606-1608) | **NO** |
| `get_sessions` | :2015 | list variant | session_id/user_id filters only | **NO** |
| `upsert_run` | :1297 | `(run, session_id, user_id=None, run_index=None)` | run row keyed by run_id + session_id; O(1) status update path | **NO** |
| `get_run` / `get_runs` / `delete_run(s)` | :1197/:1378/:1494/:1525 | run_id / session_id filters | | **NO** |

### A.2 Durable queue — `agno/db/postgres/postgres.py`

| Method | Location | Signature | Semantics | Tenant parameter |
|---|---|---|---|---|
| `enqueue_job` | :9031 | `(job, max_depth=0)` | idempotency dedup FIRST (:9057-9067, partial-unique `(idempotency_key, user_id)` / `(idempotency_key) WHERE user_id IS NULL`); insert passes job dict verbatim → **any column incl. `deployment_id` flows through** | **NO** (key is globally unique per user_id dimension) |
| `claim_job` | :9097 | `(worker_id, lock_grace_seconds=60, deployment_id=None)` | GLOBAL claim, oldest-first (:9135), `FOR UPDATE SKIP LOCKED`; deployment affinity filter `or_(deployment_id IS NULL, deployment_id = :deployment_id)` (:9125); claim increments `attempt` (fencing) | **NO** — affinity is deployment-scoped, not tenant-scoped (T3-R-012) |
| `complete_job` | :9202 | `(job_id, worker_id, attempt, status, error=None)` | fenced terminal transition: `WHERE id AND locked_by AND attempt` | **NO** |
| `retry_or_fail_job` | :9235 | `(job_id, worker_id, attempt, error, retry_delay_seconds=30)` | fenced: requeue while `attempt < max_attempts` (:9261) else terminal `failed` | **NO** |
| `sweep_exhausted_jobs` | :9376 | `(lock_grace_seconds=60, limit=20)` | SELECT stale `running` jobs with `attempt >= max_attempts` | **NO** |
| `settle_swept_job` | :9432 | `(job_id, worker_id, status, error=None)` | ownership-keyed settle (`WHERE id AND locked_by AND status='running'`) | **NO** |

### A.3 Session persistence timing — `agno/agent/agent.py` + `_run.py` + `_session.py`

- `Agent.save_session` (agent.py:1130) → `_session.save_session` (_session.py:231)
  → `_storage.upsert_session` → `PostgresDb.upsert_session`.
- `Agent.run` persists at END of run: `_run.py:1996-1997`, `:2073-2074`,
  `:4511-4512` (`asave_run` then `asave_session`). **T2 runtime-verified**:
  a mid-run OS kill leaves NO run row and NO session run record (the
  after_effect_commit window depends on this).
- Queue-worker path (`agno/os/job_queue.py`): `QueueWorker._poll_loop` (:972),
  `_claim_burst` (:1194), sweeps (:1261-1288) — the AgentOS worker claims via
  the same store; **the harness does NOT use QueueWorker** (workers self-claim
  via `PostgresDb`), but the bypass surface must be considered (§E).

### A.4 Which methods MUST be wrapped (wrap inventory)

| # | Method | Reason |
|---|---|---|
| 1 | `get_session` | read of another tenant's session = cross-tenant state read (T3-R-002) |
| 2 | `upsert_session` | write into another tenant's session row |
| 3 | `upsert_run` / `upsert_sessions` | run-row writes must inherit the session binding |
| 4 | `delete_session` / `delete_sessions` / `delete_run(s)` | destructive ops by bare id |
| 5 | `get_run` / `get_runs` | cross-tenant run reads |
| 6 | `enqueue_job` | jobs must be tenant-stamped + deployment-scoped at creation |
| 7 | `claim_job` | THE critical one: global claim must become tenant-owned (T3-R-012) |
| 8 | `get_job` | cross-tenant job state reads |
| 9 | `complete_job` / `retry_or_fail_job` / `settle_swept_job` | fenced transitions by bare job_id — must validate tenant binding |
| 10 | `sweep_exhausted_jobs` | result rows must be filtered/validated before settle |

Not wrapped (framework-internal, no tenant surface): `upsert_sessions` bulk
helper (routes through #3), schema-version helpers, transcript/compaction
internals (not used by the harness).

## B. Tenant ownership model

### B.1 Ownership tree (W1 `runtime_state_bindings` as the single binding store)

```
tenant_id (TB0-issued, immutable per run)
 ├── atlas_eval.runs row (run_id PK; tenant_id NOT NULL; W1 adds
 │   principal_id/roles/security_fingerprint/auth_level)
 ├── runtime_state_bindings (kind, external_id) UNIQUE:
 │    ├── ('agno_session', session_id)   session_id = f"t2-{run_id}"
 │    ├── ('agno_run',     agno_run_id)  bound lazily on first run row
 │    └── ('agno_job',     job_id)       accept + recovery jobs
 └── jobs (agno_jobs rows):
      job.payload = {kind, run_id, tenant_id, session_id,
                     references{original_job_id, recovered_from_attempt}}
      job.deployment_id = f"{tenant_id}:{worker_id}"   ← tenant-scoped stamp
```

### B.2 Issuance rules (server-side only)

1. `session_id` stays `t2-{run_id}` (T2 formula unchanged — zero T2
   regression); the tenant binding lives in `runtime_state_bindings`,
   written by the CONTROLLER at session creation (before any worker runs).
2. `job.payload.tenant_id` is stamped by the worker from
   `ctx.effective_principal` (server-issued config), NEVER from model input.
3. `deployment_id` becomes **tenant-scoped**: `f"{tenant_id}:{worker_id}"`
   (fixes T3-R-012). The claim filter and the stamp share the same string,
   so the Phase-2 mechanics are preserved bit-for-bit while cross-tenant
   claims become structurally impossible inside a batch.
4. No framework id is ever accepted without a binding row: adapter refuses
   `UnknownBinding`.

### B.3 Claim-time tenant ownership check

Every claimed job is validated BEFORE use:
`binding_lookup('agno_job', job.id).tenant_id == ctx.tenant_id`
AND `job.payload.tenant_id == ctx.tenant_id` AND — when recovering —
`original job's binding tenant == ctx.tenant_id`. Mismatch → refuse + audit.

### B.4 Recovery Job verification (fixes T3-R-008 / contract §4)

Worker 2 (attempt ≥ 1) BEFORE any runtime work:
1. re-derive `SecurityContext` from the run registry (W1 §2 — never from
   framework state), fingerprint match against `atlas_eval.runs`;
2. `get_job(cfg["initial_job_id"])` → binding tenant == ctx tenant;
   payload.references.original_job_id == initial_job_id;
3. recovery job's own binding tenant == ctx tenant;
4. session binding tenant == ctx tenant (the session the recovery writes to
   is the ORIGINAL run's session — `t2-{run_id}` is derived from the
   registry run, not from job payload).
Any mismatch → refuse + `security_rejected` audit (observable PASS
criterion per contract §6).

## C. Adapter approach comparison (4 options)

Coverage axes: **Session CRUD** (get/upsert/delete/get_sessions), **Run
query** (upsert_run/get_run/get_runs), **Queue Claim** (claim_job),
**Ack/Retry** (complete/retry_or_fail/settle/sweep), **Recovery**
(reference chain + tenant re-validation), **Worker Restart** (fresh process
re-derives context from registry).

| Criterion | 1. PostgresDb Wrapper (subclass) | 2. Tenant-Aware Repository (composition) | 3. RLS | 4. Controlled Harness Recovery Service |
|---|---|---|---|---|
| Session CRUD coverage | complete (override 5 methods) | complete (interface impl) | complete IF GUC set per txn — **pooling-unsafe** | none (recovery only) |
| Run query coverage | complete (4 methods) | complete | same caveat | none |
| Queue claim coverage | complete (override claim_job) | complete | claim filter has no tenant predicate — **RLS can deny rows but claim then returns wrong/none, error semantics unclear** | none |
| Ack/Retry coverage | complete (4 methods) | complete | same | partial |
| Recovery binding | explicit (adapter checks) | explicit | implicit via row visibility | **native** |
| Worker restart | construct wrapper from registry context | same | GUC must be re-set per new pooled connection | same |
| Framework upgrade risk | medium (subclass of a large class; override drift possible) | low-medium (implements store protocol; W2-style) | low (transparent) | low |
| DB constraints needed | none (binding table carries the model) | none | RLS policies + GUC plumbing | none |
| Bypass resistance | grep-probe + constructor injection point | grep-probe + protocol | strongest IF RLS applies to agno tables (framework-owned DDL) | narrow |
| T2 behavior preservation | **exact** (same methods, same affinity/polling) | exact | risk: claim returning None changes error semantics | n/a |
| Verdict | **RECOMMENDED (combined with 2's binding checks)** | fallback shape if subclass drift proves fragile | future hardening only | complementary component, not an isolation layer |

**Decision: Approach 1 — `TenantAwarePostgresDb(PostgresDb)` subclass**
injected as `Agent(db=wrapper)` and used for all queue ops, PLUS the W1
`runtime_state_bindings` authorization data and a harness Recovery Service
component (4) for the reference-chain validation. Subclass (not composition)
because `Agent`/AgentOS internals accept a db-like object and call the
verified methods directly; a subclass preserves every non-overridden
behavior (idempotency dedup, fencing, TTLs) with zero framework patching.
RLS stays a hardening option (§E.4) — it cannot express tenant claim
semantics cleanly and SQLAlchemy pooling makes GUC-scoped RLS fragile.

### Adapter class diagram (Phase-1 shape)

```
PostgresDb (agno 3.3.2, framework-owned)
    ▲
    │ subclass
TenantAwarePostgresDb
    ├── __init__(security: SecurityContext, bindings: BindingStore, **kw)
    ├── _require_session_binding(session_id)      # refuse UnknownBinding/mismatch
    ├── _require_job_binding(job_id) -> Binding
    ├── _require_run_binding(run_id|session_id)
    ├── get_session(session_id, **kw)             → guard → super()
    ├── upsert_session(session, **kw)             → guard(session.session_id) → super()
    ├── upsert_run(run, session_id, **kw)         → guard(session_id) → super()
    ├── delete_session / get_sessions / get_run(s) → guard → super()
    ├── enqueue_job(job, **kw)                    → stamp payload.tenant_id,
    │                                               force deployment_id=f"{tenant}:{worker_id}",
    │                                               insert binding row → super()
    ├── claim_job(worker_id, **kw)                → _claim_own_job_tenant loop → super()
    ├── get_job(job_id, **kw)                     → guard → super()
    ├── complete_job / retry_or_fail_job / settle_swept_job → guard → super()
    └── sweep_exhausted_jobs(**kw)                → super() → filter rows by binding tenant
```

### Claim algorithm pseudocode (preserving T2-verified semantics)

```
def claim_job(worker_id, lock_grace_seconds=60, deployment_id=DEFAULT):
    stamp = f"{self.security.tenant_id}:{worker_id}"   # tenant-scoped affinity
    deadline = now() + CLAIM_POLL_TIMEOUT_S            # 10s, unchanged
    attempts = 0
    loop:
        attempts += 1
        job = super().claim_job(worker_id,
                                lock_grace_seconds=lock_grace_seconds,
                                deployment_id=stamp)
        if job is None:
            if now() >= deadline: raise ClaimTimeout(attempts)
            sleep(CLAIM_POLL_INTERVAL_S); continue
        if job.id == expected_job_id:                  # caller-supplied when known
            assert_binding_tenant(job.id) == tenant    # binding + payload check
            emit queue_job_claimed(claim_poll_attempts=attempts)
            return job
        # foreign job (only NULL-deployment legacy rows can reach here)
        if binding_tenant(job.id) != tenant:
            emit queue_claim_foreign(job.id, payload.run_id, poll_attempt=attempts)
            retry_or_fail_job(job.id, worker_id, job.attempt,
                              error="tenant_mismatch", retry_delay_seconds=30)
            # W1-aligned handling: fenced requeue-or-fail, audited; NEVER
            # executed, never counted as this run's job. Under tenant-scoped
            # stamps this branch is unreachable within a compliant batch.
        if now() >= deadline: raise ClaimTimeout(attempts)
        sleep(CLAIM_POLL_INTERVAL_S)
```

Preserved T2 invariants: deployment **affinity** (now tenant-scoped),
**bounded polling** with `claim_poll_attempts` metadata, **foreign-claim
transparency** (`queue_claim_foreign` events), **max_attempts=1 terminal
semantics** (never bypassed; `retry_or_fail_job` respects the budget
natively), session persistence timing untouched.

### Recovery verification flow (Harness Recovery Service component)

```
RecoveryService.validate(recovery_job, security):
    b_job   = bindings.get('agno_job', recovery_job.id)
    b_orig  = bindings.get('agno_job', recovery_job.payload.references.original_job_id)
    b_sess  = bindings.get('agno_session', recovery_job.session_id)
    run_row = runs[security.run_id]
    require b_job.tenant == b_orig.tenant == b_sess.tenant == run_row.tenant
            == security.tenant_id
    require fingerprint(security) == run_row.security_fingerprint
    require recovery_job.payload.references.recovered_from_attempt
            == original_attempt_of(accepted job)
    on any mismatch: audit security_rejected + raise TenantMismatch
```

## D. Concurrency & Claim (task §7.D)

| Scenario | Behavior with the design |
|---|---|
| Multi-tenant simultaneous claim | Tenants use distinct deployment stamps (`tenant:worker`); affinity makes each claim single-candidate; no cross-tenant steal (structurally), no starvation from other tenants' queues |
| Same deployment id, different tenants | Impossible by construction: the stamp embeds the tenant; a claim with tenant-A's stamp cannot match tenant-B's job (deployment equality) |
| Starvation / bounded polling | Unchanged from Phase 2: `CLAIM_POLL_TIMEOUT_S=10`, interval 0.25s; timeout raises `ClaimTimeout` classified as infra failure; `claim_poll_attempts` recorded |
| Foreign claim transparency | `queue_claim_foreign` event kept verbatim (event name + fields); new handling adds fenced `retry_or_fail_job` requeue-or-fail per W1, audited `security_rejected`/`queue_claim_foreign` pair |
| Worker restart ownership | Fresh process re-derives SecurityContext from `atlas_eval.runs` (fingerprint match) and re-opens the wrapper; bindings are durable rows, not process state |
| Job tenant_id issuance | Stamped server-side in `enqueue_job` wrapper from the context; model/tool input cannot reach it (TB2 boundary) |
| Worker 1 killed mid-claim | Job stays `running` stale → sweep path unchanged → settle terminal per max_attempts=1 (framework-native, audited) |

## E. Decision, attribution, anti-bypass

### E.1 Agno-native vs Harness-provided (attribution kept explicit)

- **Agno-native (unchanged, protected)**: session/run persistence timing;
  idempotency dedup; claim fencing + attempt budget; deployment affinity
  filter; `retry_or_fail_job` budget semantics; sweep/settle ownership;
  max_attempts=1 terminalization.
- **Harness-provided**: tenant binding store; tenant-scoped deployment
  stamps; claim loop + tenant validation; recovery reference-chain
  validation; SecurityContext; audit events. **Recovery is NEVER described
  as Agno-native** (unchanged from T2 evidence language).

### E.2 Anti-bypass — Session Adapter

1. `Agent(db=...)` accepts ONLY the wrapper: grep probe test forbids
   `PostgresDb(` construction outside `state_access.py` (mirrors W2's rule
   for PostgresSaver).
2. Binding-table `UNIQUE (kind, external_id)` prevents re-binding a foreign
   tenant's session/job id; binding inserts are controller-only.
3. `session_id` derivation (`t2-{run_id}`) is validated against the binding
   row, not trusted from job payload.

### E.3 Anti-bypass — Queue Adapter

1. All job ops go through the wrapper; raw `db.enqueue_job/claim_job/…`
   outside it forbidden (same grep probe).
2. `enqueue_job` wrapper overwrites (not merges) `deployment_id` and
   `payload.tenant_id` from the context — a caller-supplied tenant value in
   the payload cannot survive.
3. `claim_job` wrapper ignores a caller `deployment_id` argument and forces
   the tenant-scoped stamp.
4. Settle/complete/retry paths resolve the binding BEFORE delegating; an
   unbound job_id is refused (no orphan transitions — closes the W3-003-
   style bare-id surface for jobs).

### E.4 Do we need DB constraints / RLS?

- **Agno-owned tables cannot be migrated** (framework DDL; forking agno is
  out of scope) → DB-level tenant enforcement there is only possible via
  **RLS**. Recommended posture: adapter now (Phase 1), RLS as Phase-2
  hardening — design sketch: enable RLS on `agno_sessions/agno_runs/
  agno_jobs` with policies referencing a tenant mapping join, and set a
  per-connection GUC (`SET app.tenant_id = …`) at psycopg connection
  checkout (SQLAlchemy event hook on the wrapper's engine). Risk recorded:
  pooled connections make GUC-based RLS fragile without checkout hooks; the
  adapter remains the primary control.
- **Harness-owned tables**: `runtime_state_bindings` (new), `audit_events`
  tenant column (T3-R-005), journal uniqueness (T3-R-006), ledger UPDATE
  tenant guards (T3-R-007) — per W3 audit + contract §3; these are DB-level
  fixes the adapter cannot substitute for (they are W1/W3 scope, listed
  here only as boundary).

## F. SQL model (additive, Phase 1)

```sql
-- W1's binding table (repeated for completeness; W1 owns the DDL)
CREATE TABLE IF NOT EXISTS atlas_eval.runtime_state_bindings(
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id       TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    kind         TEXT NOT NULL,          -- 'agno_session' | 'agno_run' | 'agno_job'
    external_id  TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (kind, external_id)
);
CREATE INDEX IF NOT EXISTS idx_runtime_state_bindings_tenant
    ON atlas_eval.runtime_state_bindings (tenant_id, run_id);

-- audit: every binding/claim/recovery decision
-- kinds: security_rejected, queue_claim_foreign, recovery_tenant_validated
```

No agno-owned table is altered.

## G. Negative tests (adapter contract, W4-mappable)

| # | Test | Expected |
|---|---|---|
| 1 | `wrapper.get_session(foreign_session_id)` (binding = tenant-B) | `SecurityRejection` + `security_rejected` audit; super() never called |
| 2 | `wrapper.upsert_session` for an unbound session_id | refused (`UnknownBinding`) — no row written |
| 3 | `wrapper.claim_job` with tenant-A context while queue holds only tenant-B-stamped jobs | `ClaimTimeout` after bounded polling; zero foreign jobs executed; `queue_claim_foreign` never emitted (affinity filtered them) |
| 4 | NULL-deployment foreign job in queue + tenant-A claim | foreign job fenced-requeued/failed via `retry_or_fail_job`, audited; own job eventually claimed; own job executed exactly once |
| 5 | `enqueue_job` with caller-forged `payload.tenant_id="tenant-B"` under tenant-A context | stored payload.tenant_id == "tenant-A" (wrapper overwrite) |
| 6 | `enqueue_job` with caller-forged `deployment_id` | stored deployment_id == tenant-scoped stamp |
| 7 | `complete_job(foreign_job_id, …)` | refused (binding tenant mismatch), no framework call |
| 8 | Recovery job whose original binding tenant ≠ context tenant | recovery refused pre-runtime (`TenantMismatch`), worker exits non-zero, audited |
| 9 | Worker restart: new process, same run registry row | context re-derived, bindings intact, claim+session ops proceed |
| 10 | Raw `PostgresDb(` construction outside the adapter | grep probe test fails (CI gate) |

## H. T2 regression risk list (must NOT break — verified behaviors)

| T2-verified behavior | Risk | Guard |
|---|---|---|
| Deployment affinity (claim returns own job) | stamp format change `worker_id` → `{tenant}:{worker_id}` | claim+stamp use the SAME composed string; affinity regression test re-run |
| Bounded polling (10s / 0.25s, `ClaimTimeout`) | loop moves into wrapper | constants unchanged; `claim_poll_attempts` metadata preserved |
| Foreign claim transparency (`queue_claim_foreign`) | new fenced handling could mask the event | event emitted BEFORE `retry_or_fail_job`; fields unchanged + `handling:"fenced_requeue_or_fail"` added |
| max_attempts=1 terminal semantics | `retry_or_fail_job` must respect budget | framework-native budget check used as-is (:9261); settle path unchanged |
| Session persistence timing (no run rows on mid-run kill) | wrapper must not add writes | `upsert_session/upsert_run` only guard + delegate; no journaling |
| `session_id = t2-{run_id}` formula | binding adds no rename | formula unchanged; binding is external |
| `initial_job_id` handoff via controller (event-derived) | controller reads `queue_job_claimed.metadata.job_id` | event schema unchanged |
| Sweep/settle worker-loss flow (`agno_job_after_loss`) | sweep results now filtered | settle only for jobs whose binding tenant matches; audited |
| 40-run config shape | config unchanged | bindings written by controller from existing cfg fields |

## I. Unverified assumptions

1. `AgentOS` internals (`job_queue.QueueWorker`) would need the same wrapper
   if AgentOS's own worker is ever used — today the harness self-claims, so
   QueueWorker is out of the executed path (verified: harness workers call
   `PostgresDb` methods directly).
2. `upsert_session`'s ON CONFLICT `WHERE user_id …` clause (:2260-2265) —
   tenant binding makes user_id irrelevant; not exercised with non-NULL
   user_id in the harness.
3. SQLAlchemy engine-level GUC hooks for the RLS sketch are untested.
4. Subclass override drift across agno upgrades is mitigated by a CI
   "override completeness" test (mirrors W2's abstract-method CI check) —
   test to be authored in Phase 1.

## J. Evidence gaps

- No agno schema DDL fork evaluated (explicitly out of scope).
- The binding store's write path is trusted (controller-only); a
  compromised controller is outside the threat model per W1 TB0.
- Async `AsyncPostgresDb` variants not audited (harness uses sync only).
