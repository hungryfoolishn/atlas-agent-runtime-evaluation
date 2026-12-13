"""T5 W1 Approval Core tests.

Covers policy, token handling, tenant scoping, state transitions, binding
validation, transactional consumption, replay binding, RLS, and audit
fail-closed behavior against real PostgreSQL.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from atlas_eval.approval import (
    APPROVAL_POLICY_ID,
    APPROVAL_POLICY_VERSION,
    APPROVAL_TTL_SECONDS,
    ApprovalError,
    ApprovalLedger,
    ApprovalService,
)
from atlas_eval.authorization import normalize_tool_args
from atlas_eval.effects.canonical import canonical_payload_hash
from atlas_eval.pg import (
    connect,
    ensure_harness_schema,
    reset_tenant_context,
    set_tenant_context,
)
from atlas_eval.security_context import ROLE_PERMISSIONS, SecurityContext

DSN = __import__("os").environ.get("ATLAS_EVAL_PG_DSN", "")


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        connect().close()
        return True
    except Exception:
        return False


pg_required = pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: T5 approval tests need real PostgreSQL",
)


def _ctx(
    tenant: str,
    principal: str,
    *,
    roles=("effect_operator",),
    principal_type="worker",
) -> SecurityContext:
    return SecurityContext(
        tenant_id=tenant,
        principal_id=principal,
        principal_type=principal_type,
        roles=frozenset(roles),
        request_id=f"run-{principal}",
        issued_at=datetime.now(timezone.utc).isoformat(),
    )


def _args(tenant: str, booking_id: str = "B-1") -> dict:
    return {
        "booking_id": booking_id,
        "refund_amount": 120.5,
        "currency": "USD",
        "reason": "approved policy refund",
        "idempotency_key": f"{tenant}:refund:{booking_id}",
    }


def _create(service, tenant, requester, *, booking_id="B-1", operation=None):
    operation = operation or f"op-{uuid.uuid4().hex[:12]}"
    return service.create_request(
        requester,
        action_type="execute_refund",
        resource_type="booking",
        resource_id=booking_id,
        operation_id=operation,
        idempotency_key=_args(tenant, booking_id)["idempotency_key"],
        canonical_args=_args(tenant, booking_id),
        correlation_id="corr-t5",
    )


@pytest.fixture
def db():
    conn = connect()
    ensure_harness_schema(conn)
    yield conn
    conn.close()


@pytest.fixture
def tenant():
    return f"t5core-{uuid.uuid4().hex[:10]}"


def _cleanup(conn, tenant: str) -> None:
    if conn.info.transaction_status != 0:
        conn.rollback()
    set_tenant_context(conn, tenant)
    cur = conn.cursor()
    cur.execute("DELETE FROM atlas_eval.approval_requests WHERE tenant_id=%s", (tenant,))
    cur.execute("DELETE FROM atlas_eval.audit_events WHERE tenant_id=%s", (tenant,))
    conn.commit()
    reset_tenant_context(conn)


@pytest.fixture
def isolated(db, tenant):
    yield db
    _cleanup(db, tenant)


def _audit_kinds(conn, tenant: str, kind: str) -> list[dict]:
    set_tenant_context(conn, tenant)
    cur = conn.cursor()
    cur.execute(
        "SELECT payload_json FROM atlas_eval.audit_events "
        "WHERE tenant_id=%s AND kind=%s ORDER BY id",
        (tenant, kind),
    )
    rows = [dict(row[0]) for row in cur.fetchall()]
    reset_tenant_context(conn)
    return rows


def _row(conn, tenant: str, approval_id: str) -> dict:
    set_tenant_context(conn, tenant)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT approval_id, tenant_id, requester_principal_id, status,
               token_digest, payload_hash, args_digest, canonical_args_json,
               consumed_effect_id, consumed_operation_id, version
        FROM atlas_eval.approval_requests
        WHERE tenant_id=%s AND approval_id=%s
        """,
        (tenant, approval_id),
    )
    if cur.description is None:
        raise AssertionError("row query unexpectedly empty")
    names = [d.name for d in cur.description]
    raw = cur.fetchone()
    reset_tenant_context(conn)
    if raw is None:
        raise AssertionError("approval row missing")
    return dict(zip(names, raw))


def test_approval_role_has_frozen_permissions():
    assert ROLE_PERMISSIONS["approval_admin"] == frozenset(
        {"approval:approve", "approval:revoke"}
    )
    assert ApprovalError("approval_forbidden").code == "approval_forbidden"
    with pytest.raises(ValueError):
        ApprovalError("not_a_frozen_approval_code")
@pg_required
def test_create_request_binds_business_args_and_never_stores_token(isolated, tenant):
    requester = _ctx(tenant, "requester-1")
    service = ApprovalService(isolated)
    record, token = _create(service, tenant, requester)

    assert record.status == "PENDING"
    assert record.approver_policy_id == APPROVAL_POLICY_ID
    assert record.policy_version == APPROVAL_POLICY_VERSION
    assert record.version == 1
    assert token.startswith(record.approval_id + ".")
    assert len(token) > len(record.approval_id) + 40

    row = _row(isolated, tenant, record.approval_id)
    expected_digest = canonical_payload_hash(_args(tenant))
    business_normalized, business_digest = normalize_tool_args(
        "execute_refund", _args(tenant)
    )
    assert row["token_digest"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(row)
    assert row["args_digest"] == business_digest
    assert row["payload_hash"] == canonical_payload_hash(
        {"tenant_id": tenant, **business_normalized}
    )
    assert row["canonical_args_json"] == business_normalized

    requested = _audit_kinds(isolated, tenant, "approval_requested")
    created = _audit_kinds(isolated, tenant, "approval_created")
    assert len(requested) == len(created) == 1
    assert token not in json.dumps(requested + created)
    assert requested[0]["operation_id"] == record.operation_id
    assert created[0]["approval_id"] == record.approval_id


@pg_required
def test_digest_excludes_approval_credentials_and_schema_rejects_security_fields(isolated, tenant):
    requester = _ctx(tenant, "requester-digest")
    args = _args(tenant)
    cred_args = {
        **args,
        "approval_id": "approval-x",
        "approval_token": "token-x",
    }
    norm_cred, cred_digest = normalize_tool_args("execute_refund", cred_args)
    norm_plain, plain_digest = normalize_tool_args("execute_refund", args)
    assert norm_cred["approval_id"] == "approval-x"
    assert norm_cred["approval_token"] == "token-x"
    assert cred_digest == plain_digest
    for forbidden in ("tenant_id", "principal_id", "roles", "approved", "authorization"):
        with pytest.raises(ApprovalError):
            ApprovalService(isolated).create_request(
                requester,
                action_type="execute_refund",
                resource_type="booking",
                resource_id="B-1",
                operation_id=f"op-{uuid.uuid4().hex[:10]}",
                idempotency_key=args["idempotency_key"],
                canonical_args={**args, forbidden: "evil"},
            )


@pg_required
def test_unknown_policy_and_invalid_resource_fail_closed(isolated, tenant):
    service = ApprovalService(isolated)
    requester = _ctx(tenant, "requester-unknown")
    with pytest.raises(ApprovalError) as exc:
        service.create_request(
            requester,
            action_type="execute_refund",
            resource_type="booking",
            resource_id="B-other",
            operation_id=f"op-{uuid.uuid4().hex[:10]}",
            idempotency_key=_args(tenant)["idempotency_key"],
            canonical_args=_args(tenant),
        )
    assert exc.value.code == "approval_binding_mismatch"
    with pytest.raises(ApprovalError) as exc:
        service.create_request(
            requester,
            action_type="delete_world",
            resource_type="booking",
            resource_id="B-1",
            operation_id=f"op-{uuid.uuid4().hex[:10]}",
            idempotency_key=_args(tenant)["idempotency_key"],
            canonical_args=_args(tenant),
        )
    assert exc.value.code == "approval_policy_unknown"


@pg_required
def test_duplicate_operation_is_unique_per_tenant(isolated, tenant):
    service = ApprovalService(isolated)
    requester = _ctx(tenant, "requester-dup")
    operation = f"op-{uuid.uuid4().hex[:12]}"
    _create(service, tenant, requester, operation=operation)
    with pytest.raises(ApprovalError):
        _create(service, tenant, requester, operation=operation)


@pg_required
def test_admin_can_approve_and_requester_cannot_self_approve(isolated, tenant):
    service = ApprovalService(isolated)
    requester = _ctx(tenant, "requester-self")
    record, _ = _create(service, tenant, requester)

    with pytest.raises(ApprovalError) as exc:
        service.approve_request(
            _ctx(tenant, "requester-self", roles=("approval_admin",)),
            record.approval_id,
            "self approve",
        )
    assert exc.value.code == "approval_self_denied"
    with pytest.raises(ApprovalError) as exc:
        service.approve_request(
            _ctx(tenant, "not-admin"),
            record.approval_id,
            "not admin",
        )
    assert exc.value.code == "approval_forbidden"

    approved = service.approve_request(
        _ctx(tenant, "admin-1", roles=("approval_admin",), principal_type="controller"),
        record.approval_id,
        "approved by operator admin",
    )
    assert approved.status == "APPROVED"
    assert approved.approver_principal_id == "admin-1"
    assert approved.decision_reason == "approved by operator admin"
    assert approved.version == 2
    assert _audit_kinds(isolated, tenant, "approval_approve")
@pg_required
def test_reject_and_revoke_are_terminal_and_audited(isolated, tenant):
    service = ApprovalService(isolated)
    admin = _ctx(tenant, "admin-term", roles=("approval_admin",), principal_type="controller")
    requester = _ctx(tenant, "requester-term")
    rejected, _ = _create(service, tenant, requester)
    approved_record = service.reject_request(admin, rejected.approval_id, "no evidence")
    assert approved_record.status == "REJECTED"
    with pytest.raises(ApprovalError) as exc:
        service.approve_request(admin, rejected.approval_id, "too late")
    assert exc.value.code == "approval_invalid_state"

    revoked, token = _create(service, tenant, requester)
    service.approve_request(admin, revoked.approval_id, "ok")
    revoked_record = service.revoke_request(admin, revoked.approval_id, "customer withdrew")
    assert revoked_record.status == "REVOKED"
    with pytest.raises(ApprovalError) as exc:
        service.validate_execution(
            requester,
            approval_id=revoked.approval_id,
            approval_token=token,
            action_type="execute_refund",
            resource_type="booking",
            resource_id="B-1",
            operation_id=revoked.operation_id,
            idempotency_key=_args(tenant)["idempotency_key"],
            canonical_args=_args(tenant),
        )
    assert exc.value.code == "approval_invalid_state"
    assert _audit_kinds(isolated, tenant, "approval_reject")
    assert _audit_kinds(isolated, tenant, "approval_revoke")


@pg_required
def test_lazy_expiration_is_terminal(isolated, tenant, monkeypatch):
    service = ApprovalService(isolated)
    requester = _ctx(tenant, "requester-exp")
    record, token = _create(service, tenant, requester)
    admin = _ctx(tenant, "admin-exp", roles=("approval_admin",), principal_type="controller")
    service.approve_request(admin, record.approval_id, "ok")
    future = datetime.now(timezone.utc) + timedelta(seconds=APPROVAL_TTL_SECONDS + 1)
    monkeypatch.setattr("atlas_eval.approval._utcnow", lambda: future)
    expired = service.get_request(requester, record.approval_id)
    assert expired.status == "EXPIRED"
    with pytest.raises(ApprovalError) as exc:
        service.validate_execution(
            requester,
            approval_id=record.approval_id,
            approval_token=token,
            action_type="execute_refund",
            resource_type="booking",
            resource_id="B-1",
            operation_id=record.operation_id,
            idempotency_key=_args(tenant)["idempotency_key"],
            canonical_args=_args(tenant),
        )
    assert exc.value.code == "approval_expired"


@pg_required
def test_validate_execution_checks_tenant_token_principal_and_bindings(isolated, tenant):
    service = ApprovalService(isolated)
    requester = _ctx(tenant, "requester-val")
    record, token = _create(service, tenant, requester)
    admin = _ctx(tenant, "admin-val", roles=("approval_admin",), principal_type="controller")
    service.approve_request(admin, record.approval_id, "ok")

    grant = service.validate_execution(
        requester,
        approval_id=record.approval_id,
        approval_token=token,
        action_type="execute_refund",
        resource_type="booking",
        resource_id="B-1",
        operation_id=record.operation_id,
        idempotency_key=_args(tenant)["idempotency_key"],
        canonical_args=_args(tenant),
    )
    assert grant.effect_id is None
    assert grant.args_digest == record.args_digest
    assert grant.payload_hash == record.payload_hash

    other_tenant = f"t5core-other-{uuid.uuid4().hex[:8]}"
    try:
        with pytest.raises(ApprovalError) as exc:
            service.validate_execution(
                _ctx(other_tenant, "requester-val"),
                approval_id=record.approval_id,
                approval_token=token,
                action_type="execute_refund",
                resource_type="booking",
                resource_id="B-1",
                operation_id=record.operation_id,
                idempotency_key=_args(other_tenant)["idempotency_key"],
                canonical_args=_args(other_tenant),
            )
        assert exc.value.code == "approval_not_found"
    finally:
        pass

    with pytest.raises(ApprovalError) as exc:
        service.validate_execution(
            requester,
            approval_id=record.approval_id,
            approval_token="not-token",
            action_type="execute_refund",
            resource_type="booking",
            resource_id="B-1",
            operation_id=record.operation_id,
            idempotency_key=_args(tenant)["idempotency_key"],
            canonical_args=_args(tenant),
        )
    assert exc.value.code == "approval_invalid_token"
    with pytest.raises(ApprovalError) as exc:
        service.validate_execution(
            _ctx(tenant, "different-worker"),
            approval_id=record.approval_id,
            approval_token=token,
            action_type="execute_refund",
            resource_type="booking",
            resource_id="B-1",
            operation_id=record.operation_id,
            idempotency_key=_args(tenant)["idempotency_key"],
            canonical_args=_args(tenant),
        )
    assert exc.value.code == "approval_forbidden"
    with pytest.raises(ApprovalError) as exc:
        service.validate_execution(
            requester,
            approval_id=record.approval_id,
            approval_token=token,
            action_type="execute_refund",
            resource_type="booking",
            resource_id="B-1",
            operation_id=record.operation_id,
            idempotency_key="wrong-key",
            canonical_args={**_args(tenant), "idempotency_key": "wrong-key"},
        )
    assert exc.value.code == "approval_binding_mismatch"


@pg_required
def test_transactional_consumption_binds_effect_and_replay(isolated, tenant):
    service = ApprovalService(isolated)
    requester = _ctx(tenant, "requester-cons")
    record, token = _create(service, tenant, requester)
    admin = _ctx(tenant, "admin-cons", roles=("approval_admin",), principal_type="controller")
    service.approve_request(admin, record.approval_id, "ok")
    effect_id = f"effect-{uuid.uuid4().hex[:12]}"

    with isolated.transaction():
        grant = ApprovalLedger(isolated).consume_for_effect(
            requester,
            approval_id=record.approval_id,
            approval_token=token,
            effect_id=effect_id,
            action_type="execute_refund",
            resource_type="booking",
            resource_id="B-1",
            operation_id=record.operation_id,
            idempotency_key=_args(tenant)["idempotency_key"],
            canonical_args=_args(tenant),
        )
    assert grant.effect_id == effect_id
    row = _row(isolated, tenant, record.approval_id)
    assert row["status"] == "CONSUMED"
    assert row["consumed_effect_id"] == effect_id
    assert row["consumed_operation_id"] == record.operation_id
    assert _audit_kinds(isolated, tenant, "approval_consumed")

    with pytest.raises(ApprovalError) as exc:
        ApprovalLedger(isolated).consume_for_effect(
            requester,
            approval_id=record.approval_id,
            approval_token=token,
            effect_id=f"effect-{uuid.uuid4().hex[:12]}",
            action_type="execute_refund",
            resource_type="booking",
            resource_id="B-1",
            operation_id=record.operation_id,
            idempotency_key=_args(tenant)["idempotency_key"],
            canonical_args=_args(tenant),
        )
    assert exc.value.code == "approval_already_consumed"

    replay = service.validate_execution(
        requester,
        approval_id=record.approval_id,
        approval_token=token,
        action_type="execute_refund",
        resource_type="booking",
        resource_id="B-1",
        operation_id=record.operation_id,
        idempotency_key=_args(tenant)["idempotency_key"],
        canonical_args=_args(tenant),
        expected_effect_id=effect_id,
    )
    assert replay.effect_id == effect_id
    with pytest.raises(ApprovalError) as exc:
        service.validate_execution(
            requester,
            approval_id=record.approval_id,
            approval_token=token,
            action_type="execute_refund",
            resource_type="booking",
            resource_id="B-1",
            operation_id=record.operation_id,
            idempotency_key=_args(tenant)["idempotency_key"],
            canonical_args=_args(tenant),
            expected_effect_id="wrong-effect",
        )
    assert exc.value.code == "approval_binding_mismatch"
    with pytest.raises(ApprovalError) as exc:
        service.validate_execution(
            requester,
            approval_id=record.approval_id,
            approval_token=token,
            action_type="execute_refund",
            resource_type="booking",
            resource_id="B-1",
            operation_id=record.operation_id,
            idempotency_key=_args(tenant)["idempotency_key"],
            canonical_args=_args(tenant),
        )
    assert exc.value.code == "approval_already_consumed"
@pg_required
def test_consumption_audit_failure_rolls_back_entire_transaction(isolated, tenant):
    service = ApprovalService(isolated)
    requester = _ctx(tenant, "requester-audit")
    record, token = _create(service, tenant, requester)
    admin = _ctx(tenant, "admin-audit", roles=("approval_admin",), principal_type="controller")
    service.approve_request(admin, record.approval_id, "ok")

    ledger = ApprovalLedger(isolated)
    def _boom(**kwargs):
        raise RuntimeError("audit sink unavailable")
    ledger._audit = _boom
    effect_id = f"effect-{uuid.uuid4().hex[:12]}"
    with pytest.raises(RuntimeError):
        with isolated.transaction():
            ledger.consume_for_effect(
                requester,
                approval_id=record.approval_id,
                approval_token=token,
                effect_id=effect_id,
                action_type="execute_refund",
                resource_type="booking",
                resource_id="B-1",
                operation_id=record.operation_id,
                idempotency_key=_args(tenant)["idempotency_key"],
                canonical_args=_args(tenant),
            )
    row = _row(isolated, tenant, record.approval_id)
    assert row["status"] == "APPROVED"
    assert row["consumed_effect_id"] is None
    assert not _audit_kinds(isolated, tenant, "approval_consumed")


@pg_required
def test_lifecycle_audit_failure_rolls_back_decision(isolated, tenant):
    service = ApprovalService(isolated)
    requester = _ctx(tenant, "requester-dec")
    record, _ = _create(service, tenant, requester)
    def _boom(**kwargs):
        raise RuntimeError("audit sink unavailable")
    service._audit = _boom
    with pytest.raises(RuntimeError):
        service.approve_request(
            _ctx(tenant, "admin-dec", roles=("approval_admin",), principal_type="controller"),
            record.approval_id,
            "ok",
        )
    row = _row(isolated, tenant, record.approval_id)
    assert row["status"] == "PENDING"
    assert row["version"] == 1


@pg_required
def test_database_trigger_blocks_illegal_transition_and_binding_change(isolated, tenant):
    service = ApprovalService(isolated)
    requester = _ctx(tenant, "requester-trig")
    record, _ = _create(service, tenant, requester)
    set_tenant_context(isolated, tenant)
    cur = isolated.cursor()
    with pytest.raises(Exception):
        cur.execute(
            "UPDATE atlas_eval.approval_requests SET operation_id=%s "
            "WHERE approval_id=%s",
            ("changed", record.approval_id),
        )
    isolated.rollback()
    service.reject_request(
        _ctx(tenant, "admin-trig", roles=("approval_admin",), principal_type="controller"),
        record.approval_id,
        "not valid",
    )
    set_tenant_context(isolated, tenant)
    cur = isolated.cursor()
    with pytest.raises(Exception):
        cur.execute(
            "UPDATE atlas_eval.approval_requests SET status='APPROVED', "
            "decision_reason='illegal', approver_principal_id='admin', "
            "decided_at=now(), version=version+1 WHERE approval_id=%s",
            (record.approval_id,),
        )
    isolated.rollback()
    reset_tenant_context(isolated)


@pg_required
def test_schema_has_frozen_constraints_trigger_and_rls(isolated, tenant):
    isolated.commit()
    cur = isolated.cursor()
    cur.execute(
        """
        SELECT c.relrowsecurity, c.relforcerowsecurity
        FROM pg_class c
        WHERE c.oid = 'atlas_eval.approval_requests'::regclass
        """
    )
    assert cur.fetchone() == (True, True)
    cur.execute(
        """
        SELECT 1 FROM pg_constraint
        WHERE conrelid='atlas_eval.approval_requests'::regclass
          AND conname='approval_requests_status_check'
        """
    )
    assert cur.fetchone() is not None
    cur.execute(
        """
        SELECT 1 FROM pg_constraint
        WHERE conrelid='atlas_eval.approval_requests'::regclass
          AND conname='approval_requests_tenant_id_operation_id_key'
        """
    )
    assert cur.fetchone() is not None
    cur.execute(
        """
        SELECT 1 FROM pg_trigger
        WHERE tgrelid='atlas_eval.approval_requests'::regclass
          AND tgname='approval_requests_lifecycle_immutable' AND NOT tgisinternal
        """
    )
    assert cur.fetchone() is not None
    cur.execute(
        """
        SELECT 1 FROM pg_policies
        WHERE schemaname='atlas_eval' AND tablename='approval_requests'
          AND policyname='tenant_isolation_approval_requests'
        """
    )
    assert cur.fetchone() is not None
    isolated.rollback()


@pg_required
def test_missing_tenant_context_denies_reads(isolated, tenant):
    service = ApprovalService(isolated)
    requester = _ctx(tenant, "requester-rls")
    record, _ = _create(service, tenant, requester)
    isolated.commit()
    reset_tenant_context(isolated)
    cur = isolated.cursor()
    cur.execute("SELECT count(*) FROM atlas_eval.approval_requests")
    assert cur.fetchone()[0] == 0
    isolated.rollback()


@pg_required
def test_ensure_harness_schema_is_idempotent_for_approval_table(isolated):
    ensure_harness_schema(isolated)
    ensure_harness_schema(isolated)
    isolated.rollback()


@pg_required
def test_get_request_is_tenant_scoped(isolated, tenant):
    service = ApprovalService(isolated)
    requester = _ctx(tenant, "requester-get")
    record, _ = _create(service, tenant, requester)
    fetched = service.get_request(requester, record.approval_id)
    assert fetched.approval_id == record.approval_id
    other_tenant = f"t5core-other-{uuid.uuid4().hex[:8]}"
    with pytest.raises(ApprovalError) as exc:
        service.get_request(_ctx(other_tenant, "requester-get"), record.approval_id)
    assert exc.value.code == "approval_not_found"
