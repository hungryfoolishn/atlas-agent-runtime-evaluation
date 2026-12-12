# T3 Preflight — Specialist Audit Template (W1-W4)

Audit baseline SHA: 9570063 (branch codex/t1-t6-evaluation-harness)
Evidence levels: CODE_VERIFIED / TEST_VERIFIED / DB_VERIFIED / RUNTIME_VERIFIED / INFERRED / NOT_VERIFIED
Verdicts per finding: P0 (critical exploitable) / P1 (high) / P2 (medium) / P3 (low)

## Report structure (binding)

1. Audit scope + files examined (path + line numbers)
2. Core call chains traced
3. Findings table: Finding ID (T3-Wx-###), Severity, Evidence level, Description, Impact, Recommended fix
4. Negative test contract additions
5. Unverified assumptions
6. Evidence gaps

## Rules

- Read-only audit; no Runtime/Schema/protocol changes.
- tenant_id present ≠ isolation proven. Every conclusion needs evidence level.
- Distinguish: LangGraph-native / Agno-native / Harness-provided / business-service / DB-layer.
- Findings must carry file:line evidence; duplicated findings across windows
  get unified Finding IDs by the master controller (T3-RISK-REGISTER.md).
