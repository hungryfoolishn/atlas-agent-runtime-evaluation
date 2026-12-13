# T5 Integration & Regression Report

- Date: 2026-12-13
- Branch: `codex/t5-approval-core`
- Integration commits (this phase, chronological):
  - `7786048` feat(t5): enforce approval-aware runtime and adversarial integration
  - `8cfd887` merge(t5): integrate approval core into runtime adversarial branch
  - `5acd6f4` merge(t5): integrate runtime approval enforcement with approval core
  - `f151efb` fix(t5): integrate legacy tests and formal controller with approval lifecycle
  - `9b40ce4` fix(t5): resolve approval resource_id from worker effect config fallback
  - `bd6bd96` fix(t5): bind agno crash marker operation id and include approval credentials in formal effect shape
- Workspace at report time: clean except re-generated `reports/m2/preflight/*` evidence (re-running the M2 preflight regenerates timestamped evidence; historical values restored before commits).

## Scope

Integration of the T5 Approval Lifecycle into every legacy execution path without weakening T1-T4 security assertions:

- T2 stub worker (`atlas_eval._t2_stub_worker`): refund tool resolves the server-issued approval grant via `_approval_grant_for_effect` and passes it to `EffectService.execute_effect`.
- T2 formal controller (`atlas_eval.t2_controller`): creates a real PENDING request as the worker principal, approves it with a distinct `approval_admin` principal over the trusted RLS connection, then ships only `approval_id` + one-time `approval_token` inside the frozen effect config. `operation_id` stays controller-generated and shared by approval/effect/crash marker.
- Agno real worker (`atlas_eval.t1_worker`): effect config (now including approval credentials) is loaded into `ctx.effect_config`; the crash-after-effect marker uses `_refund_operation_id` so the marker is operation-bound.
- T1 runtime Agno tools: approval credentials are extracted from server-issued config (never business args identity), validated by `ApprovalService.validate_execution` on the same PostgreSQL connection as the EffectService, then consumed atomically with effect creation.

## Fixes made during integration

1. `_approval_grant_for_effect` resolves `resource_id` from `ctx.effect_config` with fallback to `cfg["effect"]` (stub workers keep effect credentials in cfg, not on the ctx field). Fix commit `9b40ce4`.
2. The Agno `_after_effect_commit_hook` wrote a legacy `run:action:booking` marker instead of the bound operation id, breaking `effect_marker_operation_bound`. It now uses `_refund_operation_id`. Fix commit `bd6bd96`.
3. The formal effect-config shape test now includes `approval_id`/`approval_token` (T5 boundary change to the frozen shape; documented, credentials only - no identity/role claims).
4. Legacy T3/T4 adversarial tests now create real approvals through `ApprovalService` (requester == executor, separate `approval_admin` approver, exact canonical args), and clean up `approval_requests` rows.

## Regression results

Environment: Windows, Python venv, PostgreSQL `atlas_eval_test`, `ATLAS_EVAL_PG_DSN=postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test`.

| Suite | Command | Result |
|---|---|---|
| T5 core + adversarial + T4 adversarial + T3 isolation | `pytest tests/test_t5_approval.py tests/test_t5_adversarial.py tests/test_t4_adversarial.py tests/test_t3_runtime_isolation.py -q` | 72 passed |
| T2 unit (Agno tool + DeepAgents refund tool) | `pytest tests/test_t2_agno_tool.py tests/test_t2_deepagents_refund_tool.py -q` | 30 passed |
| T2 controller / batch / preflight | `pytest tests/test_t2_controller.py tests/test_t2_batch_runner.py tests/test_t2_deepagents_preflight.py -q` | 39 passed |
| Full regression | `pytest tests -q` | **274 passed, 4 skipped, 0 failed** |

The 4 skips are `tests/test_t2_evidence.py` checks that require a DB-backed committed single-formal run artifact; they are environment-dependent by design and are exercised by the T2 formal pipeline.

## Contract deltas (declared)

- `cfg["effect"]` frozen shape gains `approval_id` and `approval_token`. Rationale: T5 requires every formal effect execution to carry a server-issued approval; the token is a bearer credential validated server-side and never treated as identity. Canonical args/hashes continue to exclude approval credentials.
- DeepAgents and Agno runtimes both execute through `_authorize_refund_effect_core` + `_approval_grant_for_effect`; there is no approval-free effect entry point in either runtime.

## Exit criteria

- T1-T4 suites all pass; no historical test deleted, skipped, or weakened.
- Every runtime path that can create an effect requires a valid, unconsumed, unexpired, tenant-local approval bound to the exact canonical args and operation id.
