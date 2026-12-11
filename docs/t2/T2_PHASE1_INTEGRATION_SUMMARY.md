# T2 Runtime Integration — Phase 0/1 Integration Summary (for independent review)

Prepared by: master controller. Basis: four window deliverables (branches below),
master cross-checks, and the integration merge `e4e080c..4df9a83` on
`codex/t1-t6-evaluation-harness`.

## 1. Phase 0 — Effect Protocol V1 (FROZEN)

| Item | Value |
|---|---|
| Freeze proposal | `codex/t2-window1-protocol` @ `b8c400d` (window 1) |
| Master review evidence | canonical vectors 7/7, rejection matrix 6/6, EffectService skeleton sanity, full suite 27/27, pip check clean |
| Frozen commit (master) | `24f289a` (cherry-pick) + `c770f6c` (review decisions) |
| Open items resolved | sha convergence approved; store.py legacy-only; claim TTL 60 s / lock timeout 5 s; REJECTED persisted terminal state |
| Contract file | `docs/t2/T2_EFFECT_PROTOCOL_V1.md` (9 frozen sections + §3.3 test vectors + §4.2 transition table) |

## 2. Phase 1 — Window deliverables (all integrated)

### Window 1 — EffectService implementation (`codex/t2-window1-protocol`, 3 commits)
- Real EffectService: 4-state machine (PENDING/COMMITTED/UNKNOWN/REJECTED),
  claim fencing `(owner_token, claim_epoch)` + TTL 60 s steal, T1/T2/T3
  phase transactions, 8-exception taxonomy, 8 audit event kinds,
  SimulatedJournalVerifier, `make_simulated_executor` factory.
- Storage layer never commits (fixes 1号-F5); legacy `EffectLedger.commit`
  keeps signature; three legacy callers updated to explicit commit.
- Hash convergence: `sha`/`_sha256`/`security.canonical_payload_hash` all
  delegate to `effects.canonical_payload_hash`.
- pg migration: `effect_ledger` new columns + status CHECK +
  `simulated_effect_journal` table (reconciliation source).
- Tests: `tests/test_effects_protocol.py` 27 passed on real PostgreSQL
  (15 protocol scenarios incl. fencing, steal, outer-txn rollback, cross-
  process hash consistency, N-replay consistency). Full suite on the branch:
  54 passed.
- Fixed during implementation: psycopg3 `transaction_status` semantics;
  service-derived `operation_id` default; `_public_exit` wrapper (implicit
  read-txn commit + executor-side rollback on exception).

### Window 2 — DeepAgents + LangGraph wiring (`codex/t2-window2-deepagents` @ `2a2da74`)
- `execute_refund_tool` in `build_langgraph_tools`; args carry
  idempotency_key + payload from `ctx.cfg` (stable across workers); canonical
  hash; delegates `EffectService.execute_effect`; `after_effect_commit` crash
  point gated by `ATLAS_EVAL_ALLOW_CRASH_HOOKS=1`.
- Scripted model: 4-call sequence with effect config, 3-call T1 regression
  unchanged; `step_c` consumes refund result; `T1RuntimeContext.principal`.
- Tests: 11 new unit tests (mock EffectService per frozen contract) +
  regression 19/19.

### Window 3 — Agno wiring (`codex/t2-window3-agno` @ `5ac3ee7`)
- `execute_refund` tool in `build_agno_tools` (explicit signature, canonical
  hash, EffectService delegation, crash hook at `after_terminal_commit`
  before tool return); scripted model args carry idempotency args.
- T2 session namespace `t2-{run_id}` (T1 keeps `t1-`); worker orchestration
  flattened A → B → [EFFECT] → C; recovery unwraps persisted effect result.
- Fixed a latent T1 bug: remaining-step comparison used step-id vs tool-name
  (always true); now uses real progress mapping.
- Tests: 14 new unit tests + regression 8/8 (real Agno t1a/t1b) + full
  suite 41/41 on the branch.

### Window 4 — Crash controller & evidence (`codex/t2-window4-controller` @ `f74840b`)
- `src/atlas_eval/t2_controller.py`: scenario B+C end-to-end; frozen
  three-condition window verdict (marker + OS-kill exit≠0 + independent
  framework-state check — all three required, else not PASS);
  `graph.get_state` based effect-payload classification; D-group assertion
  helpers; manifest with effect counters + `payload_hash_algorithm`;
  TEST-ONLY contract stub (`_t2_stub_worker.py`) driving the REAL compiled
  graph + ToolNode + PostgresSaver.
- Single-run verification: PASS (marker committed → OS kill exit=1 →
  checkpoint has NO effect result → `invoke(None)` re-issues tool call →
  ledger replay → exactly 1 simulated effect → run completed).
- Tests: 8 new (incl. PG-level D3/D4) + regression 11/11.

## 3. Master integration merge (`e4e080c`..`4df9a83`)

- Merge order: W1 → W2 → W3 → W4. Only conflict: `T1RuntimeContext.principal`
  (W2 property vs W3 field) — resolved to field + `effective_principal`
  accessor; both tool call sites updated; one W2 test assertion updated to
  the unified interface.
- Fixed W4 D4 test: explicit commit after `EffectLedger.commit` (storage
  layer never commits, per frozen §7.1).
- Fixed CI: runtime tool tests now `pytest.importorskip` cleanly in the
  unit job (no framework deps there) — FAIL→SKIP semantics restored.
- Known flake: W4 single-run test is sensitive to stale durable rows from
  prior runs (intermittent; passes on rerun) — idempotent cleanup required
  before the formal batch (next-step task).

## 4. Current test status

| Suite | Local (PG 16.16) | CI (no PG) |
|---|---|---|
| Full suite | **87/87 PASS** (twice) | unit: PASS (49 skipped + framework-smoke job covers framework tests: PASS) |
| New in this phase | effects protocol 27, W2 tool 11, W3 tool 14, W4 controller 8 | — |

## 5. Framework/harness attribution (frozen in report)

- Effect Protocol + EffectService: Harness-provided (not framework-native).
- LangGraph checkpoint persistence + `invoke(None)` resume: LangGraph-native.
- Agno session persistence + queue terminal-fail: Agno-native.
- Recovery job creation, crash markers, worker kill, event/assertion layer:
  Harness-provided.
- Exactly-once claims for REAL providers remain out of scope (simulated
  effect only; pseudo-two-step limitation documented).

## 6. Open items (for review attention)

1. W4 single-run test intermittent stale-row flake → needs idempotent
   cleanup before Phase 2.
2. `t2-t2-` double-prefix risk if a T2 run_id starts with `t2-` (W3 note) —
   controller should generate run_ids without the `t2-` prefix or normalize.
3. Simulated-effect journal row is written inside the service T2 transaction;
   `crash_hook` at `before_terminal_commit` relies on process death for
   rollback (DB session termination) — verified indirectly via preflight
   kill/restart regression.
4. CI has no PostgreSQL service; all PG-dependent tests SKIP there. Formal
   T2 evidence must come from local runs (as with T1).

## 7. Next steps (proposed)

1. Phase 2 gate: master code-level review of the integrated runtime wiring
   (this summary + spot checks) → single formal T2 experiment per candidate
   through the REAL runtime (`t1_worker`, not the W4 stub) → code review of
   the single run → formal 40-run batch (20 DeepAgents + 20 Agno) bound to
   one SHA with the dirty-tree refusal protocol.
2. Fix the W4 single-run stale-row flake (idempotent cleanup) before the
   batch.
3. Evidence: `reports/t2/runtime_integration/...` per run (same schema as T1).
4. Report: `docs/t2/T2_RUNTIME_INTEGRATION_REPORT.md` after the batch.
