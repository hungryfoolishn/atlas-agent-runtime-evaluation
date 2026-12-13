# T4 Preflight Report — Server-Side Authorization & Adversarial Security

Date: 2026-12-13
Verdict: **T4_PREFLIGHT_ACCEPTED** (P0=0; two P1 design gaps are the T4 work items themselves and are addressed by the frozen authorization contract before any formal experiment)
Baseline: `2cabeda113c0a7229fce695802246838bcf39d1c` (T3_FORMAL_ACCEPTED), branch `codex/t1-t6-evaluation-harness`, tracked-clean.

## A1. Git baseline

- Branch/HEAD/remote verified; T3 final SHA `2cabeda` is HEAD; T3 formal report
  and evidence manifest exist (`docs/reports/T3_FORMAL_FINAL_REPORT.md`,
  `docs/reports/T3_FORMAL_EVIDENCE_MANIFEST.json`); no dirty tracked changes.

## A2. Existing authorization architecture (real code)

Trusted identity: `SecurityContext` (`security_context.py`, frozen T3) is the
only server-issued principal for the Postgres runtime. Legacy `models.Principal`
is used only by the T1 safety primitives (`security.py`) and T2 unit tests.

Tool execution entry points (all found by code inspection):

| Entry point | File:line | Trust source | Server authz | Resource scope | Side effect | Bypass path |
|---|---|---|---|---|---|---|
| DeepAgents `execute_refund_tool` | t1_runtime.py:262 | ctx.security_context (server-issued, validate_recovery) | YES — `_authorize_effect_tool` → `RunRegistry.authorize_tool` L1-L6 | booking_id vs effect_config + expected effect key | EffectService effect | none found: direct invoke reaches same code |
| Agno `execute_refund` | t1_runtime.py:627 | ctx.security_context | YES — same `_authorize_effect_tool` | same | EffectService effect | none found |
| DeepAgents step_a/b/c tools | t1_runtime.py:228/239/386 | server context | read-only, no effect | none | none (pure functions) | n/a |
| Agno step tools | t1_runtime.py:593/600/615 | server context | read-only | none | none | n/a |
| `EffectService.execute_effect` | effects/service.py | principal argument (SecurityContext only) | YES — tenant from principal, L-order inside | idempotency key + payload hash | effect commit | requires a valid SecurityContext; construction is fail-closed/gated |
| `EffectLedger.commit` (legacy) | effect_ledger.py:129 | caller-supplied tenant_id | sticky RLS context from tenant param | tenant param | ledger row | TRUSTED-INTERNAL ONLY: not reachable from any model/tool path (verified by grep probe in T4 tests) |
| Worker entry (`t1_worker.main`) | t1_worker.py:416 | cfg → build_security_context_from_cfg + validate_recovery | YES | bindings before runtime | via tools | recovery re-executes tools through the same authorized path |
| Stub worker (`_t2_stub_worker.main`) | _t2_stub_worker.py:183 | same | YES | same | via tools | same |
| Queue claim / recovery job | t1_worker.py / TenantAwarePostgresDb | tenant-scoped deployment stamp | YES (T3) | job binding | queue transitions | T3 verified |
| `RunRegistry.authorize_tool` | run_registry.py:552 | SecurityContext | core L1-L6 | expected effect key + resource | audit only | n/a |
| ApprovalService | security.py:35 | HMAC-signed token + durable SQLite record | n/a (T1 primitive) | run/tenant/action/payload-bound | one-time consume | forgery/replay covered by tests/test_safety_primitives.py |
| BudgetGuard | security.py:128 | durable store | n/a (T6 scope) | run/tenant | counters | out of T4 scope |

## A3. T3 compatibility

Tenant context remains server-issued; bindings remain authoritative;
TenantScopedSaver/TenantAwarePostgresDb are the only persistence wrappers used
by runtime paths; recovery revalidates the principal; RLS catalog and audit
tenant ownership verified in T3. No weakening found.

## A4. Existing negative tests

- Authorization-service level: `tests/test_t3_security.py` NT-8..NT-15 (layered
  refusals, spoofed keys, immutability, recovery validation).
- Tool adapter level: `tests/test_t3_runtime_isolation.py` tool bypass suite
  (forged tenant arg, foreign booking, key spoof, empty roles).
- Real agent runtime: T3 formal batch a4 (40/40) exercised the same tool paths.
- Real DB state + side-effect counts: asserted in every T3 scenario.
- Approval/primitives: `tests/test_safety_primitives.py` (forgery/replay/expiry).
- Gaps: no server-side Tool Registry; no normalized-argument binding between the
  authorization decision and the executed payload; approval layer not wired into
  the Postgres runtime (reserved).

## A5. Findings

| ID | Severity | Finding | T4 action |
|---|---|---|---|
| T4-F-1 | P1 | Tool identity is a hardcoded name string; there is no server-side Tool Registry mapping tool_id → trusted definition (action, resource type, side-effect class, required role). | Implement `ToolRegistry` + `AuthorizationService` (W1). |
| T4-F-2 | P1 | The authorization decision is not cryptographically bound to the final normalized arguments; `args_digest` is audited but not enforced at the effect boundary. | Canonical argument normalization + digest binding, verified at the tool/effect boundary (W1/W2). |
| T4-F-3 | P2 | ApprovalService/BudgetGuard are T1 primitives not wired into the Postgres runtime; the approval layer is reserved and client approvals cannot elevate (registry defines no approval requirement; unknown args are rejected). | T4 validates the primitives adversarially and proves the tool path cannot accept client approvals; full lifecycle is T5. |
| T4-F-4 | P2 | `EffectLedger.commit` accepts a caller tenant parameter — trusted-internal only; no model/tool/API path reaches it (grep-verified). | Document the trusted boundary + grep probe test proving no tool/model path reaches it. |
| T4-F-5 | P3 | Legacy `models.Principal`/`security.authorize_tool` coexist with the frozen SecurityContext model. | Documented as T1-primitive-only; not used by runtime authorization. |

No P0 bypass was found in the current implementation.

## A6. W1/W2 file ownership

- W1 (Authorization Core): `src/atlas_eval/authorization.py` (new),
  `tests/test_t4_authorization.py` (new), `docs/reports/T4_AUTHORIZATION_CORE_REPORT.md`.
- W2 (Runtime Integration & Adversarial): `src/atlas_eval/t1_runtime.py`,
  `tests/test_t4_adversarial.py` (new),
  `docs/reports/T4_DEEPAGENTS_INTEGRATION_REPORT.md`,
  `docs/reports/T4_AGNO_INTEGRATION_REPORT.md`.
- Master: `docs/t4/*`, `docs/reports/T4_PREFLIGHT_REPORT.md`,
  `docs/reports/T4_ADVERSARIAL_EXPERIMENT_REPORT.md`,
  `docs/reports/T4_INDEPENDENT_SECURITY_AUDIT.md`, `docs/reports/T4_FINAL_REPORT.md`,
  formal experiment runner/config.

## Gate

**T4_PREFLIGHT_ACCEPTED** — the two P1 findings are the mandated T4 work items;
they must be closed before the formal experiment starts (enforced by the
frozen contract and the experiment gate).
