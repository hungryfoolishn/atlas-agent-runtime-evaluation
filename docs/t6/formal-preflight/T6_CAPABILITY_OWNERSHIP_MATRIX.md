# T6 Capability Ownership Matrix V1

Status: Formal preflight freeze. This matrix separates framework-native capability from harness, business-service and database/infrastructure responsibility.

## Layer 1 — Framework Native

| Capability | DeepAgents / LangGraph | Agno 3.3.2 | Notes |
|---|---|---|---|
| Agent loop / graph execution | LangGraph graph execution | Agno Agent loop | Used by harness; not a budget control. |
| Model invocation seam | `wrap_model_call` middleware chain | Model object `response`/`response_stream`/async variants | DeepAgents seam is framework-native; Agno requires harness model wrapper. |
| Tool invocation seam | `wrap_tool_call` middleware around ToolNode | `tool_hooks` chain | Invocation point is native; enforcement point is harness. |
| Checkpoint / session persistence | LangGraph checkpoint | Agno PostgreSQL session/run persistence | Framework-native persistence, not budget persistence. |
| Durable queue / claim fencing | not native | Agno PostgreSQL queue and attempt counters | Attempt counters are fencing, not budget accounting. |
| Streaming | LangChain model streaming | Agno streaming responses | Streaming accounting is harness responsibility. |
| Sub-agent construction | DeepAgents sub-agent specs | Agno teams/delegation, if used | Harness must inject guards; framework does not enforce budgets. |

## Layer 2 — Harness-provided

| Capability | Owner | Evidence |
|---|---|---|
| `BudgetContext` creation/resolution | Harness `BudgetService` / `BudgetRuntime` | `src/atlas_eval/budget.py`, `budget_integration.py`, `agno_budget.py` |
| Model call guard | Harness middleware/wrapper | `budget_integration.py`, `agno_budget.py` |
| Tool call guard | Harness middleware/hook | `budget_integration.py`, `agno_budget.py` |
| Reservation / settlement / release / UNKNOWN | Harness `BudgetService` | `src/atlas_eval/budget.py` |
| Usage metering source classification | Harness | same |
| Budget exhaustion reason codes | Harness | `BudgetExhausted` |
| Recovery identity binding | Harness | `(tenant_id, run_id)` only |
| Audit coupling | Harness service | same-transaction audit rows |
| Sub-agent guard injection | Harness DeepAgents adapter | `adapters/deepagents_langgraph.py` |

## Layer 3 — Business-service

| Capability | Owner | Notes |
|---|---|---|
| Order/payment/refund authorization | T4 AuthorizationService | Budget does not replace authorization. |
| Approval lifecycle | T5 ApprovalService | Budget DENY must occur before approval consumption. |
| Effect idempotency | T2 EffectService | Budget accounting is separate from effect ledger. |
| Business side-effect execution | simulated/business executor | Must remain behind authorization + budget + approval. |

## Layer 4 — Database / Infrastructure

| Capability | Owner | Notes |
|---|---|---|
| PostgreSQL transactions | PostgreSQL | Service owns explicit transactions. |
| Row locks / lock ordering | PostgreSQL | Run scope then tenant scope. |
| Unique constraints / idempotency | PostgreSQL | Reservation and usage identities. |
| Row-level security | PostgreSQL | FORCE RLS on tenant-visible budget tables. |
| Durable budget tables | PostgreSQL | Budget authority; not framework state. |
| Trigger-based state machine | PostgreSQL | Rejects illegal transitions and malformed terminal rows. |

## Boundary violations observed

- **DeepAgents T4 ordering gap**: `T6FP-W2-001` shows Candidate A currently lacks T4 authorization before the T6 budget seam, violating the frozen order.
- **Agno same-count identity gap**: `T6FP-W3-001` is a harness metering identity defect, not an Agno defect.
- **Agno streaming double-count**: `T6FP-W3-004` is a harness wrapper defect, not an Agno defect.
- **Agno parser/output model bypass**: `T6FP-W3-007` is a harness coverage gap, not an Agno defect.

Gate implication: these are harness implementation defects; none may be classified as framework-native behavior.
