# T3 Phase 1 Contract Addendum V1.2

Status: FROZEN by master (2026-12-12), extends `T3_PHASE1_PUBLIC_CONTRACT.md` V1 without modifying it.
Based on: W2 Stage-1 source review findings (langgraph 1.3.1, langgraph-checkpoint 4.3.2,
langgraph-checkpoint-postgres 3.2.1, agno 3.3.2, deepagents 0.7.47) + W1 delivery review.

## A. Error codes (extends contract §6.4)

Added: `external_id_conflict` — binding external-id uniqueness conflict at
`RunRegistry.create_binding`. The `__migration__` sentinel tenant is the frozen
marker for migration-report audit events (never `unknown`, never read by runtime).

## B. Repository API (extends contract §4)

- `list_bindings(tenant_id, resource_type, run_id=None) -> list[BindingRecord]`
  read-only, tenant-scoped by construction. Consumers: adapter `list(None)`
  containment, controller sweep/list operations.
- Resource-type literals (contract §3 stands): `langgraph_thread` | `agno_session`
  | `agno_run` | `agno_job`. The literal `checkpoint` is NOT valid.

## C. Migration rulings (M1-M9)

- M7 composite FK (`effect_ledger -> runs`) and M8 REVOKE are OPT-IN strict mode
  (`ATLAS_EVAL_STRICT_REGISTRY_ANCHORING=1` / `strict_registry_anchoring=True`).
  Default mode restores T2 compatibility. Standing resolution of the T2
  regression vs hardening conflict; strict mode is exercised by dedicated tests.
- M1 re-backfills legacy `runs.security_fingerprint` under the frozen canonical
  formula (idempotent; `security_fingerprint` immutability starts at first
  non-NULL per M9).
- M3 covers `langgraph_thread` (t1-{run_id}) and `agno_session` (t2-{run_id})
  namespaces and extends to `agno_run` / `agno_job` external ids where derivable
  from existing linkage; unresolvable ids are quarantined. Quarantine rows are
  never readable by any repository API.

## D. Framework adapter rulings (W2 Stage 2)

1. `TenantScopedSaver` (LangGraph): guards get/get_tuple/list/put/put_writes/
   get_delta_channel_history via `assert_resource_ownership('langgraph_thread',
   thread_id)` before any delegation. `list(config=None)` is fail-closed for
   worker principals. `delete_thread` / `delete_for_runs` / `copy_thread` /
   `prune` are controller-only. Async family: same guards or explicit
   fail-closed refusal; no raw async delegation. Wrapper completeness is
   asserted by an explicit public-surface allowlist test.
2. `TenantAwarePostgresDb` (Agno): resolves session_id/run_id/job_id to
   `runtime_state_bindings` BEFORE delegation. `enqueue_job` forces
   `user_id = tenant_id`, overwrites `payload['tenant_id']` server-side, and
   requires tenant-scoped `deployment_id`. `claim_job` preserves T2 semantics:
   `FOR UPDATE SKIP LOCKED`, fencing attempt+1, bounded polling, foreign-claim
   observability (foreign -> terminal-fail + audit). cancel/release/requeue/
   continue/cleanup are controller-only or fail-closed.
3. Controller contexts: `principal_type='controller'`, fail-closed construction;
   raw controller read paths (t1_runtime, t2_controller, t1_controller) go
   through tenant-scoped wrappers.
4. Tool authorization: `authorize_tool` is the frozen repository method name;
   `booking_id_mismatch` originates at the W2 tool boundary (L6).
5. Agno framework tables keep no tenant column: adapter-level checks are the
   primary control; RLS applies to `atlas_eval.*` tables only (contract-accepted).

## E. Environment rulings

- Per-window `PYTHONPATH=<repo>/src` is mandatory for all test runs; the shared
  `.venv` editable install points elsewhere and must not be relied upon.
- `reports/m2/**` committed evidence files must not be regenerated/modified by
  test runs without master flagging; worker log/pid/config artifacts under
  reports/ stay untracked.
- DSN for all DB-backed work: `postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test`.
