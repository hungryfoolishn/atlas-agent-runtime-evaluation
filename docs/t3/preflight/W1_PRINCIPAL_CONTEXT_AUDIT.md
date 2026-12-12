# T3 Preflight W1 — Principal / Tool Context Isolation Audit

- Audit baseline: `9570063` (branch `codex/t1-t6-evaluation-harness`);
  audited in worktree branch `codex/t3-preflight-w1-principal` @ `71a0296`.
- Scope: trusted tenant-identity provenance and Principal cross-talk risk
  across `Authenticated Request -> Principal Construction -> RunContext ->
  Agent Invocation -> Runtime Tool -> Business Service`.
- Evidence levels: CODE_VERIFIED / TEST_VERIFIED / DB_VERIFIED /
  RUNTIME_VERIFIED / INFERRED / NOT_VERIFIED (per AUDIT_TEMPLATE.md).
- Read-only audit; no runtime/protocol/test changes.

---

## 1. Audit scope + files examined

| File | Lines examined | Relevance |
|---|---|---|
| `src/atlas_eval/models.py` | 1-33 (whole) | `Principal` (frozen slots, L12-15), `RunContext.create` (L18-22) |
| `src/atlas_eval/security.py` | 21-32 (`authorize_tool`), 35-124 (`ApprovalService`) | authorization primitive + approval chain |
| `src/atlas_eval/t1_runtime.py` | 50 (`principal` override), 54-67 (`effective_principal`), 182-270 (DeepAgents `execute_refund_tool`), 466-475 (crash hook), 534-620 (Agno `execute_refund`) | runtime identity source + effect tool boundary |
| `src/atlas_eval/t1_worker.py` | 160-215 (`run_agno_worker`: PostgresDb, session id, Agent construction, `ctx.effect_service`), 187-191 comment contract | worker-side principal/context wiring |
| `src/atlas_eval/effects/service.py` | 854-860 (`_tenant_of` fail-closed), 881-886 (`_guard_exclusive_connection`) | business-service identity enforcement |
| `src/atlas_eval/t2_controller.py` | 495-560 (effect config, tenant-scoped idempotency key, `base_cfg`) | server-side identity issuance |
| `src/atlas_eval/_t2_stub_worker.py` | 125-170 | stub tool tenant handling |
| `src/atlas_eval/adapters/deepagents_langgraph.py` | 9-40 (`register_harness_profile` global), 45-90 (`build_deepagents_graph`) | process-global framework registration |
| `src/atlas_eval/adapters/agno_agentos.py` | 9-31 (`build_agno_agent`), 34-60 (`build_agentos_app`) | Agent/AgentOS construction + sharing |
| `src/atlas_eval/worker_proc.py` | 148 (`tenant_id = cfg["tenant_id"]` hard read) | legacy worker tenant handling |
| `src/atlas_eval/t1_batch.py` | 76 (fixed `tenant-t1`), 154 | batch scope note |
| `tests/` | grep `tenant_scope|authorization|authorize` → 0 runtime-path hits | negative-test coverage gap |

Grep sweeps performed: `register_harness_profile`, `effective_principal`,
`ContextVar`, `threading.local`, `ctx.principal =`, `RunContext(`,
`build_agentos_app`, `authorize_tool`, `DELETE` (cleanup audit) — results
cited inline.

## 2. Core call chains traced

### 2.1 Identity issuance chain (positive: server-side, closed)

```
t2_controller.py:527-549  base_cfg{run_id, tenant_id, effect{...}}   [server]
  -> worker_cfg() JSON config file (server-written, model cannot write)
    -> t1_worker.py:160-191  T1RuntimeContext(cfg=..., principal=None)
      -> t1_runtime.py:54-66  effective_principal
           = ctx.principal (override) OR Principal(worker_id, cfg.tenant_id)
        -> t1_runtime.py:202/566  tenant_id = ctx.effective_principal.tenant_id
        -> payload includes tenant (t1_runtime.py:213/568; stub L131-137)
        -> effects/service.py:854  _tenant_of(principal)  [fail-closed]
          -> UNIQUE (tenant_id, idempotency_key)  [DB layer]
```

Tenant NEVER enters tool args (DeepAgents L185-193 `args = {booking_id,
refund_amount, currency, reason, idempotency_key}`; Agno L543-548 same;
stub L131-141 same) — contract §2 implemented in all three tool paths
(CODE_VERIFIED). A model-injected `tenant_id` arg key is structurally
ignored: the tool functions do not declare a tenant parameter.

### 2.2 Identity consumers

- `EffectService._tenant_of` (service.py:854-860): `getattr(principal,
  "tenant_id")`, raises `EffectProtocolError` when missing/empty —
  **fail-closed** at the business-service boundary (CODE_VERIFIED).
- DB isolation: `UNIQUE (tenant_id, idempotency_key)` on
  `atlas_eval.effect_ledger`; verified live in the Phase 2 batch 8-run
  concurrency test (per-run `(run_id, tenant_id)` effect-row binding
  asserted) — DB_VERIFIED (RUNTIME_VERIFIED locally).
- `RunContext` / `RunContext.create` (models.py:18-22): **zero callers**
  in the runtime chain (grep CODE_VERIFIED) — the approval/budget chain is
  disconnected from T2 tools.
- `authorize_tool` (security.py:21): **zero callers** anywhere (grep
  CODE_VERIFIED) — role/tenant authorization is never enforced.
- `ApprovalService` (security.py:35): SQLite/M1 primitive, no T2 runtime
  wiring.

### 2.3 Context isolation mechanisms (inventory)

| Mechanism | Usage | Tenant-cross-talk risk |
|---|---|---|
| `ContextVar` / `threading.local` | **none** (grep: no hits) | n/a |
| Module globals | `register_harness_profile` (deepagents_langgraph.py:37) — process-global per provider key; payload = `general_purpose_subagent` enablement ONLY, no tenant data | none for tenant; pattern risk for future tenant-scoped profiles (T3-W1-006) |
| Singletons | none observed for services; `EffectService` is per-call (DeepAgents tool L234-235: fresh `pg.connect()` + service per invocation) or per-worker (`t1_worker.py:189 ctx.effect_service = EffectService(connect())`) | per-process isolation; see T3-W1-005 |
| Tool closure (`ctx`) | per worker process: each attempt is a separate OS process with its own `T1RuntimeContext` (controller spawns worker subprocesses); `ctx.store` dict is process-local | isolated (CODE_VERIFIED) |
| Agent/State reuse (Agno) | `Agent(...)` constructed fresh per step (t1_worker.py:206-214); session id namespaced `t2-{run_id}` / `t1-{run_id}` (t1_runtime `agno_session_id`); shared `db_schema="agno_eval"` across runs, isolation by session id only | session-id namespace reliance (T3-W1-008) |
| AgentOS | `build_agentos_app` has zero formal-path callers (grep) | NOT_VERIFIED — no code path exists |
| ThreadPoolExecutor | preflight/batch runner threads spawn SUBPROCESSES (t1_controller pattern); no shared ctx objects across threads | isolated (CODE_VERIFIED) |
| async tasks | none in harness runtime | n/a |

## 3. Findings

| ID | Severity | Evidence | Title |
|---|---|---|---|
| T3-W1-001 | P1 | CODE_VERIFIED | Authorization primitive (`authorize_tool`) and approval chain unwired — effect tool boundary has no role/tenant-resource enforcement |
| T3-W1-002 | P1 | CODE_VERIFIED | Missing tenant falls back to shared `"unknown"` identity (fail-open default), colliding with the fail-closed service |
| T3-W1-003 | P2 | CODE_VERIFIED | `idempotency_key`/`booking_id` accepted from model tool args without server-side verification against `ctx.effect_config` |
| T3-W1-004 | P2 | CODE_VERIFIED | Untyped `ctx.principal` override channel bypasses config-derived identity |
| T3-W1-005 | P2 | CODE_VERIFIED | Per-worker `EffectService` connection has no explicit lifecycle close (hangs until process exit) |
| T3-W1-006 | P3 | CODE_VERIFIED | Process-global `register_harness_profile` — safe today (no tenant payload), risky pattern for future tenant-scoped profiles |
| T3-W1-007 | P3 | CODE_VERIFIED | Mutable `cfg` dict and `ctx.store` carry identity-adjacent state without immutability enforcement |
| T3-W1-008 | P3 | CODE_VERIFIED | Agno session namespace isolation relies solely on session-id prefix derivation from `cfg["effect"]` presence |

### T3-W1-001 — Authorization unwired at the effect tool boundary (P1, CODE_VERIFIED)

`security.py:21-32` defines `authorize_tool(principal, *, required_role,
resource_tenant_id)` — a grep over `src/atlas_eval/**` shows **zero
call sites**. `models.Principal.roles` is always the empty `frozenset()`
(models.py:12-15; no construction site populates roles). `ApprovalService`
(security.py:35-124) is SQLite/M1-only and never invoked by
`execute_refund` (DeepAgents t1_runtime.py:182-270, Agno :534-620, stub
_t2_stub_worker.py:125-170).

Impact: a "trusted principal" exists, but the business-effect tool performs
NO role check and NO tenant-resource check — the only guarantee today is
that the principal itself is harness-issued. Any future code path that
lets a lower-trust actor construct or influence `T1RuntimeContext` inherits
unrestricted effect authority. The M1 approval flow (`RunContext`,
`ApprovalService`) is dead code from the T2 runtime's perspective.

Recommended fix (Phase 3): call `authorize_tool(ctx.effective_principal,
required_role="effect_operator", resource_tenant_id=tenant_id)` at the top
of both `execute_refund` implementations; port `ApprovalService` storage to
PostgreSQL or declare it out of scope explicitly; add roles to the
controller-issued principal config.

### T3-W1-002 — Missing tenant defaults to shared "unknown" identity (P1, CODE_VERIFIED)

`t1_runtime.py:66-67`:
```python
return Principal(
    principal_id=self.cfg.get("worker_id", "unknown"),
    tenant_id=self.cfg.get("tenant_id", "unknown"),
)
```
vs `effects/service.py:854-860` which raises `EffectProtocolError` on a
missing tenant. The two layers disagree: a run config without `tenant_id`
yields a *valid-looking* principal with tenant `"unknown"`, the idempotency
key becomes `unknown:execute_refund:{booking_id}` (t2_controller.py:517
derives the key from `tenant_id`), and the effect service ACCEPTS it
(fail-open at the runtime layer, fail-closed only at the service layer).
Two malformed concurrent runs would therefore share one identity namespace
and one idempotency key -> silent cross-run effect replay under another
run's identity. Contrast: legacy `worker_proc.py:148` reads
`cfg["tenant_id"]` directly and fails loudly — three different missing-
tenant behaviors across three worker paths.

Impact: default/implicit tenant issuance violates fail-closed; the shared
"unknown" identity defeats per-tenant key isolation for malformed configs.

Recommended fix: `effective_principal` must raise (e.g.
`EffectProtocolError("run config missing tenant_id")`) instead of
defaulting; align `worker_proc`/`t1_worker`/`_t2_stub_worker` on one
behavior.

### T3-W1-003 — Model-controlled `idempotency_key` / `booking_id` unverified at the tool boundary (P2, CODE_VERIFIED)

The frozen contract (§2 / docs/t2/T2_RUNTIME_CONTRACT_V1.md) says the
idempotency key is harness-issued. In code, the key arrives as a MODEL tool
argument: `execute_refund_tool(..., idempotency_key)` (t1_runtime.py:182)
and `execute_refund(..., idempotency_key)` (:534) pass it straight into
`service.execute_effect(idempotency_key=...)` (:255-261, :582-590) without
comparing against the authoritative `cfg["effect"]["idempotency_key"]`
(available as `ctx.effect_config`, t1_worker.py:188-190). The server-side
control that exists is POST-HOC: the controller asserts
`args_digest == expected_args_digest` and `payload_hash_binding` in its
assertion suite (t2_controller.py:685-709) — a verification, not an
enforcement.

Impact: within the same tenant, a deviating (non-scripted) model could
submit a different key or booking_id and the tool would execute it against
the ledger; only the evaluation assertion layer would notice afterwards.
Cross-tenant spoofing is NOT possible (tenant comes from the principal and
the DB key scope is `(tenant_id, idempotency_key)`), so severity is P2, not
P1.

Recommended fix: tool-boundary check
`if idempotency_key != ctx.effect_config["idempotency_key"]: raise
EffectProtocolError("idempotency_key_mismatch")` (same for `booking_id`),
plus a negative test.

### T3-W1-004 — Untyped principal override channel (P2, CODE_VERIFIED)

`t1_runtime.py:50`: `principal: Any = None  # explicit override (tests);
carries tenant_id`. `effective_principal` prefers this attribute
unconditionally (`:57-59`). Nothing type-checks it; `EffectService
._tenant_of` accepts any object with a truthy `tenant_id` attribute
(service.py:854-860). Grep shows no production assignment (`ctx.principal
=` has zero hits — only test doubles would set it), so today the channel is
inert, but it is an unguarded identity-injection point by construction.

Recommended fix: type it `Principal | None`, assert
`isinstance(value, Principal)` in the property, or remove the override and
let tests inject via cfg.

### T3-W1-005 — Per-worker EffectService connection lifecycle (P2, CODE_VERIFIED)

Two wiring styles coexist: DeepAgents `execute_refund_tool` opens a fresh
connection per tool call and closes it via `service.close()` in a `finally`
(t1_runtime.py:234-266) — correct; Agno path constructs
`ctx.effect_service = EffectService(connect())` ONCE per worker process
(t1_worker.py:189) and the journal executor writes through
`ctx.effect_service.conn` (t1_runtime.py:571-576) with **no close()
anywhere** in the worker (grep `effect_service.close` -> none). The
connection stays open until process death; on the normal completion path
it is abandoned with possible lingering open transaction state.

Impact: resource leakage per agno worker (bounded: one per process), no
tenant cross-talk (the connection is process-exclusive per the frozen §5
rule and the exclusive-connection guard). Severity P2 for lifecycle
hygiene, not isolation.

Recommended fix: register the service on the ctx with an explicit
`close()` in the worker's exit path (and on the `finally` of
`run_agno_worker`), or reuse the DeepAgents per-call pattern.

### T3-W1-006 — Process-global `register_harness_profile` (P3, CODE_VERIFIED)

`adapters/deepagents_langgraph.py:37` registers a `HarnessProfile` per
model provider key. The registered payload only toggles
`general_purpose_subagent` (no tenant data). Workers are separate OS
processes, so cross-worker contamination is impossible; repeated
in-process registration is content-identical and additive. Risk is
prospective: if a future profile carries tenant- or run-scoped state, the
process-global registry becomes a cross-talk vector.

Recommended fix: keep profile registration tenant-free (add a comment
contract), or scope registration per graph build if deepagents supports it.

### T3-W1-007 — Mutable identity-adjacent state (P3, CODE_VERIFIED)

`T1RuntimeContext.cfg` is a plain mutable dict carrying `tenant_id`/
`run_id`; `ctx.store` is a shared mutable dict; `models.Principal` is
frozen+slots (immutable, positive) but `T1RuntimeContext.principal` is
`Any` (see T3-W1-004). No tool mutates `cfg` (grep of tool bodies), and
execution is single-threaded per process, so no live race — the finding is
the absence of structural immutability for the identity source.

Recommended fix: freeze `base_cfg` (`types.MappingProxyType`) after
controller issuance or pass an immutable dataclass config into workers.

### T3-W1-008 — Agno session namespace isolation rests on prefix derivation (P3, CODE_VERIFIED)

All agno runs share `db_schema="agno_eval"` (t1_worker.py:177);
isolation between runs/candidates relies entirely on
`agno_session_id(cfg)` = `t2-{run_id}` when `cfg["effect"]` exists, else
`t1-{run_id}` (t1_runtime.py, agno_session_id). Agent objects are created
fresh per step (t1_worker.py:206-214) — no Agent/tool instance reuse
across runs (positive). `build_agentos_app` / AgentOS has zero formal-path
callers (grep) — AgentOS shared-context risk is NOT_VERIFIED (no code
path). The fragility: if a future config omits `effect` for a T2 run, the
session silently lands in the `t1-` namespace (same class of default as
T3-W1-002, lower impact because session ids still contain the unique
run_id).

Recommended fix: derive the namespace from an explicit `scenario_family`
config key instead of key-presence sniffing; keep AgentOS out of formal
experiments or audit its context handling before first use.


## 4. Negative test contract (per task §4.C — to be implemented, all
currently NOT_VERIFIED unless noted)

| ID | Contract | Current status | Expected evidence level after implementation |
|---|---|---|---|
| NT-1 | Client-supplied tenant: a model/args-provided `tenant_id` field must NEVER become the effective identity — assert `payload["tenant_id"] == ctx.effective_principal.tenant_id` and that the tool signature does not accept tenant args (signature introspection) | Partially provable today by signature check (CODE_VERIFIED); behavioral test missing | TEST_VERIFIED |
| NT-2 | Model tampering: scripted model emits an extra `tenant_id` arg key -> tool ignores it; committed effect payload tenant == principal tenant; args_digest assertion still binds the frozen arg set | NOT_VERIFIED (no test) | TEST_VERIFIED |
| NT-3 | Key spoofing: tool args with `idempotency_key != cfg.effect.idempotency_key` must be REFUSED at the tool boundary (requires T3-W1-003 fix). Today: tool executes + controller assertion fails afterwards — test documents current FAIL | Implementable now as an expected-failure probe; enforcement test blocked on fix | TEST_VERIFIED |
| NT-4 | Missing/default tenant fail-closed: cfg without `tenant_id` must raise before any effect submission (requires T3-W1-002 fix). Today the run proceeds as tenant `"unknown"` — this negative test FAILS against current code and is the regression gate for the fix | Current behavior is fail-open (CODE_VERIFIED) | TEST_VERIFIED |
| NT-5 | Tenant immutability across the chain: `Principal` frozen (models.py:12) + identical `tenant_id` observed at worker1/worker2, attempt0/attempt1, tool_started args, payload, ledger row and journal row for one run | DB-level binding partially proven by batch 8-run test (DB_VERIFIED for `(run_id, tenant)` pairing); explicit cross-attempt immutability test missing | DB_VERIFIED + TEST_VERIFIED |
| NT-6 | Context cross-talk: (a) two workers in one process must not share `T1RuntimeContext`/`effect_service`; (b) `EffectService` on the event connection must be rejected by `_guard_exclusive_connection` (service.py:881; already TEST_VERIFIED in test_effects_protocol.py::test_service_on_shared_event_connection_is_rejected); (c) `register_harness_profile` registrations carry no tenant state | (b) TEST_VERIFIED; (a)/(c) missing | TEST_VERIFIED |
| NT-7 | Agno isolation: two runs sharing `db_schema="agno_eval"` must not read each other's sessions (`read_agno_session_progress` filtered by session id — CODE_VERIFIED positive), Agent instances not reused across runs (CODE_VERIFIED), session namespace collision attempt (t1 cfg-shape drift) rejected | NOT_VERIFIED as an executable test | TEST_VERIFIED |

Suggested home: extend `tests/test_t2_deepagents_refund_tool.py` (W2) and
`tests/test_t2_agno_tool.py` (W3) for NT-1/2/3/7; NT-4 belongs to a new
`t1_runtime`-level unit test (owner: effects/runtime — master assign);
NT-5/NT-6 extend the existing effects protocol suite.

## 5. Unverified assumptions

1. "Authenticated Request" stage: the harness has NO external client entry
   point — identity issuance starts at the controller's in-process config.
   Whether a future production API would pass client-controlled fields into
   `base_cfg` is out of code scope (INFERRED risk, NOT_VERIFIED).
2. Agno `AgentOS` shared-context behavior is unassessable: no formal-path
   usage exists (NOT_VERIFIED).
3. DeepAgents `HarnessProfile` registry behavior under many distinct
   providers in one process is untested (INFERRED benign — additive merge,
   constant payload).
4. The scripted-model path is the only model path exercised; a live LLM
   issuing arbitrary tool args is untested end-to-end (the controller's
   args_digest assertions are the designed backstop).

## 6. Evidence gaps

1. No runtime-path test exercises `authorize_tool`, `ApprovalService`, or
   `RunContext` — the M1 security primitives cannot be promoted to
   TEST_VERIFIED without wiring.
2. No test asserts fail-closed behavior for a missing `tenant_id` (NT-4)
   — the P1 defaulting finding is currently only code-readable.
3. Cross-attempt principal immutability (NT-5) is DB-verified for
   `(run_id, tenant)` pairs only via the Phase 2 batch test; no direct
   principal-level assertion exists.
4. Agno session namespace drift (T3-W1-008) has no executable probe.
5. DB_VERIFIED statements in this report come from the local formal batch
   (8 runs, Phase 2 batch A evidence); remote-PostgreSQL runs will need
   re-verification at T3 execution time.

---

## Summary counts

- Findings: **8** — P0: **0**, P1: **2** (T3-W1-001 authorization unwired,
  T3-W1-002 missing-tenant fail-open), P2: **3** (T3-W1-003/004/005),
  P3: **3** (T3-W1-006/007/008).
- Positive confirmations (no finding): tenant never enters tool args in all
  three tool paths; service-layer identity check is fail-closed; effect
  service connections are process-exclusive; Agno agents/sessions are
  per-run namespaced; no `ContextVar`/`threading.local`/shared-global
  tenant state exists in the harness.
