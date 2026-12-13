# T6 Phase 1 Implementation Plan

## Worktree ownership

| Window | Branch | Scope | Allowed files |
|---|---|---|---|
| W1 | `codex/t6-phase1-w1-budget-core` | Budget schema/service/atomic reservation/usage idempotency/audit | `src/atlas_eval/budget*`, schema migration, W1 tests/docs |
| W2 | `codex/t6-phase1-w2-deepagents` | DeepAgents/LangGraph guards and runtime tests | DeepAgents adapter/runtime guard code, W2 tests/docs |
| W3 | `codex/t6-phase1-w3-agno` | Agno model/tool guards and runtime tests | Agno adapter/runtime guard code, W3 tests/docs |
| W4 | `codex/t6-phase1-w4-integration` | Cross-runtime integration, recovery, independent validation | shared integration tests/docs, no duplicate core implementation |

All windows branch from the committed baseline doc commit. No window may modify another window's files. Integration and final report are main-window-only.

## Sequence

1. W1 implements PostgreSQL schema, BudgetService, atomic reservation, idempotent usage, audit, and core tests.
2. Main freezes the W1 public interface and commits integration-ready core.
3. W2 and W3 integrate their respective runtimes against the frozen interface.
4. W4 builds cross-runtime, recovery, concurrency and failure-window validation.
5. Main performs integration, full regression, independent audit and Phase 1 gate.
