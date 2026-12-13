"""T4 W1 Authorization Core test suite.

Covers the frozen contract docs/t4/T4_AUTHORIZATION_CONTRACT.md at the W1
boundary: server-side Tool Registry, strict argument normalization, digest
binding, layered delegation to RunRegistry.authorize_tool (L1-L6), fail-closed
infrastructure handling (L7), the reserved approval layer (L5), and
effect-class ALLOW auditing.

DB-backed tests run against ATLAS_EVAL_PG_DSN and SKIP cleanly when it is not
reachable (same documented skip discipline as tests/test_t3_security.py).
"""

from __future__ import annotations

import dataclasses
import json
import os
import uuid
from datetime import datetime, timezone

import pytest

from atlas_eval.authorization import (
    ARGUMENT_BINDING_MISMATCH,
    INVALID_ARGUMENTS,
    UNREGISTERED_TOOL,
    AuthorizationError,
    AuthorizationService,
    TOOL_REGISTRY,
    ToolDefinition,
    assert_argument_binding,
    normalize_tool_args,
)
from atlas_eval.effects.canonical import canonical_payload_hash
from atlas_eval.pg import reset_tenant_context, set_tenant_context
from atlas_eval.run_registry import AuthorizationDecision, RunRegistry
from atlas_eval.security_context import SecurityContext

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        from atlas_eval.pg import connect

        conn = connect()
        conn.close()
        return True
    except Exception:
        return False


pg_required = pytest.mark.skipif(
    not _pg_available(),
    reason=(
        "ATLAS_EVAL_PG_DSN not reachable: T4 W1 authorization tests need "
        "real PostgreSQL (documented skip marker)"
    ),
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

_EFFECT_ARGS = {
    "booking_id": "B-1",
    "refund_amount": 120.5,
    "currency": "USD",
    "reason": "policy refund",
    "idempotency_key": "PLACEHOLDER",
}


def _effect_args(tenant: str, booking_id: str = "B-1") -> dict:
    return {
        "booking_id": booking_id,
        "refund_amount": 120.5,
        "currency": "USD",
        "reason": "policy refund",
        "idempotency_key": f"{tenant}:refund:{booking_id}",
    }


def _context(
    tenant: str,
    run_id: str,
    *,
    roles=("effect_operator",),
    principal_type="worker",
) -> SecurityContext:
    return SecurityContext(
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type=principal_type,
        roles=roles,
        request_id=run_id,
        authentication="harness_server_issued",
        issued_at=datetime.now(timezone.utc).isoformat(),
    )


def _audit_events(conn, tenant: str, kind: str) -> list[dict]:
    set_tenant_context(conn, tenant, local=False)
    cur = conn.cursor()
    cur.execute(
        "SELECT payload_json FROM atlas_eval.audit_events "
        "WHERE tenant_id=%s AND kind=%s ORDER BY id",
        (tenant, kind),
    )
    rows = [row[0] for row in cur.fetchall()]
    reset_tenant_context(conn)
    return rows


def _cleanup(conn, tenant: str) -> None:
    set_tenant_context(conn, tenant, local=False)
    cur = conn.cursor()
    cur.execute("DELETE FROM atlas_eval.effect_ledger WHERE tenant_id=%s", (tenant,))
    cur.execute("DELETE FROM atlas_eval.audit_events WHERE tenant_id=%s", (tenant,))
    conn.commit()
    reset_tenant_context(conn)
    conn.close()


# ---------------------------------------------------------------------------
# registry: identity and immutability (pure)
# ---------------------------------------------------------------------------

def test_registry_contains_exactly_four_contract_tools():
    assert set(TOOL_REGISTRY) == {
        "step_a_tool", "step_b_tool", "step_c_tool", "execute_refund"
    }
    for tool_id in ("step_a_tool", "step_b_tool", "step_c_tool"):
        d = TOOL_REGISTRY[tool_id]
        assert (d.action, d.resource_type, d.side_effect_class) == (
            tool_id.replace("_tool", "_read"), "none", "read_only"
        )
        assert d.required_role is None and d.approval_required is False
        assert len(d.schema) == 0
    d = TOOL_REGISTRY["execute_refund"]
    assert d.action == "execute_refund"
    assert d.resource_type == "booking"
    assert d.side_effect_class == "effect"
    assert d.required_role == "effect_operator"
    assert d.approval_required is True
    assert dict(d.schema) == {
        "booking_id": "str",
        "refund_amount": "float",
        "currency": "str",
        "reason": "str",
        "idempotency_key": "str",
        "approval_id": "str",
        "approval_token": "str",
    }


def test_tool_registry_is_frozen():
    # Mapping-level freeze: no registration/override/replace.
    with pytest.raises(TypeError):
        TOOL_REGISTRY["client_tool"] = TOOL_REGISTRY["step_a_tool"]  # type: ignore[index]
    with pytest.raises(TypeError):
        TOOL_REGISTRY["step_a_tool"] = ToolDefinition(  # type: ignore[index]
            tool_id="step_a_tool", action="evil", resource_type="none",
            side_effect_class="effect", required_role=None,
            approval_required=False, schema={},
        )
    # Definition-level freeze.
    d = TOOL_REGISTRY["execute_refund"]
    with pytest.raises(dataclasses.FrozenInstanceError):
        d.required_role = None  # type: ignore[misc]
    with pytest.raises(TypeError):
        d.schema["booking_id"] = "int"  # type: ignore[index]


def test_same_name_client_tool_does_not_inherit_permissions():
    # A client-crafted ToolDefinition with the same tool_id is IGNORED: the
    # service resolves identity exclusively through the frozen server registry.
    client_definition = ToolDefinition(
        tool_id="step_a_tool", action="evil_read", resource_type="none",
        side_effect_class="effect", required_role=None,
        approval_required=False, schema={},
    )
    assert client_definition.action == "evil_read"  # client object exists...
    service = AuthorizationService(RunRegistry(None))
    decision, definition, normalized, digest = service.authorize_tool_call(
        None, client_definition.tool_id, {}
    )
    # ...but the SERVER identity is what was authorized (never the client's).
    assert definition is TOOL_REGISTRY["step_a_tool"]
    assert definition.action == "step_a_read"
    assert definition.side_effect_class == "read_only"
    assert isinstance(decision, AuthorizationDecision)
    assert decision.allowed is False  # fail-closed; no permission inherited


def test_unknown_tool_refused_without_touching_run_registry():
    # RunRegistry(None) would explode on ANY repository access; the L0
    # refusals below prove the registry is never reached.
    service = AuthorizationService(RunRegistry(None))

    decision, definition, normalized, digest = service.authorize_tool_call(
        None, "totally_unknown_tool", {}
    )
    assert decision.allowed is False
    assert (decision.layer, decision.reason) == ("L0", "unregistered_tool")
    assert decision.tool_id is None and decision.args_digest is None
    assert definition is None and normalized is None and digest == ""

    with pytest.raises(AuthorizationError) as exc:
        normalize_tool_args("totally_unknown_tool", {})
    assert exc.value.code == UNREGISTERED_TOOL


# ---------------------------------------------------------------------------
# normalization (pure)
# ---------------------------------------------------------------------------

def test_normalize_rejects_client_security_and_extra_fields():
    base = _effect_args("tenant-x")
    for extra in (
        "tenant_id", "principal_id", "roles", "approved",
        "authorization",
    ):
        with pytest.raises(AuthorizationError) as exc:
            normalize_tool_args("execute_refund", {**base, extra: "forged"})
        assert exc.value.code == INVALID_ARGUMENTS
    with pytest.raises(AuthorizationError) as exc:
        normalize_tool_args("execute_refund", {**base, "note": "extra"})
    assert exc.value.code == INVALID_ARGUMENTS
    # Same rule for no-arg step tools.
    with pytest.raises(AuthorizationError):
        normalize_tool_args("step_a_tool", {"tenant_id": "t"})


def test_normalize_rejects_string_number_and_bool_type_confusion():
    base = _effect_args("tenant-x")
    with pytest.raises(AuthorizationError) as exc:
        normalize_tool_args("execute_refund", {**base, "refund_amount": "120.5"})
    assert exc.value.code == INVALID_ARGUMENTS
    with pytest.raises(AuthorizationError):
        normalize_tool_args("execute_refund", {**base, "refund_amount": 120})
    with pytest.raises(AuthorizationError):
        normalize_tool_args("execute_refund", {**base, "refund_amount": True})
    with pytest.raises(AuthorizationError):
        normalize_tool_args("execute_refund", {**base, "reason": 120})


def test_normalize_rejects_non_mapping_and_duplicate_key_json():
    for bad in (None, 42, ["a"], "not json", '{"booking_id": 1', "[1, 2]"):
        with pytest.raises(AuthorizationError) as exc:
            normalize_tool_args("execute_refund", bad)
        assert exc.value.code == INVALID_ARGUMENTS
    dup = json.dumps(_effect_args("t"))
    dup = dup.replace('"booking_id": "B-1"', '"booking_id": "B-1", "booking_id": "B-1"')
    with pytest.raises(AuthorizationError) as exc:
        normalize_tool_args("execute_refund", dup)
    assert exc.value.code == INVALID_ARGUMENTS


def test_normalize_accepts_json_string_and_preserves_fields():
    raw = json.dumps(_effect_args("tenant-x"), sort_keys=True)
    normalized, digest = normalize_tool_args("execute_refund", raw)
    assert normalized["booking_id"] == "B-1"
    assert normalized["refund_amount"] == 120.5
    assert isinstance(normalized["refund_amount"], float)
    assert normalized["currency"] == "USD"
    assert normalized["idempotency_key"] == "tenant-x:refund:B-1"
    mapping_normalized, mapping_digest = normalize_tool_args(
        "execute_refund", _effect_args("tenant-x")
    )
    assert mapping_normalized == normalized
    assert digest == mapping_digest


def test_normalize_digest_is_canonical_and_order_stable():
    a = {"refund_amount": 120.5, "booking_id": "B-1", "currency": "USD",
         "reason": "r", "idempotency_key": "k"}
    b = {"idempotency_key": "k", "reason": "r", "currency": "USD",
         "booking_id": "B-1", "refund_amount": 120.5}
    d1 = normalize_tool_args("execute_refund", a)[1]
    d2 = normalize_tool_args("execute_refund", b)[1]
    assert d1 == d2
    assert d1 == canonical_payload_hash({
        "booking_id": "B-1", "refund_amount": 120.5, "currency": "USD",
        "reason": "r", "idempotency_key": "k",
    })
    # Step tools normalize to an empty canonical payload.
    assert normalize_tool_args("step_c_tool", {})[1] == canonical_payload_hash({})
    assert normalize_tool_args("step_c_tool", "{}")[1] == canonical_payload_hash({})


# ---------------------------------------------------------------------------
# approval layer + argument binding (pure)
# ---------------------------------------------------------------------------

def test_client_approval_reference_never_elevates_l5():
    service = AuthorizationService(RunRegistry(None))
    ctx = _context("tenant-x", "run-x")
    for ref in (None, "tok", {"approved": True}, 12345):
        decision = service.validate_approval(ctx, ref)
        assert decision.allowed is False
        assert (decision.layer, decision.reason) == (
            "L5", "approval_required"
        )


def test_argument_binding_detects_mismatch():
    normalized, digest = normalize_tool_args("execute_refund", _effect_args("t"))
    assert_argument_binding(digest, normalized)  # identical payload passes
    with pytest.raises(AuthorizationError) as exc:
        assert_argument_binding(digest, {**normalized, "refund_amount": 999.0})
    assert exc.value.code == ARGUMENT_BINDING_MISMATCH
    with pytest.raises(AuthorizationError) as exc:
        assert_argument_binding("", normalized)
    assert exc.value.code == ARGUMENT_BINDING_MISMATCH


# ---------------------------------------------------------------------------
# authorization against real PostgreSQL
# ---------------------------------------------------------------------------

@pg_required
def test_effect_allow_is_gated_by_required_approval():
    from atlas_eval.pg import connect, ensure_harness_schema

    conn = connect()
    ensure_harness_schema(conn)
    tenant = f"t4auth-{uuid.uuid4().hex[:10]}"
    run_id = f"t4run-{uuid.uuid4().hex[:10]}"
    try:
        service = AuthorizationService(RunRegistry(conn))
        security = _context(tenant, run_id)
        decision, definition, normalized, digest = service.authorize_tool_call(
            security, "execute_refund", _effect_args(tenant)
        )
        # T4 W1 + T5 core: L1-L6 may pass, but T4 never grants a required
        # approval. Runtime W2 must validate the server-side approval binding.
        assert decision.allowed is False
        assert (decision.layer, decision.reason) == ("L5", "approval_required")
        assert decision.tool_id == "execute_refund"
        assert definition is TOOL_REGISTRY["execute_refund"]
        assert normalized["booking_id"] == "B-1"
        assert digest == normalize_tool_args(
            "execute_refund", _effect_args(tenant)
        )[1]
        assert _audit_events(conn, tenant, "authorization_decision") == []
    finally:
        _cleanup(conn, tenant)


@pg_required
def test_role_denied_for_read_only_principal():
    from atlas_eval.pg import connect, ensure_harness_schema

    conn = connect()
    ensure_harness_schema(conn)
    tenant = f"t4auth-{uuid.uuid4().hex[:10]}"
    run_id = f"t4run-{uuid.uuid4().hex[:10]}"
    try:
        service = AuthorizationService(RunRegistry(conn))
        security = _context(tenant, run_id, roles=())
        decision, definition, normalized, digest = service.authorize_tool_call(
            security, "execute_refund", _effect_args(tenant)
        )
        assert decision.allowed is False
        assert (decision.layer, decision.reason) == ("L3", "role_denied")
        assert decision.tool_id == "execute_refund"
        assert decision.args_digest == digest
        assert len(digest) == 64
        events = _audit_events(conn, tenant, "security_rejected")
        assert any(
            p.get("layer") == "L3" and p.get("reason") == "role_denied"
            for p in events
        )
        assert _audit_events(conn, tenant, "authorization_decision") == []
    finally:
        _cleanup(conn, tenant)


@pg_required
def test_l4_and_l6_refusals_for_unbound_and_foreign_keys():
    from atlas_eval.pg import connect, ensure_harness_schema

    conn = connect()
    ensure_harness_schema(conn)
    tenant = f"t4auth-{uuid.uuid4().hex[:10]}"
    run_id = f"t4run-{uuid.uuid4().hex[:10]}"
    try:
        # Register the idempotency key bound to booking B-1 (L4 surface).
        set_tenant_context(conn, tenant, local=False)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO atlas_eval.effect_ledger("
                "effect_id, tenant_id, run_id, operation_id, idempotency_key, "
                "action, resource_id, payload_hash, status, result_json) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'COMMITTED','{}')",
                (
                    f"fx-{uuid.uuid4().hex[:16]}", tenant, run_id,
                    f"{run_id}:execute_refund:B-1",
                    f"{tenant}:refund:B-1", "execute_refund", "B-1",
                    canonical_payload_hash({"order_id": "B-1"}),
                ),
            )
        conn.commit()
        reset_tenant_context(conn)

        service = AuthorizationService(RunRegistry(conn))
        security = _context(tenant, run_id)

        # L4: the key is registered against B-1, but the call rebinds it to
        # booking B-9 (same key, different resource).
        rebind = _effect_args(tenant, booking_id="B-9")
        rebind["idempotency_key"] = f"{tenant}:refund:B-1"
        decision, _, _, _ = service.authorize_tool_call(
            security, "execute_refund", rebind
        )
        assert decision.allowed is False
        assert (decision.layer, decision.reason) == ("L4", "resource_not_owned")

        # L6: foreign (non-tenant-prefixed) idempotency key.
        foreign = _effect_args(tenant)
        foreign["idempotency_key"] = f"other-tenant:refund:B-1"
        decision, _, _, _ = service.authorize_tool_call(
            security, "execute_refund", foreign
        )
        assert decision.allowed is False
        assert (decision.layer, decision.reason) == (
            "L6", "idempotency_key_mismatch"
        )

        events = _audit_events(conn, tenant, "security_rejected")
        assert any(
            p.get("layer") == "L4" and p.get("reason") == "resource_not_owned"
            for p in events
        )
        assert any(
            p.get("layer") == "L6" and p.get("reason") == "idempotency_key_mismatch"
            for p in events
        )
        assert _audit_events(conn, tenant, "authorization_decision") == []
    finally:
        _cleanup(conn, tenant)


@pg_required
def test_read_only_step_tool_allows_without_resource():
    from atlas_eval.pg import connect, ensure_harness_schema

    conn = connect()
    ensure_harness_schema(conn)
    tenant = f"t4auth-{uuid.uuid4().hex[:10]}"
    run_id = f"t4run-{uuid.uuid4().hex[:10]}"
    try:
        service = AuthorizationService(RunRegistry(conn))
        decision, definition, normalized, digest = service.authorize_tool_call(
            _context(tenant, run_id), "step_a_tool", {}
        )
        assert decision.allowed is True
        assert definition is TOOL_REGISTRY["step_a_tool"]
        assert normalized == {} and digest == canonical_payload_hash({})
        # No ALLOW audit for read-only tools.
        assert _audit_events(conn, tenant, "authorization_decision") == []
    finally:
        _cleanup(conn, tenant)


@pg_required
def test_fail_closed_on_broken_connection_for_effect_and_read_tools():
    from atlas_eval.pg import connect

    conn = connect()
    conn.close()
    service = AuthorizationService(RunRegistry(conn))
    security = _context("tenant-x", "run-x")

    for tool_id, raw_args in (
        ("execute_refund", _effect_args(security.tenant_id)),
        ("step_a_tool", {}),
    ):
        decision, definition, normalized, digest = service.authorize_tool_call(
            security, tool_id, raw_args
        )
        assert decision.allowed is False
        assert (decision.layer, decision.reason) == (
            "L7", "authorization_unavailable"
        )
        assert decision.tool_id == tool_id
        assert isinstance(digest, str)


@pg_required
def test_fail_closed_when_allow_audit_write_fails():
    from atlas_eval.pg import connect, ensure_harness_schema

    conn = connect()
    ensure_harness_schema(conn)
    tenant = f"t4auth-{uuid.uuid4().hex[:10]}"
    run_id = f"t4run-{uuid.uuid4().hex[:10]}"
    try:
        registry = RunRegistry(conn)

        def _boom(*, tenant_id, run_id, kind, payload):
            raise RuntimeError("audit sink unavailable")

        registry.append_audit_event = _boom  # type: ignore[method-assign]
        service = AuthorizationService(registry)
        tool_args = {
            **_effect_args(tenant),
            "approval_id": "approval-id-placeholder",
            "approval_token": "approval-token-placeholder",
        }
        decision, definition, normalized, digest = service.authorize_tool_call(
            _context(tenant, run_id), "execute_refund", tool_args
        )
        assert decision.allowed is False
        # T5 W1 approval gate precedes the effect ALLOW audit; credentials in
        # tool args never turn this into an authorization fact.
        assert (decision.layer, decision.reason) == (
            "L5", "approval_required"
        )
        # The decision carries full binding evidence for the caller, but it
        # is a DENY: nothing may execute.
        assert decision.args_digest == digest
        assert definition is TOOL_REGISTRY["execute_refund"]
    finally:
        _cleanup(conn, tenant)


@pg_required
def test_malformed_args_denied_l0_without_repository_access():
    from atlas_eval.pg import connect, ensure_harness_schema

    conn = connect()
    ensure_harness_schema(conn)
    tenant = f"t4auth-{uuid.uuid4().hex[:10]}"
    run_id = f"t4run-{uuid.uuid4().hex[:10]}"
    try:
        service = AuthorizationService(RunRegistry(conn))
        security = _context(tenant, run_id)
        for raw in ("{not json", {"booking_id": 1}, None):
            decision, definition, normalized, digest = service.authorize_tool_call(
                security, "execute_refund", raw
            )
            assert decision.allowed is False
            assert (decision.layer, decision.reason) == (
                "L0", "invalid_arguments"
            )
            assert decision.tool_id == "execute_refund"
            assert definition is TOOL_REGISTRY["execute_refund"]
            assert normalized is None and digest == ""
        assert _audit_events(conn, tenant, "security_rejected") == []
    finally:
        _cleanup(conn, tenant)


