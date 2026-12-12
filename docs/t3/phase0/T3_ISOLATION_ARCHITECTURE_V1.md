# T3 Isolation Architecture V1 — Master Consolidation (Phase 0 Gate)

Status: **FROZEN DRAFT — Phase 0 Gate review** (four window designs
consolidated; conflicts resolved; all framework interfaces verified against
installed sources).

## 1. Architecture overview

```text
Controller (TB0, trusted)
  │  issues run config: tenant_id + run_id + effect config (server-side)
  │  writes Run Registry + runtime_state_bindings
  ▼
Worker process (TB1, semi-trusted: config fingerprint re-validated
  against Run Registry at startup)
  │
  ├─ SecurityContext (W1: frozen 8-field dataclass, fingerprint = canonical
  │   payload hash; integrity + correlation handle, NOT a capability token)
  │
  ├─ DeepAgents compiled graph (TB2 model/tool args = untrusted)
  │     └─ Tenant-Aware Checkpointer Decorator (W2)   ← LangGraph persistence
  │           wraps PostgresSaver: 9 APIs (5 sync + 4 async), authorizes
  │           thread_id ownership via runtime_state_bindings before EVERY
  │           get_tuple / put / put_writes / list / delete_thread
  │           (Pregel loop calls ONLY get_tuple/put/put_writes — source-proven)
  │
  ├─ Agno Agent.run() per step (TB2)
  │     └─ TenantAwarePostgresDb (W3)                ← Agno persistence
  │           subclass wrapper: 10 SQL operation groups wrapped with binding
  │           checks (sessions/runs/jobs CRUD + claim + sweep), deployment_id
  │           upgraded to tenant-scoped stamp f"{tenant}:{worker}",
  │           job payload.tenant_id server-issued (wrapper force-overwrites)
  │
  ├─ EffectService (unchanged, T2 frozen protocol)   ← already tenant-filtered
  │     + audit_events/journal tenant columns (W4 migration plan)
  │
  └─ DB layer (TB4): runtime_state_bindings unique bindings + optional RLS
        as defense-in-depth (W4: 8 real-SQL experiments verified feasible —
        covers framework tables WITHOUT tenant columns via bindings join;
        transaction-local GUC only; pooled connections are the highest-risk
        engineering point → adapter-owned dedicated connections)
```

## 2. Design decisions (frozen)

| # | Decision | Rationale |
|---|---|---|
| D1 | Checkpointer Decorator (W2 Approach A) over Repository/RLS-only | 100% runtime-path coverage source-proven; graph.compile accepts the decorator transparently; low upgrade risk |
| D2 | TenantAwarePostgresDb subclass (W3 Approach 1) over Repository/RLS-only | Preserves Agno-native idempotency dedup/fencing/TTL byte-for-byte; verified method set |
| D3 | runtime_state_bindings table (W1) as the single thread/session↔tenant binding authority | The ONLY join point that gives the tenant-blind framework tables isolation without upstream changes (W4 E7 verified RLS-compatible via bindings join) |
| D4 | RLS as defense-in-depth only (W4) | Technically feasible (8 experiments) but pooled-connection GUC leakage is the top engineering hazard; adapter is the primary boundary |
| D5 | Deployment affinity upgraded to tenant-scoped stamp (W3) | Fixes T3-R-012 while preserving T2-verified behaviors bit-for-bit |
| D6 | Fail-closed everywhere (W1 FC-1..FC-7) | Removes "unknown" shared identity (T3-R-004); missing principal refuses all side effects |
| D7 | Authorization = 6-layer pipeline (W1 L1-L6), never a single boolean | Separates authentication/tenant/role/resource/approval/idempotency with per-layer audit |

## 3. Coverage analysis (bypass paths)

- LangGraph runtime: 100% covered (Pregel calls only get_tuple/put/
  put_writes — decorator rewrites all three + list/delete_thread + async).
- Direct SQL access to checkpoint tables: NOT covered by the decorator →
  DB RLS via runtime_state_bindings join (W4 E7) as defense-in-depth.
- Agno: all 10 SQL operation groups wrapped; bypass via direct PostgresDb
  instantiation prevented by construction (worker creates only the wrapper).
- Recovery: 5-step re-validation (registry row → context/tenant/fingerprint →
  state binding → claim affinity → refuse-with-crash-marker).
- Residual: DB admin/superuser/physical access — infrastructure layer, out
  of scope (documented).

## 4. T2 regression protection

Effect Protocol state machine, idempotency semantics, fencing, replay,
recovery counters, outer-transaction isolation — unchanged (W3 preserves
T2 queue behaviors item-by-item; W4 R1-R8 regression requirements).

## 5. Window designs (normative references)

- W1: `docs/t3/phase0/W1_TENANT_SECURITY_CONTEXT_DESIGN.md` (@ `384d1fe`)
- W2: `docs/t3/phase0/W2_LANGGRAPH_PERSISTENCE_ISOLATION_DESIGN.md` (@ `d737063`)
- W3: `docs/t3/phase0/W3_AGNO_PERSISTENCE_ISOLATION_DESIGN.md` (@ `524b80c`)
- W4: `docs/t3/phase0/W4_DATABASE_AND_TESTING_CONTRACT.md` (@ `b459b5e`)

## 6. Implementation-phase notes (for T3 Phase 1)

- EffectService connection rule stays: adapters own their connections;
  EffectService keeps its exclusive connection (no cross-contamination).
- W2 async APIs are future-proofing (harness is sync today).
- `t2-t2-` session prefix: T2 controller uses `t2run-{hex}` run_ids — no
  collision (W3 confirmed).
- The legacy `worker_proc.py` path and the W4 stub remain outside the
  isolation boundary (test-only artifacts).
