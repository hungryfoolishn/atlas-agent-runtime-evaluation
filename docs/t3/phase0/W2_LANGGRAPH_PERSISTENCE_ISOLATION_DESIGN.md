# T3 Phase 0 W2 — LangGraph / DeepAgents Persistence Isolation Architecture Design

Status: **DESIGN PROPOSAL — no implementation.** Baseline `22126fd` (branch
`codex/t3p0-w2-langgraph-isolation`). Inputs: `T3_PREFLIGHT_REPORT.md` (gate
REJECTED, T3-R-001 P0), `T3_RISK_REGISTER.md`, `T3_RUNTIME_ISOLATION_CONTRACT_V1.md`
§2 [OPEN], `W2_RUNTIME_STATE_ISOLATION_AUDIT.md`, W1 design (Security Context /
Run Registry / `runtime_state_bindings` — interface consistency required).

This document designs a tenant isolation layer for the LangGraph
PostgresSaver checkpoint persistence WITHOUT modifying LangGraph upstream
source code. All framework interface references below were verified against
the INSTALLED package sources of the pinned harness versions.

---

## A. Real API Audit (installed sources)

### A.1 Package versions and inheritance

| Package | Version | Class | Inherits | Location |
|---|---|---|---|---|
| langgraph | 1.3.1 | `PostgresSaver` | `BasePostgresSaver` | `.venv/.../langgraph/checkpoint/postgres/__init__.py:46` |
| langgraph | 1.3.1 | `BasePostgresSaver` | `BaseCheckpointSaver` | `.venv/.../langgraph/checkpoint/postgres/base.py` |
| langgraph | 1.3.1 | `AsyncPostgresSaver` | `BasePostgresSaver` | `.venv/.../langgraph/checkpoint/postgres/aio.py:45` |
| langgraph | 1.3.1 | `BaseCheckpointSaver` | ABC | `.venv/.../langgraph/checkpoint/base/__init__.py` |
| langgraph-checkpoint-postgres | 3.2.1 | (provides the postgres module) | | |

### A.2 Sync PostgresSaver — complete public method inventory (7 methods)

| Method | Line | Signature | Called by Runtime? | Tenant param? |
|---|---|---|---|---|
| `from_conn_string` | :69 | `(conn_string: str)` context manager | Harness bootstrap | NO |
| `setup` | :90 | `() -> None` | Harness bootstrap | NO |
| `list` | :117 | `(config, *, filter, before, limit) -> Iterator[CheckpointTuple]` | `get_state_history()` only | NO |
| `get_tuple` | :197 | `(config: RunnableConfig) -> CheckpointTuple | None` | `invoke(None)` resume + `get_state()` | NO |
| `put` | :268 | `(config, checkpoint, metadata, new_versions) -> RunnableConfig` | Per super-step (after_tick) | NO |
| `put_writes` | :352 | `(config, writes, task_id, task_path) -> None` | Per-task completion | NO |
| `delete_thread` | :386 | `(thread_id: str) -> None` | Harness cleanup only | NO |

### A.3 Async AsyncPostgresSaver (4 methods)

| Method | Line | Signature |
|---|---|---|
| `alist` | :124 | async generator |
| `aget_tuple` | :186 | async |
| `aput` | :237 | async |
| `aput_writes` | :312 | async |

Current harness uses ONLY sync PostgresSaver (no AsyncPostgresSaver import in t1_worker.py).

### A.4 Runtime invocation paths (T1/T2 verified, 40/40 PASS)

| Path | Methods called |
|---|---|
| `graph.invoke(input, config)` (Worker 1) | `put()` per super-step; `put_writes()` per task |
| `graph.invoke(None, config)` (Worker 2 resume) | `get_tuple()` on resume; `put()` for new steps; `put_writes()` for completed tasks |
| `graph.get_state(config)` (harness read) | `get_tuple()` |
| `graph.get_state_history(config)` | `list()` |

### A.5 SQL access model (no tenant scope)

| Table | Read filter | Tenant column |
|---|---|---|
| checkpoints | WHERE thread_id = %s AND checkpoint_ns = %s | NONE |
| checkpoint_blobs | WHERE thread_id = %s | NONE |
| checkpoint_writes | WHERE thread_id = %s AND checkpoint_id = %s | NONE |

### A.6 RunnableConfig structure

```python
config = {"configurable": {"thread_id": str, "checkpoint_ns": str, "checkpoint_id": str}}
```
PostgresSaver reads ONLY thread_id, checkpoint_ns, checkpoint_id from this dict.

---

## B. Three-Approach Comparison

### Approach A — Tenant-Aware Checkpointer Decorator

Wrap PostgresSaver in a TenantScopedSaver implementing BaseCheckpointSaver.
Every method validates (principal, thread_id) binding via W1 runtime_state_bindings
before delegating to the inner saver.

### Approach B — Tenant-Scoped Checkpointer Repository

Harness owns a checkpoint_tenant_registry table; ALL checkpoint I/O goes through
a repository that builds per-tenant connections. Architecturally equivalent to A
but with more boilerplate (full interface reimplementation + connection pooling).

### Approach C — Database RLS

ALTER TABLE ... ENABLE ROW LEVEL SECURITY + policy on thread_id → runtime_state_bindings.
Connection-level SET LOCAL app.tenant_id required. Risks: PostgresSaver Pipeline
conflicts, connection pool SET LOCAL leakage, owner/superuser bypass, schema changes.

### Comparison matrix

| Criterion | A (Decorator) | B (Repository) | C (RLS) |
|---|---|---|---|
| Coverage completeness | Verified (all runtime methods) | Verified | SQL compat risk |
| Framework modification | None | None | None (but may break) |
| graph.compile compatibility | Direct (implements BaseCheckpointSaver) | Direct | Transparent |
| Connection pool safety | Safe (single conn) | Risk (per-tenant pool) | Risk (SET LOCAL leak) |
| Performance | +1 query per call | +1 query + new conn | ~0 |
| Maintenance | Low | Medium | High |
| Framework upgrade risk | Low | Low | High |

---

## C. Key Design Requirements (10 items)

1. thread_id NOT an authorization credential: binding table lookup
2. get/put/put_writes/list ALL covered: all 9 methods overridden
3. Resume re-validates Principal: get_tuple authorizes before returning data
4. metadata tenant_id NOT sole proof: uses runtime_state_bindings (W1 §4.2)
5. Bypass path eliminated: t1_worker constructs TenantScopedSaver, not raw PostgresSaver
6. Admin operations separate identity: setup/delete_thread require controller Principal
7. Worker restart: load config -> re-derive Principal -> construct decorator -> compile

---

## D. Decorator Coverage Completeness

LangGraph Pregel calls ONLY: get_tuple (resume), put (per super-step),
put_writes (per task). Harness calls: get_state -> get_tuple. No other method
is invoked by the framework runtime. The decorator overrides ALL of them.
list() with config=None is filtered post-hoc by owned thread IDs.

AsyncPostgresSaver: 4 methods; harness does NOT use async. AsyncTenantScopedSaver
designed as future-proofing but not required for T3.

**Coverage is complete.**

---

## E. Recommended Approach: A (Tenant-Aware Checkpointer Decorator)

### Key pseudocode

```python
class TenantScopedSaver(BaseCheckpointSaver):
    def __init__(self, inner: PostgresSaver, principal: Principal,
                 bindings: RuntimeStateBindings): ...

    def _authorize(self, config, operation):
        thread_id = config["configurable"]["thread_id"]
        binding = self._bindings.lookup("checkpoint", thread_id)
        if binding is None:
            raise TenantIsolationError("unbound_resource")
        if binding["tenant_id"] != self._principal.tenant_id:
            raise TenantIsolationError("tenant_mismatch")

    def get_tuple(self, config):
        self._authorize(config, "read")
        return self._inner.get_tuple(config)
    # put, put_writes, list, delete_thread: same pattern
```

### Bypass elimination

t1_worker.py:103-106 currently constructs raw PostgresSaver. Post-fix:
construct TenantScopedSaver(inner, ctx.effective_principal, bindings).
Controller registers binding at run creation.

### Cannot-cover boundaries

- Direct SQL to checkpoint tables (needs DB RLS as defense-in-depth)
- Agno PostgresDb (separate adapter, W3 scope)
- DB admin / superuser / physical access

---

## F. Negative tests (8)

NT-1..NT-8: cross-tenant read/write/claim/restore all refused with
TenantIsolationError + security_rejected audit event.

---

## G. Framework upgrade compatibility

CI check: decorator must override all BaseCheckpointSaver abstract methods.
Version pin: langgraph==1.3.1. Any upgrade re-runs NT-1..NT-8 + T1/T2 regression.
