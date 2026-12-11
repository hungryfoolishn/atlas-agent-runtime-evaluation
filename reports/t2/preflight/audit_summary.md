# T2 Preflight Audit (machine summary)

- Git: `0bb23aedaf19aa2ea2db23ccbf13dfe17e705564` dirty=True
- PostgreSQL: PostgreSQL 16.16, compiled by Visual C++ build 1944, 64-bit
- Verdict: **T2_PREFLIGHT_PASSED_WITH_LIMITATIONS**

## Protocol semantics (live implementation)

- new_key_new_payload: PASS — actual: created
- same_key_same_payload: PASS — actual: replayed
- same_key_diff_payload: PASS — actual: rejected
- unknown_outcome_safety: PASS — actual: refused with reconciliation message
- different_key_same_payload: PASS — actual: created

## Runtime integration readiness (inventory flags)

```json
{
  "deepagents_langgraph": {
    "runtime_entry": "build_deepagents_graph -> compiled graph invoke/invoke(None)",
    "tools_register_effect_ledger": false,
    "has_after_effect_commit_injection": false,
    "idempotency_key_passed_to_tools": false
  },
  "agno": {
    "runtime_entry": "agno.agent.Agent.run per step + PostgresDb session + durable queue",
    "tools_register_effect_ledger": false,
    "has_after_effect_commit_injection": false,
    "idempotency_key_passed_to_tools": false
  },
  "legacy_persistence_primitives": {
    "file": "src/atlas_eval/worker_proc.py",
    "has_after_effect_commit_injection": true
  }
}
```
