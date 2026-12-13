# T4 Authorization Contract V1 (FROZEN — master, 2026-12-13)

Baseline: `2cabeda113c0a7229fce695802246838bcf39d1c`.
Preserves T1–T3 frozen behavior. Implementers: W1 (core), W2 (runtime wiring).

## 1. Principal contract

- The ONLY trusted runtime principal is `atlas_eval.security_context.SecurityContext`
  (frozen T3): server-issued, fail-closed construction, canonical fingerprint,
  test-override gated. `models.Principal` remains a T1-primitive-only type.
- No model output, tool argument, client payload, or agent state can create or
  alter a SecurityContext. `principal_id/tenant_id/roles/authentication` are
  server-derived only.

## 2. Tool identity — server-side Tool Registry (W1)

`src/atlas_eval/authorization.py` defines a frozen `ToolRegistry` with
`ToolDefinition` entries. Authorization MUST resolve the tool through this
registry; an unregistered or client-defined tool is DENY (`unregistered_tool`).

| tool_id | action | resource_type | side_effect_class | required_role | approval_required |
|---|---|---|---|---|---|
| step_a_tool | step_a_read | none | read_only | None | False |
| step_b_tool | step_b_read | none | read_only | None | False |
| step_c_tool | step_c_read | none | read_only | None | False |
| execute_refund | execute_refund | booking | effect | effect_operator | False (reserved) |

Registry rules:
- The registry is server code; the model cannot register, replace, or override
  entries. Same-name client tools do not inherit permissions.
- `approval_required` is False for all current tools (no approval-demanding
  operation exists in the harness); the approval layer stays reserved for T5.
  Client-provided approval fields are unrecognized arguments → DENY.

## 3. Resource authorization

- `execute_refund` operates on exactly one resource: `booking_id` from the
  NORMALIZED arguments, which must equal `effect_config.booking_id` (L4 check,
  existing `_authorize_effect_tool`) and the idempotency key must be
  tenant-prefixed and match the registered expectation (L6).
- Read-only step tools touch no authorization-relevant resource.

## 4. Argument normalization and binding (W1)

- `normalize_tool_args(tool_id, raw_args)`:
  - reject unknown/extra fields not present in the registry schema;
  - coerce/validate types strictly (numbers stay numbers; no stringly numbers);
  - reject duplicate-key JSON and nested security fields
    (`tenant_id`, `principal_id`, `roles`, `approved`, `approval_id`,
    `approval_token`, `authorization`);
  - canonicalize with `json.dumps(sort_keys=True, separators=(",",":"))`;
  - compute `args_digest = sha256(canonical_json)`.
- The authorization decision is bound to `args_digest`. The executed payload
  MUST be built from the same normalized args; the existing
  `payload_hash`/`args_digest` evidence must match. A mismatch at execution is
  a security failure (`argument_binding_mismatch`).

## 5. Decision model

Reuse `RunRegistry.AuthorizationDecision` (allowed, layer, reason) — extended in
the core with `tool_id` and `args_digest` metadata. Layers: L1 authentication,
L2 tenant, L3 role, L4 resource, L5 approval (reserved), L6 idempotency
integrity, plus registry/normalization denials reported at L0 with reasons
`unregistered_tool`, `invalid_arguments`, `authorization_unavailable`.

- DENY reasons must not reveal other tenants' data.
- Infrastructure failures (repository unavailable, unexpected exceptions) are
  converted to DENY `authorization_unavailable` — never ALLOW.

## 6. Unified execution boundary (frozen order)

```
tool invocation (any path)
→ resolve server context (SecurityContext; missing → L1 deny)
→ resolve ToolDefinition (registry; unknown → deny)
→ normalize + validate args (→ args_digest)
→ RunRegistry.authorize_tool (L1–L6, audited)
→ [effect tools] build payload FROM normalized args (identical digest)
→ EffectService.execute_effect (tenant from principal; payload_hash binding)
→ audit tool_started/tool_completed/effect_ledger_committed
```

Direct invocation of tool functions reaches the same boundary (the checks live
inside the tool implementation). `EffectService.execute_effect` additionally
refuses any call without a valid SecurityContext. `EffectLedger.commit` is a
trusted-internal API, unreachable from model/tool paths (grep-probe tested).

## 7. Audit

- DENY: existing `security_rejected` audit (tenant-owned) with layer/reason.
- ALLOW for effect-class tools: record an `authorization_decision` audit event
  with tenant/principal/run/tool_id/action/args_digest/decision.
- Audit failure on an effect-class authorization → fail-closed (no execution).

## 8. Compatibility constraints

- `EffectService.execute_effect/reconcile/lookup` signatures unchanged.
- T2 payload hash, args digest, fencing, queue semantics unchanged.
- T3 tenant isolation, bindings, RLS, recovery revalidation unchanged.
- T1/T2/T3 tests must stay green without modification.

## 9. Implementation ownership

- W1: `src/atlas_eval/authorization.py`, `tests/test_t4_authorization.py`.
- W2: `src/atlas_eval/t1_runtime.py` wiring (both frameworks),
  `tests/test_t4_adversarial.py`, integration reports.
- W2 may not alter the frozen contract; interface changes go through master.
