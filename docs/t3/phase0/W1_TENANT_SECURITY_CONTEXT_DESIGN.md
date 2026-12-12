# T3 Phase 0 W1 — Tenant Security Context & Authorization Architecture (DESIGN ONLY)

Status: **DESIGN PROPOSAL — no implementation.** Baseline `22126fd`
(branch `codex/t3p0-w1-security-context`). Inputs: `T3_PREFLIGHT_REPORT.md`
(gate REJECTED, T3-R-001/002 P0), `T3_RISK_REGISTER.md` (T3-R-001..018),
`T3_RUNTIME_ISOLATION_CONTRACT_V1.md` (draft, §2 [OPEN] adapter design,
§4 recovery binding), `docs/t3/preflight/W1_PRINCIPAL_CONTEXT_AUDIT.md`
(authorize_tool zero call sites, missing-tenant fail-open, untyped
principal override).

This document designs the unified identity/tenant/authorization context and
its wiring; it does NOT change any production code. All framework interface
references below were verified against the INSTALLED package sources of the
pinned harness versions.

---

## 0. Framework interface verification (real installed sources)

| Framework | Version | Verified interface | Location (installed source) |
|---|---|---|---|
| deepagents | 0.7.47 | `register_harness_profile(key: str, profile: HarnessProfile \| HarnessProfileConfig) -> None` | `.venv/Lib/site-packages/deepagents/profiles/harness/harness_profiles.py:980` |
| deepagents | 0.7.47 | `class HarnessProfile` (:483), `class GeneralPurposeSubagentProfile` (:83), `get_model_provider` | same file; `deepagents/_models.py:75` |
| agno | 3.3.2 | `PostgresDb.get_session(...)` | `agno/db/postgres/postgres.py:1918` |
| agno | 3.3.2 | `PostgresDb.enqueue_job(job, max_depth=0)` | `agno/db/postgres/postgres.py:9031` |
| agno | 3.3.2 | `PostgresDb.claim_job(...)` | `agno/db/postgres/postgres.py:9097` |
| agno | 3.3.2 | `Agent.run(...)` | `agno/agent/agent.py:1475/1502` |
| langgraph | 1.3.1 | `PostgresSaver.get_tuple(config) -> CheckpointTuple \| None` | `langgraph/checkpoint/postgres/__init__.py:197` |
| langgraph | 1.3.1 | `PostgresSaver.put(...)` (:268), `list(...)` (:117) | same file |
| psycopg | 3.3.10 | `connect(dsn)`, `conn.info.transaction_status` | verified in Phase 0/1 effects work |

Key framework facts driving this design (verified in source):
- LangGraph `PostgresSaver.get_tuple/list/put` filter by `thread_id` only —
  no tenant parameter exists in the signature (T3-R-001 root cause).
- Agno `PostgresDb.get_session/claim_job` filter by `session_id`/deployment
  — no tenant parameter (T3-R-002 root cause). `claim_job` globally claims
  the next claimable job (Phase 2 batch A evidence), so a tenant filter
  cannot be an argument — tenant checks must wrap the claim.
- Both frameworks persist state in their own schemas, so the fix must be a
  HARNESS-side tenant-scoped access layer (contract §2), not a framework
  patch.

---

## 1. Trust boundaries

```
TB0 controller (trusted)
   issues base_cfg{run_id, tenant_id, roles, effect{...}}, writes worker
   config JSON, registers run in Run Registry (DB), binds framework state
   external ids. Integrity: clean-tree SHA binding (existing protocol).
TB1 worker process boundary (semi-trusted)
   reads the config file. Trust anchor = TB0 authorship + SHA binding.
   Worker MUST re-validate: config completeness (tenant_id/roles present),
   fingerprint reconstruction, Run Registry row existence/match.
TB2 model / tool-args boundary (UNTRUSTED)
   Only tool arguments cross. tenant_id is structurally absent from tool
   signatures; idempotency_key/booking_id are untrusted until verified
   against effect_config (Authorization layer L6).
TB3 framework persistence boundary (UNTRUSTED — tenant-blind)
   LangGraph checkpoint tables and Agno session/job tables carry no tenant
   column (T3-R-001/002). ALL reads/writes/claims go through the
   tenant-scoped state adapter (§5). Direct framework access from tools is
   forbidden.
TB4 database boundary (semi-trusted)
   Harness schema DDL is owned by the harness; Row-Level Security is a
   future hardening option (contract §2 alternative), NOT relied upon.
```

Missing stage note: the harness has no external client entry point today
("Authenticated Request" does not exist in code). This design defines the
future injection point: an external authn token would be verified at TB0
(controller entry) and folded into the Principal BEFORE Run Registry
registration; nothing downstream may accept identity from any other source.
(INFERRED, no implementation in this phase.)

---

## 2. Principal lifecycle

1. **Issuance (TB0, controller)**: run config gains a `security` block:
   `{principal_id, tenant_id, roles: ["effect_operator", ...]}`. The
   controller derives roles from the scenario policy (T2b formal requires
   `effect_operator`). The controller registers the run + context in the
   Run Registry (§4) BEFORE spawning workers — registration is the identity
   issuance moment, not config-file writing.
2. **Carrying (TB1, worker start)**: `T1RuntimeContext` is constructed with
   a frozen `SecurityContext` (§3) built from the config. `effective_principal`
   becomes: return `security_context.principal` — NO dict.get fallback.
   The existing `principal: Any = None` override (t1_runtime.py:50) is
   REPLACED by `security_context: SecurityContext | None` carrying
   `auth_level=TEST_OVERRIDE`, gated by
   `ATLAS_EVAL_ALLOW_TEST_OVERRIDE=1` (same gating pattern as crash hooks).
3. **Use (TB2)**: tools receive the context via closure (existing pattern);
   `authorize_tool_call` (§6) validates at the tool boundary; EffectService
   keeps its fail-closed `_tenant_of` as defense-in-depth (never removed).
4. **Termination**: no principal persistence; the Run Registry row (not the
   principal object) is the durable identity record. Contexts die with the
   worker process. Recovery re-derives the context from the Run Registry
   (§7), never from framework state.

Immutability: `Principal` stays frozen+slots (models.py:12-15); the worker
config dict is wrapped `types.MappingProxyType` after validation; `roles`
is a `frozenset`.


---

## 3. Security Context Schema

```python
# src/atlas_eval/security_context.py (new module, Phase 1)
@dataclass(frozen=True, slots=True)
class SecurityContext:
    principal_id: str
    tenant_id: str
    roles: frozenset[str]
    run_id: str
    issued_by: str                      # "harness-controller"
    issued_at: str                      # UTC ISO-8601
    auth_level: str                     # "HARNESS_SERVER_ISSUED" | "TEST_OVERRIDE"
    context_fingerprint: str            # sha256, see below
```

- **Serialization / fingerprint**: `context_fingerprint =
  canonical_payload_hash({principal_id, tenant_id, sorted(roles), run_id,
  issued_by, auth_level})` using the frozen canonical hash
  (`atlas_eval/effects/canonical.canonical_payload_hash`) — UTF-8, sorted
  keys, strict type set. The fingerprint is recorded in the Run Registry
  and in every `security_*` audit event.
- **Fingerprint positioning (explicit)**: the fingerprint is a
  tamper-evidence + correlation handle ONLY. It is NOT a capability token:
  it carries no secret and grants nothing. Authorization always re-checks
  the current context fields; the fingerprint is compared to detect drift
  (e.g. recovery against a mutated config). A signed (HMAC) variant for a
  future external authn entry point is a non-goal for Phase 0 and requires
  a master decision.
- **Re-derivation rule**: at every process boundary the worker rebuilds the
  fingerprint from the config fields and compares with the Run Registry
  value; mismatch -> refuse + `security_rejected` audit. Contexts are never
  deserialized from framework state or logs.

---

## 4. Run Registry Schema (persistent identity binding)

### 4.1 `atlas_eval.runs` migration (additive, idempotent)

```sql
ALTER TABLE atlas_eval.runs
    ADD COLUMN IF NOT EXISTS principal_id   TEXT,
    ADD COLUMN IF NOT EXISTS roles          TEXT[],        -- text[]; empty = none
    ADD COLUMN IF NOT EXISTS security_fingerprint TEXT,
    ADD COLUMN IF NOT EXISTS issued_at      TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS auth_level     TEXT NOT NULL DEFAULT 'HARNESS_SERVER_ISSUED';
-- tenant_id column already exists (NOT NULL by convention; add NOT NULL
-- constraint after backfill in the implementation phase)
```

### 4.2 New `atlas_eval.runtime_state_bindings` (fixes T3-R-001/002 usage-side)

```sql
CREATE TABLE IF NOT EXISTS atlas_eval.runtime_state_bindings(
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id       TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    kind         TEXT NOT NULL,          -- 'langgraph_thread' | 'agno_session' | 'agno_job'
    external_id  TEXT NOT NULL,          -- thread_id / session_id / job id
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (kind, external_id)
);
```

The controller inserts bindings at thread/session/job creation. This join
table is the ONLY place where framework external ids are associated with
tenants, because the framework schemas themselves are tenant-blind
(T3-R-001/002).

### 4.3 Rules

- **Immutability**: `tenant_id`/`security_fingerprint` of a run row are
  immutable after registration. Enforcement: app-layer (controller/worker
  never issue UPDATEs on those columns) + a Postgres trigger in the
  implementation phase raising on `tenant_id` change (DB_VERIFIED by a
  trigger probe test). Any attempted change -> `security_rejected` audit.
- **Recovery re-validation** (§7): a recovering worker SELECTs the run row
  by `run_id`, re-derives the context fingerprint, and requires exact
  match of `tenant_id`, `principal_id`, `roles`, `fingerprint`.
- **Cross-tenant rejection + audit**: any access where the requesting
  context tenant differs from the registry tenant for the addressed
  `run_id`/`external_id` -> refuse + audit event `security_rejected` with
  `{tenant_id, run_id, external_id, reason:"tenant_mismatch"}`. Refusal is
  observable evidence (W4 PASS criterion requires server-side refusal).

---

## 5. Tenant-scoped state access adapter (closes the P0 usage-side)

New module `src/atlas_eval/state_access.py` (Phase 1). All framework state
IO from harness code goes through it; direct `PostgresSaver`/`PostgresDb`
calls outside it are forbidden (enforced by review + a grep probe test).

```python
class TenantScopedStateAccess:
    def __init__(self, security: SecurityContext, registry_conn): ...
    def bind_thread(self, thread_id: str) -> None            # insert binding (controller-side)
    def bind_session(self, session_id: str) -> None
    def bind_job(self, job_id: str) -> None
    def saver_get_tuple(self, saver, config) -> CheckpointTuple | None:
        # thread_id := config["configurable"]["thread_id"]; binding lookup;
        # tenant mismatch -> SecurityRejection; else delegate to
        # PostgresSaver.get_tuple (langgraph/checkpoint/postgres/__init__.py:197)
    def saver_put(self, saver, *args, **kwargs): ...          # same guard, then put (:268)
    def saver_list(self, saver, config, **kw): ...            # same guard, then list (:117)
    def session_get(self, db, session_id: str): ...           # guard, then PostgresDb.get_session (postgres.py:1918)
    def claim_job(self, db, worker_id: str, expected_job_id: str | None, tenant_id: str):
        # LOOP until db.claim_job (postgres.py:9097) returns a job whose
        # payload tenant == self tenant AND (expected_job_id is None or
        # matches); foreign-tenant jobs are terminal-failed via
        # retry_or_fail_job and AUDITED; also fixes the Phase 2 claim-collision
        # defect by claiming only our job id.
```

RLS alternative (contract §2) remains a future hardening option; the
adapter is chosen because it requires no framework query cooperation.


---

## 6. Tool Authorization Contract (layered — never one boolean)

### 6.1 Decision type

```python
@dataclass(frozen=True, slots=True)
class AuthorizationDecision:
    allowed: bool
    layer: str          # "authentication"|"tenant"|"role"|"resource"|"approval"|"idempotency"
    reason: str | None  # machine-readable refusal code, e.g. "tenant_mismatch"
```

`authorize_tool_call(security, *, action, resource_id, required_role,
approval=None, expected_effect_key=None) -> AuthorizationDecision`. Each
refusal writes `security_rejected` with the layer + reason. Layers are
evaluated in order and short-circuit on first refusal; the layer/reason
pair is the audit unit — collapsing everything into one boolean would
destroy attribution (explicit contract rule).

### 6.2 Layers

| Layer | Check | Failure reason examples |
|---|---|---|
| L1 authentication | `security.auth_level == "HARNESS_SERVER_ISSUED"` (or TEST_OVERRIDE with env gate); context fingerprint matches Run Registry | `missing_security_context`, `context_not_server_issued`, `fingerprint_mismatch` |
| L2 tenant membership | addressed resource tenant (Run Registry / ledger binding) == `security.tenant_id` | `tenant_mismatch`, `unbound_resource` |
| L3 role | `required_role in security.roles` (roles come from controller config; empty roles refuse effect actions) | `role_denied` |
| L4 resource-level | `resource_id` belongs to the tenant: for execute_refund, `booking_id` matches `effect_config.booking_id` and the (tenant, action, resource) binding is registry/ledger-backed | `resource_not_owned`, `resource_mismatch` |
| L5 approval | one-time approval consumption ONLY for actions flagged approval-required in scenario policy (T2b does not require it; the layer is reserved and must stay separately auditable) | `approval_*` (existing security.py codes) |
| L6 idempotency integrity | `tool-arg idempotency_key == effect_config.idempotency_key` and `booking_id == effect_config.booking_id` (closes T3-R-013) | `idempotency_key_mismatch`, `booking_id_mismatch` |

### 6.3 Wiring points (who calls, where, with what)

| Call site (current file:line) | Call | Layers |
|---|---|---|
| DeepAgents `execute_refund_tool` — t1_runtime.py:182 (entry, before events) | `authorize_tool_call(ctx.security_context, action="execute_refund", resource_id=booking_id, required_role="effect_operator", expected_effect_key=ctx.effect_config["idempotency_key"])` | L1-L4, L6 |
| Agno `execute_refund` — t1_runtime.py:534 | same | L1-L4, L6 |
| Stub `execute_refund` — _t2_stub_worker.py:131 region | same (test parity; stub runs under contract-stub profile) | L1-L4, L6 |
| step_a/step_b/step_c (read-only, both runtimes) | L1 + L2 only (no role requirement) | L1-L2 |
| `EffectService.execute_effect` | unchanged fail-closed `_tenant_of` (defense-in-depth; the service never trusts the tool) | service-level |
| `run_agno_worker` recovery branch (t1_worker.py:302 region) + DeepAgents `graph.invoke(None)` recovery | Recovery Validation Contract (§7) before any framework state read | registry validation |

---

## 7. Recovery Validation Contract

On any worker with `attempt >= 1` (both candidates), BEFORE the first
framework state read or Agno queue claim:

1. Load Run Registry row for `run_id`; missing -> refuse
   (`run_not_registered`).
2. Re-derive `SecurityContext` from config; require
   `tenant_id == registry.tenant_id`, `principal_id ==
   registry.principal_id`, roles equal, fingerprint equal; mismatch ->
   refuse + `security_rejected(reason="context_mismatch")` (fixes T3-R-008).
3. Framework state access ONLY through the tenant-scoped adapter (§5):
   thread/session external id must be bound to the SAME tenant in
   `runtime_state_bindings`; unbound or mismatched ids refuse
   (fixes T3-R-008 state side).
4. Agno queue: recovery claims only the job bound to this run (§5
   `claim_job` wrapper; expected_job_id = the controller-recorded original
   job). Foreign-tenant jobs are terminal-failed + audited, never executed
   (fixes T3-R-002 exposure and the Phase 2 claim-collision defect).
5. All refusals produce a durable crash marker (`worker_error`,
   operation_id = refusal reason) so the controller observes a REAL
   refusal, not silence.

---

## 8. Context Propagation Rules

| Boundary | Rule |
|---|---|
| Controller -> worker (process) | Identity travels ONLY in the config file + Run Registry row; the worker re-derives the fingerprint and re-validates against the registry at startup. Memory is never trusted across processes. |
| Thread pools (batch/preflight runners) | The SecurityContext is passed as an EXPLICIT function argument into each thread task; runner threads spawn subprocesses which re-validate from config. ContextVar MUST NOT be used as the cross-thread carrier. |
| Within a worker (closure) | Tools capture `T1RuntimeContext` via closure (current pattern, t1_runtime.py tools) — the closure IS the propagation mechanism; optional ContextVar set at tool entry is a convenience alias whose value MUST be re-read from the closure ctx, never from another task. |
| Framework state (checkpointer/session) | NEVER a context carrier. Framework state is tenant-blind (T3-R-001/002); all state IO goes through the tenant-scoped adapter. Recovered state must not resurrect a context: the context is re-derived from the registry (§7). |
| EffectService | Principal is passed explicitly per call (existing frozen signature); the service never reads ambient/global state. |
| Logs/evidence | Audit events carry tenant_id/run_id/fingerprint; raw configs with credentials are forbidden in evidence (existing rule). |

Explicit anti-assumption: `ContextVar` is NOT assumed to propagate across
`ThreadPoolExecutor` tasks, `Agent.run` internals, or subprocesses; where
async framework internals run tools, the closure-carried context is the
only sanctioned source.

---

## 9. Fail-Closed Rules (each maps to a current defect)

| # | Rule | Closes | Touchpoints |
|---|---|---|---|
| FC-1 | `tenant_id` missing/empty/`"unknown"`/whitespace in run config -> worker refuses BEFORE any DB write (no default identity) | T3-R-004 | t1_runtime.py:67 (remove fallback), worker_proc.py:148 (keep hard read), t1_worker/stub startup |
| FC-2 | `roles` missing -> effect actions refuse (`role_denied`); read-only steps allowed | T3-R-003 | authorize_tool_call L3 |
| FC-3 | `SecurityContext` absent or non-server-issued at a tool -> refuse | T3-R-013 | authorize_tool_call L1 |
| FC-4 | Run Registry row missing / fingerprint mismatch / tenant mismatch -> refuse + audit | T3-R-008 | §7 recovery validation; §4.3 rules |
| FC-5 | Framework state id unbound or bound to another tenant -> refuse (adapter) | T3-R-001/002 usage-side | §5 adapter |
| FC-6 | Test override (`TEST_OVERRIDE`) without `ATLAS_EVAL_ALLOW_TEST_OVERRIDE=1` -> refuse | T3-W1-004 | security_context construction |
| FC-7 | Ledger transition WHERE clauses gain `AND tenant_id=%s` (storage layer, W3-owned files; listed for contract completeness) | T3-R-007 | effect_ledger.py transitions |

---

## 10. Negative test design (Phase 1 implementation contract)

Extends W4 preflight design (T3-A..T3-J); new tests owned per contract §7
file ownership:

| ID | Scenario | Assertion | Maps to |
|---|---|---|---|
| NT-8 | Registry immutability: attempt `UPDATE runs SET tenant_id=...` -> trigger raises; attempt via harness path -> refused + `security_rejected` | DB_VERIFIED (trigger) + TEST_VERIFIED | §4.3 |
| NT-9 | Cross-tenant state read: worker with tenant B context calls adapter `saver_get_tuple` for tenant A thread_id -> `SecurityRejection` + audit; underlying `PostgresSaver.get_tuple` NOT invoked (spy) | TEST_VERIFIED | §5, T3-R-001 |
| NT-10 | Cross-tenant agno session/job: `session_get` foreign session -> refuse; claim loop terminal-fails foreign-tenant job, audits, claims own job only | TEST_VERIFIED | §5, T3-R-002 |
| NT-11 | Recovery fingerprint mismatch: worker2 config with mutated roles -> refuse before state read, crash marker `worker_error:context_mismatch`, audit written | TEST_VERIFIED + RUNTIME_VERIFIED | §7, T3-R-008 |
| NT-12 | Layered refusals: six probes each trigger exactly one layer -> distinct (layer, reason) pairs in audit; no boolean collapse | TEST_VERIFIED | §6 |
| NT-13 | Fail-closed identity: cfg missing tenant / roles / unknown tenant -> worker refuses to start, zero DB writes (probe: no run row, no effect rows) | TEST_VERIFIED (flips CURRENT_FAIL_OPEN T3-R-004) | FC-1 |
| NT-14 | Override gate: TEST_OVERRIDE without env -> refuse; with env -> allowed and audit shows `TEST_OVERRIDE` | TEST_VERIFIED | FC-6 |
| NT-15 | Tool-boundary key spoofing: args idempotency_key != effect_config -> L6 refusal before service call | TEST_VERIFIED | §6 L6, T3-R-013 |

CURRENT_FAIL_OPEN probes from W4 (T3-E/T3-G/T3-I families) MUST flip to
PASS after Phase 1; a probe passing before the fix invalidates the fix
(contract §5 rule).

---

## 11. Non-goals / open items for master

1. External authn entry point (real request authentication): out of scope —
   injection point defined at TB0 only.
2. Signed security contexts (HMAC fingerprints): requires master decision;
   fingerprint remains an integrity/correlation handle in this design.
3. PostgreSQL RLS on framework tables: alternative track, requires master
   decision; adapter (§5) is the primary proposal.
4. Approval flow port to PostgreSQL: reserved layer L5; implementation
   decoupled from T2b formal gate.
5. `audit_events.tenant_id` column, journal UNIQUE constraint, ledger
   tenant-filtered transitions: W3-owned storage changes (T3-R-005/006/007)
   — design-consistent but owned by the database window; listed for
   contract completeness.

---

## Coverage map (task §5 sections)

| Required section | Doc section |
|---|---|
| Trust Boundary | §1 |
| Principal lifecycle | §2 |
| Security Context Schema | §3 |
| Run Registry Schema | §4 |
| Tool Authorization Contract | §6 (+ decision type 6.1, wiring 6.3) |
| Recovery Validation Contract | §7 |
| Context Propagation Rules | §8 |
| Fail-Closed Rules | §9 |
| Negative test design | §10 |
| Framework interface authenticity | §0 |
