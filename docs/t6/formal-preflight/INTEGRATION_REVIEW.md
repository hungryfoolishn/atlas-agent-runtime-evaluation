# T6 Formal Preflight Integration Review

Status: independent audit integration and conflict review.

## Inputs

- W1: Budget Core / PostgreSQL audit, commit `54d1213`.
- W2: DeepAgents / LangGraph audit, commit `a940708`.
- W3: Agno / Metering / Cost audit, commit `9ae4684`.
- W4: Formal Experiment Design / Test Matrix, commit `86de3e8`.
- Baseline: `b486826`.
- Integrated branch HEAD before main-window docs: `e3d6da4`.

## Merges

| Order | Source | Result |
|---|---|---|
| 1 | `codex/t6-formal-preflight-w1-budget-audit` | `c59ba46` |
| 2 | `codex/t6-formal-preflight-w2-deepagents-audit` | `789d665` |
| 3 | `codex/t6-formal-preflight-w3-agno-metering-audit` | `290c8d6` |
| 4 | `codex/t6-formal-preflight-w4-experiment-design` | `e3d6da4` |

No merge conflicts occurred.

## Integrated targeted verification

Command:

```text
pytest -q
  tests/test_t6_budget_core.py
  tests/test_t6_deepagents_budget.py
  tests/test_t6_agno_budget.py
  tests/test_t6_phase1_integration.py
  tests/audit_t6_w1_budget_probes.py
  tests/audit_t6_w2_deepagents_probes.py
  tests/audit_t6_w3_identity_usage_edges.py
  tests/audit_t6_w3_streaming.py
  tests/audit_t6_w3_cost_and_gaps.py
```

Result: **95 passed in 24.48s** on real PostgreSQL.

## Conflict resolution

| Topic | Conflict | Resolution |
|---|---|---|
| Enforcement order | Phase 1 claimed T4 -> T6; W2 found DeepAgents lacks T4 before budget. | W2 source-level finding wins. Candidate A ordering is not verified. |
| Agno retry identity | Phase 1 tests passed queue retry; W3 found same-count distinct calls can collide. | W3 finding wins. Retry idempotency is true only for replay keys; distinct same-count calls are not safe. |
| Streaming metering | Phase 1 claimed stream seams wrapped; W3 proved usage double-count. | W3 finding wins. Coverage exists but accuracy does not. |
| Formal design assumptions | W4 design assumed code paths can support all G1-G20. | Design remains useful, but affected groups are blocked until P1/P2 findings are fixed. |
| Tenant isolation | All windows found RLS/service/runtime isolation verified for existing paths. | Retained as verified, subject to no new unguarded path. |

## Capability ownership corrections

- DeepAgents and Agno do not enforce budgets natively; guards are harness-provided.
- PostgreSQL is the admission authority.
- T4/T5/T2 remain separate and must precede approval/effect consumption.
- Cost is harness interface + database binding, not provider-verified.

## Review outcome

The integrated design and audit corpus are coherent, but unresolved P1 findings prevent formal-preflight acceptance.
