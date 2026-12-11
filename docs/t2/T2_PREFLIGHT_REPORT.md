# T2 Preflight Report — Runtime Side-Effect Idempotency & Crash Window Readiness

**Verdict: `T2_PREFLIGHT_PASSED_WITH_LIMITATIONS`** (consolidated from four specialist audits + master cross-check, 2026-12-11)

- Base: T1 runtime-integration accepted (`49ba28e`, 40/40 runs) → evidence commit `0bb23ae` → preflight baseline `53967b6`.
- Machine-readable audit: `reports/t2/preflight/audit.json` (live ledger schema, protocol semantics 5/5, payload hash stability).
- Four specialist read-only audits (Codex worktree sessions, baseline `53967b6`, clean tree):
  1. Effect Ledger protocol audit ("1号")
  2. `after_effect_commit` crash-window audit ("2号")
  3. DeepAgents + LangGraph runtime-path audit ("3号")
  4. Agno runtime-path audit ("4号")
- All specialist conclusions were cross-checked by the master controller against actual code (spot checks listed in §6). No unresolved conflicts.

## 1. Consolidated findings

### 1.1 What is already proven (evidence-backed)

| Item | Evidence |
|---|---|
| Ledger protocol: created / replayed / conflict / no-blind-retry / separate-op | `tests/test_t2_preflight.py` (3 PASS, live PG) + `reports/t2/preflight/audit.json` semantics 5/5 |
| Ledger concurrency: same key from racing workers → exactly one effect | `tests/test_preflight_postgres.py` + M2 evidence |
| DB constraint `UNIQUE (tenant_id, idempotency_key)` | live `pg_indexes` inspection |
| Real runtime tool paths (both candidates) | T1 runtime integration, 40/40 runs, `reports/t1/runtime_integration/` |
| OS kill + verified exit + marker-before-kill scaffolding | T1/M2 evidence |
| Agno framework queue semantics (claim fencing, sweep, terminal-fail at max_attempts=1) | source-level audit (agno/db/postgres/postgres.py L9031–9463) + live evidence |
| LangGraph Pregel replay semantics (committed task writes NOT re-executed; unfinished tasks replayed) | source-level audit (langgraph/pregel/_loop.py) + T1 behavior |

### 1.2 What is NOT yet implemented (specialists unanimously confirmed)

| Gap | Confirmed by | Spot check |
|---|---|---|
| Real runtime effect tool (ledger-integrated) does not exist — `build_langgraph_tools`/`build_agno_tools` have no EffectLedger/idempotency references | 1号 F1, 2号, 3号, 4号 | `t2_preflight.check_code_assets` inventory flags false; grep of `t1_runtime.py` |
| `after_effect_commit` crash point absent from runtime tool path (exists only in legacy `worker_proc.py`) | 2号 | grep `t1_runtime.py` |
| Idempotency args not passed into runtime tool calls (scripted model args hardcoded `"{}"`) | 4号 (t1_runtime.py:346) | confirmed |
| State machine: only COMMITTED; no PENDING/UNKNOWN write paths, no reconciliation loop (only "refuse") | 1号 F2 | audit + code |
| Three coexisting hash specs: `t1_scenario.sha()` / `controller._sha256()` / `security.canonical_payload_hash()` (different separators) | 1号 F3 | spot check confirmed |
| `EffectLedger.commit()` unconditionally commits — breaks outer transactions if embedded | 1号 F5 | code |
| `PayloadConflict` emits no audit event | 1号 F6 | code |
| Legacy `ScenarioController.run_t2_scenario` lacks framework-state assertions ("runtime state not persisted" is inferred, not observed) | 2号 | spot check confirmed |
| Second, semantically different effect implementation: `store.py::EvaluationStore.record_effect` (SQLite, no tenant scope, no replay audit) | 1号 F7 | spot check confirmed |
| `session_id` double prefix (`t1-` + run_id `t1-...` → `t1-t1-t1b-…`) | 4号 | spot check confirmed |

## 2. Cross-check adjudication

- **Conflict 1**: 1号 marks runtime tool wiring (F1) + state machine (F2) as "hard blockers"; 3号/4号 judge "implementable, only file-level changes needed". Adjudication: F1 is the core work OF T2 Runtime Integration itself (the preflight's job was to confirm the path — confirmed by 3号/4号); F2 is a protocol gap that Runtime Integration must close FIRST (scenario D-4 end-to-end requires PENDING/UNKNOWN + reconciliation). Neither prevents entering Runtime Integration; both are mandatory Phase-0/Phase-1 tasks in the plan.
- **Conflict 2**: none other. All four audits agree on the crash-window structure, the "pseudo two-step" simulation limitation, and the framework/harness capability split.
- Spot checks performed by master controller (all confirmed): three hash specs, session double prefix, `run_t2_scenario` missing framework-state evidence, `store.py` second implementation, `t1_runtime.py` without effect references.

## 3. Verdict rationale

- Protocol semantics, DB constraints, concurrency behavior and payload-hash binding are implemented and live-verified → the idempotency core is ready.
- Both runtime paths are real, T1-verified, and the specialists independently derived compatible minimal-change plans for the effect tool + crash window.
- Limitations are explicit and scheduled (state machine, hash unification, runtime wiring, window evidence) — none architectural.

`PASSED_WITH_LIMITATIONS` therefore applies; `BLOCKED` does not (no architectural/technical infeasibility), and plain `PASSED` would overstate readiness (protocol gaps remain).

## 4. Known limitations (carried into T2)

1. Simulated business effect and ledger row are one atomic write — "business committed → ledger committed" is a pseudo two-step; real providers need outbox/reconciliation.
2. LangGraph `put_writes` is submitted asynchronously; with one tool call per super-step (current design) this does not affect assertions, but parallel tool calls in one super-step would need explicit verification.
3. CI without PostgreSQL SKIPS all persistence tests; formal evidence must come from local runs.
4. Exactly-once claims for REAL airline providers remain out of scope.

## 5. Next phase entry conditions (T2 Runtime Integration)

Phase 0 (protocol completion, before any runtime wiring):
- Implement PENDING/UNKNOWN write paths + reconciliation close-loop; add `effect_rejected` audit on conflict.
- Unify payload hashing to one canonical function (numeric normalization decided and documented).

Phase 1 (per candidate, per docs/t2/T2_RUNTIME_INTEGRATION_PLAN.md):
- `execute_refund` effect tool wired to EffectLedger; args carry idempotency_key+payload from run config.
- `after_effect_commit` crash point inside the tool (marker committed, then block for kill).
- Parent-side framework-state assertions before/after recovery (fix the gap 2号 found).
- Scenarios A–D; formal 40-run batch bound to an exact SHA with the dirty-tree refusal protocol.
