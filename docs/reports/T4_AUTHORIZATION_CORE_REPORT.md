# T4 Authorization Core (W1) Report

Date: 2026-12-13 · HEAD: 2adc6cd · Contract: `docs/t4/T4_AUTHORIZATION_CONTRACT.md` (FROZEN)

## Scope

W1-only deliverables per the contract file-ownership table:

- `src/atlas_eval/authorization.py` (new)
- `tests/test_t4_authorization.py` (new)
- `docs/reports/T4_AUTHORIZATION_CORE_REPORT.md` (this file)

No existing file was modified (`git status --porcelain` shows only the two new
code/test files). No commits made.

## Implementation summary

### Frozen server Tool Registry (`authorization.py`)

- `ToolDefinition`: frozen (slots) dataclass with `tool_id`, `action`,
  `resource_type`, `side_effect_class` (`"read_only"` | `"effect"`),
  `required_role`, `approval_required`, and a `schema` mapping exposed through
  `MappingProxyType` (schema keys cannot be mutated either).
- `TOOL_REGISTRY`: `MappingProxyType` over exactly the four contract entries
  (`step_a_tool`, `step_b_tool`, `step_c_tool` read-only with no args;
  `execute_refund` effect on `booking` resource with
  `required_role="effect_operator"`). `approval_required=False` for all
  entries (reserved for T5). Registration/override attempts raise `TypeError`;
  definition mutation raises `FrozenInstanceError` (test-verified).

### Argument normalization + digest binding

- `normalize_tool_args(tool_id, raw_args) -> (normalized, args_digest)`:
  - unknown tool → `AuthorizationError("unregistered_tool")`;
  - input accepted ONLY as a mapping or a JSON string; JSON strings are parsed
    with `object_pairs_hook` so duplicate keys raise
    `AuthorizationError("invalid_arguments")`; top-level non-object JSON is
    also refused;
  - unknown/extra fields rejected — this covers the security-adjacent field
    names (`tenant_id`, `principal_id`, `roles`, `approved`, `approval_id`,
    `approval_token`, `authorization`), which are additionally listed in-code
    as defense in depth;
  - strict typing: `bool` is not `float`/`int`, `"120.5"` is not `120.5`,
    `int` is not accepted for a `float` field (the frozen canonical type set
    treats int/float as distinct semantics), non-finite floats refused;
  - normalized args are canonicalized with the frozen canonical JSON rules
    (`sort_keys`, compact separators, via `effects.canonical.canonical_payload_hash`)
    and hashed with SHA-256 → `args_digest`.
- `assert_argument_binding(args_digest, payload)` recomputes the canonical
  digest of the execution payload and raises
  `AuthorizationError("argument_binding_mismatch")` on mismatch. Provided for
  W2 to call at the effect boundary; NOT wired anywhere in this window.

### `AuthorizationService`

- `authorize_tool_call(security, tool_id, raw_args) ->
  (decision, definition, normalized_args, args_digest)`, never raises:
  1. registry resolution (L0 `unregistered_tool` DENY) happens BEFORE any
     `RunRegistry` call — a client-defined or unknown tool never reaches the
     repository (test-verified with a poisoned `RunRegistry(None)`);
  2. normalization failure → L0 `invalid_arguments` DENY (definition is
     returned, no normalized args, empty digest);
  3. delegation to `RunRegistry.authorize_tool` with `action`,
     `resource_id`, `required_role`, `expected_effect_key` (normalized
     idempotency key for effect tools), `resource_tenant_id=security.tenant_id`;
  4. any exception from the repository layer (including
     `SecurityContextError` for malformed contexts, closed connections, audit
     failures) is converted to DENY L7 `authorization_unavailable` — never
     ALLOW, nothing re-raised;
  5. effect-class ALLOW decisions are audited via
     `registry.append_audit_event(..., kind="authorization_decision", payload={
     tool_id, action, args_digest, decision:"ALLOW"})`; if that audit write
     raises, the ALLOW is converted to a fail-closed DENY L7.
- Decisions returned are `AuthorizedToolDecision`, a frozen subclass of
  `RunRegistry.AuthorizationDecision` extended with `tool_id` and
  `args_digest` metadata (contract section 5).
- `validate_approval(security, approval_ref)` always returns DENY L5
  `approval_not_required_not_issued` (reserved layer; client approvals cannot
  elevate) without touching the repository.

## Contract deviations / design notes

1. **`resource_id` for read-only tools.** The W1 task text says to pass
   `resource_id=None` for read-only tools, but `RunRegistry.authorize_tool`
   raises `SecurityContextError` for a non-string/empty `resource_id`, which
   would turn every read-only call into a permanent L7 denial. W1 passes
   `"read:{tool_id}"` instead: a non-empty, tenant-neutral string that carries
   no authorization-relevant resource (step tools touch no resource per the
   contract table). Effect tools use the normalized `booking_id`.
2. **Repository liveness probe for read-only calls.** `RunRegistry.authorize_tool`
   evaluates read-only L1–L3 in memory and never touches the database on the
   ALLOW path, so a broken/closed connection would still produce ALLOW for
   read-only tools. To satisfy the fail-closed requirement for BOTH effect and
   read tools, `authorize_tool_call` issues one decision-neutral, RLS-scoped
   `registry.get_run(security.request_id, tenant_id=security.tenant_id)`
   probe before delegating for read-only tools; the result is ignored and the
   probe only converts repository unavailability into L7. Effect tools already
   touch the repository via the L4/L6 idempotency lookup and the refusal/ALLOW
   audit paths, so no extra probe is needed there.
3. **L0 denials are not audited by W1.** The contract's `security_rejected`
   audit for DENYs lives inside `RunRegistry._refuse`; the L0 paths
   (`unregistered_tool`, `invalid_arguments`) refuse before the repository is
   reached and the W1 task description only mandates an audit write for
   effect-class ALLOW. Runtime-side denial evidence for L0 is left to W2
   wiring (tool_started/tool_completed boundary), consistent with the frozen
   execution order.
4. **Strict `float` typing.** The `refund_amount` schema spec requires a real
   `float` (an `int` like `120` is refused, as is `bool`). This matches the
   frozen canonical-JSON rule that int and float hash differently; accepting
   ints would have made the digest type-ambiguous.

## Test results

Command: `.venv\Scripts\python.exe -m pytest tests/test_t4_authorization.py -q`
with `ATLAS_EVAL_PG_DSN=postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test`
and `PYTHONPATH=...\src`.

- **With DSN: 18 passed** (11 pure + 7 DB-backed).
- **Without DSN: 11 passed, 7 skipped** (documented skip marker, same
  discipline as `tests/test_t3_security.py`; a skip is not a pass).

### Coverage

- Registry: exactly four contract entries; frozen mapping/schema/definitions;
  unknown tool → L0 `unregistered_tool` without any repository access;
  same-name client `ToolDefinition` is ignored (server identity wins).
- Normalization: client security/extra fields rejected; string-number and
  bool-as-float type confusion rejected; duplicate-key JSON rejected; mapping
  and JSON-string inputs produce identical normalized args/digests; digest
  stable across key order and equal to `canonical_payload_hash`; `booking_id`
  etc. preserved.
- Authorization (DB): effect ALLOW for `effect_operator` with exactly one
  tenant-scoped `authorization_decision` audit row carrying `tool_id`,
  `action`, `args_digest`, `decision:"ALLOW"`, `run_id`; L3 `role_denied` for
  a read-only principal; L4 `resource_not_owned` when a registered
  idempotency key is rebound to a different booking; L6
  `idempotency_key_mismatch` for a foreign (non-tenant-prefixed) key;
  read-only step tool ALLOW without resource.
- Fail-closed (DB): closed connection → L7 `authorization_unavailable` for
  both effect and read tools (never ALLOW); failing ALLOW-audit write on an
  effect tool → L7 (decision denied, binding evidence still carried in the
  decision metadata).
- Approval: `validate_approval` always DENY L5 for any reference type.
- Argument binding: identical payload passes; mutated payload, empty digest,
  and non-string digests raise `argument_binding_mismatch`.

### Regression

`.venv\Scripts\python.exe -m pytest tests/test_t3_security.py -q` (same DSN +
PYTHONPATH): **31 passed** — no T1–T3 behavior change. Frozen files
(`t1_runtime.py`, `security_context.py`, `run_registry.py`, `effects/*`) are
untouched.
