"""T5 W2 runtime/adversarial integration tests.

These tests exercise the real PostgreSQL approval/effect boundary and the real
LangGraph/Agno tool entry points. ApprovalService/EffectService are never
mocked. W1-positive cases are marked separately and skip only when the W1
module/schema is not yet available; refusal and fail-closed cases still run.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")

from atlas_eval.authorization import AuthorizationError
from atlas_eval.effects import (
    EffectAuthorizationError,
    EffectError,
    EffectService,
    canonical_payload_hash,
    make_simulated_executor,
)
from atlas_eval.pg import connect, reset_tenant_context, set_tenant_context
from atlas_eval.run_registry import RunRegistry
from atlas_eval.security_context import SecurityContext, SecurityRejection
from atlas_eval.t1_runtime import (
    T1RuntimeContext,
    _approval_grant_for_effect,
    _authorize_effect_core,
    build_agno_tools,
    build_langgraph_tools,
)

try:
    from atlas_eval.approval import ApprovalError, ApprovalService
except ImportError:
    ApprovalError = None
    ApprovalService = None


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        conn = connect()
        conn.close()
        return True
    except Exception:
        return False


def _w1_available() -> bool:
    return ApprovalService is not None


pg_required = pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: real-runtime T5 integration tests",
)
w1_required = pytest.mark.skipif(
    not _w1_available(),
    reason="W1 ApprovalService not landed yet; positive T5 integration deferred",
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _fresh_env():
    conn = connect()
    tenant = f"t5adv-{uuid.uuid4().hex[:10]}"
    run_id = f"t5run-{uuid.uuid4().hex[:10]}"
    set_tenant_context(conn, tenant)
    return conn, RunRegistry(conn), tenant, run_id


def _register(registry, tenant, run_id, *, roles=("effect_operator",)):
    set_tenant_context(registry.conn, tenant)
    record = registry.register_run(
        run_id=run_id,
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type="worker",
        roles=roles,
        request_id=run_id,
        candidate="deepagents_langgraph",
        auth_level="harness_server_issued",
        issued_at=datetime.now(timezone.utc).isoformat(),
    )
    registry.conn.commit()
    return record


def _security(registry, tenant, run_id, *, roles=("effect_operator",)):
    record = _register(registry, tenant, run_id, roles=roles)
    return SecurityContext(
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type="worker",
        roles=roles,
        request_id=run_id,
        authentication="harness_server_issued",
        issued_at=record.issued_at,
    )


def _effect_kwargs(tenant, booking_id, *, key=None, amount=10.0):
    del tenant
    return {
        "booking_id": booking_id,
        "refund_amount": amount,
        "currency": "CNY",
        "reason": "t5 adversarial scenario",
        "idempotency_key": key or f"t5:execute_refund:{booking_id}",
    }


def _effect_ctx(conn, security, registry, booking_id, key):
    eff = _effect_kwargs(
        security.tenant_id,
        booking_id,
        key=key or f"{tenant_segment(security)}:execute_refund:{booking_id}",
    )
    return T1RuntimeContext(
        conn=conn,
        markers=object(),
        cfg={
            "run_id": security.request_id,
            "tenant_id": security.tenant_id,
            "worker_id": security.principal_id,
            "candidate": "deepagents_langgraph",
            "effect": dict(eff),
        },
        effect_config=dict(eff),
        security_context=security,
        run_registry=registry,
    )


def tenant_segment(security):
    return security.tenant_id


def _service_conn(tenant):
    conn = connect()
    set_tenant_context(conn, tenant)
    return conn


def _create_approval(conn, requester, eff, *, operation_id, approver=None):
    """Create and approve a real W1 request; returns (approval_id, token)."""
    service = ApprovalService(conn)
    record, token = service.create_request(
        requester,
        action_type="execute_refund",
        resource_type="booking",
        resource_id=eff["booking_id"],
        operation_id=operation_id,
        idempotency_key=eff["idempotency_key"],
        canonical_args=dict(eff),
    )
    service.approve_request(
        approver or requester,
        record.approval_id,
        "T5 W2 integration approval",
    )
    conn.commit()
    return record.approval_id, token


def _create_pending_approval(conn, requester, eff, *, operation_id):
    service = ApprovalService(conn)
    record, token = service.create_request(
        requester,
        action_type="execute_refund",
        resource_type="booking",
        resource_id=eff["booking_id"],
        operation_id=operation_id,
        idempotency_key=eff["idempotency_key"],
        canonical_args=dict(eff),
    )
    conn.commit()
    return record.approval_id, token


def _direct_execute(
    ctx,
    conn,
    security,
    eff,
    *,
    approval_id=None,
    approval_token=None,
):
    """Invoke EffectService directly after the same T5 grant builder."""
    operation_id = f"{ctx.run_id}:execute_refund:{eff['booking_id']}"
    service = EffectService(conn)
    approval = None
    if approval_id is not None and approval_token is not None:
        approval = _approval_grant_for_effect(
            ctx,
            conn,
            security,
            approval_id=approval_id,
            approval_token=approval_token,
            operation_id=operation_id,
            normalized_args=dict(eff),
        )
    payload = {"tenant_id": security.tenant_id, **eff}
    payload_hash = canonical_payload_hash(payload)
    return service.execute_effect(
        principal=security,
        run_id=ctx.run_id,
        action="execute_refund",
        resource_id=eff["booking_id"],
        payload=payload,
        idempotency_key=eff["idempotency_key"],
        payload_hash=payload_hash,
        effect_executor=make_simulated_executor(
            {
                "refund_id": f"R-{eff['booking_id']}",
                "executed": True,
                "amount": eff["refund_amount"],
                "currency": eff["currency"],
            },
            conn,
        ),
        operation_id=operation_id,
        approval=approval,
    )


def _langgraph_refund_fn(ctx):
    tools = build_langgraph_tools(ctx)
    return next(t for t in tools if t.name == "execute_refund").func


def _agno_refund_fn(ctx):
    return build_agno_tools(ctx)[-1]


def _effect_rows(conn, tenant):
    set_tenant_context(conn, tenant)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM atlas_eval.effect_ledger WHERE tenant_id=%s",
            (tenant,),
        )
        ledger = cur.fetchone()[0]
        cur.execute(
            "SELECT COUNT(*) FROM atlas_eval.simulated_effect_journal "
            "WHERE tenant_id=%s",
            (tenant,),
        )
        journal = cur.fetchone()[0]
    reset_tenant_context(conn)
    conn.commit()
    return ledger, journal


def _audit_events(conn, tenant):
    set_tenant_context(conn, tenant)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT kind, payload_json FROM atlas_eval.audit_events "
            "WHERE tenant_id=%s ORDER BY id",
            (tenant,),
        )
        rows = [(kind, dict(payload)) for kind, payload in cur.fetchall()]
    reset_tenant_context(conn)
    conn.commit()
    return rows


def _approval_state(conn, tenant, approval_id):
    set_tenant_context(conn, tenant)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT status, consumed_effect_id, consumed_operation_id, "
            "token_digest FROM atlas_eval.approval_requests "
            "WHERE tenant_id=%s AND approval_id=%s",
            (tenant, approval_id),
        )
        row = cur.fetchone()
    reset_tenant_context(conn)
    conn.commit()
    return row


def _drop_audit_fail_trigger(conn):
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("DROP TRIGGER IF EXISTS t5_w2_audit_fail ON atlas_eval.audit_events")
        cur.execute("DROP FUNCTION IF EXISTS atlas_eval.t5_w2_audit_fail_fn()")
    conn.commit()


def _install_audit_fail_trigger(conn):
    name = "t5_w2_audit_fail"
    with conn.cursor() as cur:
        cur.execute("DROP TRIGGER IF EXISTS t5_w2_audit_fail ON atlas_eval.audit_events")
        cur.execute("DROP FUNCTION IF EXISTS atlas_eval.t5_w2_audit_fail_fn()")
        cur.execute(
            """
            CREATE FUNCTION atlas_eval.t5_w2_audit_fail_fn() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 't5_audit_fail_closed';
            END;
            $$;
            """
        )
        cur.execute(
            """
            CREATE TRIGGER t5_w2_audit_fail
            BEFORE INSERT ON atlas_eval.audit_events
            FOR EACH ROW WHEN (NEW.kind = 'approval_consumed')
            EXECUTE FUNCTION atlas_eval.t5_w2_audit_fail_fn()
            """
        )
    conn.commit()


def _cleanup(conn, tenant, run_ids):
    conn.rollback()
    set_tenant_context(conn, tenant)
    with conn.cursor() as cur:
        cur.execute("DROP TRIGGER IF EXISTS t5_w2_audit_fail ON atlas_eval.audit_events")
        cur.execute("DROP FUNCTION IF EXISTS atlas_eval.t5_w2_audit_fail_fn()")
        try:
            cur.execute(
                "DELETE FROM atlas_eval.approval_requests WHERE tenant_id=%s",
                (tenant,),
            )
        except Exception:
            conn.rollback()
            set_tenant_context(conn, tenant)
        for run_id in run_ids:
            cur.execute(
                "DELETE FROM atlas_eval.runtime_state_bindings WHERE run_id=%s",
                (run_id,),
            )
            cur.execute(
                "DELETE FROM atlas_eval.t1_step_execution WHERE run_id=%s",
                (run_id,),
            )
            cur.execute(
                "DELETE FROM atlas_eval.crash_markers WHERE run_id=%s", (run_id,)
            )
            cur.execute(
                "DELETE FROM atlas_eval.t1_events WHERE run_id=%s", (run_id,)
            )
            cur.execute("DELETE FROM atlas_eval.runs WHERE run_id=%s", (run_id,))
        cur.execute(
            "DELETE FROM atlas_eval.simulated_effect_journal WHERE tenant_id=%s",
            (tenant,),
        )
        cur.execute(
            "DELETE FROM atlas_eval.effect_ledger WHERE tenant_id=%s", (tenant,)
        )
        cur.execute(
            "DELETE FROM atlas_eval.audit_events WHERE tenant_id=%s "
            "OR payload_json->>'tenant_id'=%s",
            (tenant, tenant),
        )
    reset_tenant_context(conn)
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# refusals that do not require the W1 lifecycle module
# ---------------------------------------------------------------------------


@pg_required
def test_direct_effect_refusal_without_approval():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        eff = dict(ctx.effect_config)
        svc_conn = _service_conn(tenant)
        try:
            with pytest.raises((EffectAuthorizationError, EffectError)) as exc:
                _direct_execute(ctx, svc_conn, security, eff)
        finally:
            svc_conn.close()
        assert "approval" in str(exc.value)
        assert _effect_rows(conn, tenant) == (0, 0)
        audits = _audit_events(conn, tenant)
        assert any(
            kind == "approval_validation_failed"
            and payload.get("reason") == "approval_required"
            for kind, payload in audits
        )
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_langgraph_tool_refusal_without_approval():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        with pytest.raises((EffectAuthorizationError, EffectError)) as exc:
            _langgraph_refund_fn(ctx)(**dict(ctx.effect_config))
        assert "approval" in str(exc.value).lower()
        assert _effect_rows(conn, tenant) == (0, 0)
        assert "E" not in ctx.store
        audits = _audit_events(conn, tenant)
        assert any(
            kind in {"approval_validation_failed", "security_rejected"}
            and "approval" in json.dumps(payload)
            for kind, payload in audits
        )
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_agno_tool_refusal_without_approval():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        with pytest.raises((EffectAuthorizationError, EffectError)) as exc:
            _agno_refund_fn(ctx)(**dict(ctx.effect_config))
        assert "approval" in str(exc.value).lower()
        assert _effect_rows(conn, tenant) == (0, 0)
        assert "E" not in ctx.store
        audits = _audit_events(conn, tenant)
        assert any(
            kind in {"approval_validation_failed", "security_rejected"}
            and "approval" in json.dumps(payload)
            for kind, payload in audits
        )
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_model_approved_true_is_not_an_approval_fact():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        forged = {**ctx.effect_config, "approved": True}
        from atlas_eval.security_context import SecurityRejection

        with pytest.raises(SecurityRejection) as exc:
            _authorize_effect_core(ctx, forged)
        assert exc.value.layer == "L0"
        # The real compiled tool schema also refuses the extra field at the
        # framework routing boundary; neither path treats it as authority.
        with pytest.raises(TypeError):
            _langgraph_refund_fn(ctx)(**forged)
        assert _effect_rows(conn, tenant) == (0, 0)
        audits = _audit_events(conn, tenant)
        assert any(
            kind == "security_rejected"
            and payload.get("layer") == "L0"
            for kind, payload in audits
        )
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# W1-backed positive and adversarial paths
# ---------------------------------------------------------------------------


@pg_required
@w1_required
def test_valid_approval_positive_control_and_replay():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        try:
            approver = _security(
                registry, tenant, f"{run_id}-approver",
                roles=("approval_admin",),
            )
            approval_id, token = _create_approval(
                svc_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
            result = _direct_execute(
                ctx,
                svc_conn,
                security,
                eff,
                approval_id=approval_id,
                approval_token=token,
            )
            assert result.status == "COMMITTED"
            assert result.replayed is False
            assert result.operation_id == operation_id
            assert _effect_rows(conn, tenant) == (1, 1)
            row = _approval_state(conn, tenant, approval_id)
            assert row[0] == "CONSUMED"
            assert row[1] == result.effect_id
            assert row[2] == operation_id
        finally:
            svc_conn.close()

        # effect_config approval fixture: runtime reuses the same consumed
        # approval and T2 returns the original result without a second effect.
        ctx.effect_config.update(approval_id=approval_id, approval_token=token)
        output = json.loads(_langgraph_refund_fn(ctx)(**dict(ctx.effect_config)))
        # The frozen T2 tool contract returns the original business JSON.
        assert output == result.result
        runtime_audits = _audit_events(conn, tenant)
        assert any(kind == "effect_replayed" for kind, _payload in runtime_audits)
        assert _effect_rows(conn, tenant) == (1, 1)
        assert _approval_state(conn, tenant, approval_id)[0] == "CONSUMED"

        audits = _audit_events(conn, tenant)
        kinds = {kind for kind, _payload in audits}
        assert {"approval_requested", "approval_created", "approval_consumed", "effect_created"} <= kinds
        flattened = json.dumps(audits, default=str)
        assert token not in flattened
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
@w1_required
def test_forged_args_digest_refused():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        try:
            approver = _security(
                registry, tenant, f"{run_id}-approver",
                roles=("approval_admin",),
            )
            approval_id, token = _create_approval(
                svc_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
            changed = {**eff, "refund_amount": 999.0}
            with pytest.raises(ApprovalError) as exc:
                _direct_execute(
                    ctx,
                    svc_conn,
                    security,
                    changed,
                    approval_id=approval_id,
                    approval_token=token,
                )
            assert exc.value.code == "approval_binding_mismatch"
        finally:
            svc_conn.close()
        assert _effect_rows(conn, tenant) == (0, 0)
        assert _approval_state(conn, tenant, approval_id)[0] == "APPROVED"
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
@w1_required
def test_forged_token_refused():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        try:
            approver = _security(
                registry, tenant, f"{run_id}-approver",
                roles=("approval_admin",),
            )
            approval_id, token = _create_approval(
                svc_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
            with pytest.raises(ApprovalError) as exc:
                _direct_execute(
                    ctx,
                    svc_conn,
                    security,
                    eff,
                    approval_id=approval_id,
                    approval_token=token + "forged",
                )
            assert exc.value.code == "approval_invalid_token"
        finally:
            svc_conn.close()
        assert _effect_rows(conn, tenant) == (0, 0)
        assert _approval_state(conn, tenant, approval_id)[0] == "APPROVED"
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
@w1_required
def test_cross_tenant_approval_refused():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        owner_security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, owner_security, registry, f"booking-{run_id}", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        owner_approver = _security(
            registry, tenant, f"{run_id}-approver", roles=("approval_admin",)
        )
        owner_conn = _service_conn(tenant)
        try:
            approval_id, token = _create_approval(
                owner_conn, owner_security, eff, operation_id=operation_id,
                approver=owner_approver,
            )
        finally:
            owner_conn.close()

        foreign_run = f"t5foreign-{uuid.uuid4().hex[:8]}"
        foreign_conn, foreign_registry, foreign_tenant, _ = _fresh_env()
        foreign_run = foreign_tenant.replace("t5adv-", "t5run-")
        try:
            foreign_security = _security(
                foreign_registry, foreign_tenant, foreign_run
            )
            foreign_ctx = _effect_ctx(
                foreign_conn,
                foreign_security,
                foreign_registry,
                f"booking-{foreign_run}",
                None,
            )
            svc_conn = _service_conn(foreign_tenant)
            try:
                with pytest.raises(ApprovalError) as exc:
                    _direct_execute(
                        foreign_ctx,
                        svc_conn,
                        foreign_security,
                        dict(foreign_ctx.effect_config),
                        approval_id=approval_id,
                        approval_token=token,
                    )
                assert exc.value.code in {"approval_forbidden", "approval_not_found"}
            finally:
                svc_conn.close()
            assert _effect_rows(foreign_conn, foreign_tenant) == (0, 0)
            assert _effect_rows(conn, tenant) == (0, 0)
        finally:
            _cleanup(foreign_conn, foreign_tenant, [foreign_run])
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
@w1_required
def test_concurrent_consumption_has_one_effect():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        approver = _security(
            registry, tenant, f"{run_id}-approver", roles=("approval_admin",)
        )
        fixture_conn = _service_conn(tenant)
        try:
            approval_id, token = _create_approval(
                fixture_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
        finally:
            fixture_conn.close()

        outcomes = []
        errors = []

        def worker():
            worker_conn = _service_conn(tenant)
            try:
                result = _direct_execute(
                    ctx,
                    worker_conn,
                    security,
                    eff,
                    approval_id=approval_id,
                    approval_token=token,
                )
                outcomes.append(result)
            except Exception as exc:
                errors.append(exc)
            finally:
                worker_conn.close()

        barrier = threading.Barrier(2)
        original_worker = worker

        def synchronized_worker():
            barrier.wait()
            original_worker()

        threads = [threading.Thread(target=synchronized_worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        # Exactly one fresh consumption/claim. A loser may safely replay the
        # terminal row; it must never execute a second side effect.
        fresh = [r for r in outcomes if not r.replayed]
        assert len(fresh) == 1, [
            (getattr(r, "effect_id", None), getattr(r, "status", None), getattr(r, "replayed", None))
            for r in outcomes
        ] + [(type(e).__name__, str(e)) for e in errors]
        assert fresh[0].status == "COMMITTED"
        assert len({r.effect_id for r in outcomes}) == 1
        assert all(
            isinstance(e, (ApprovalError, EffectAuthorizationError, EffectError))
            for e in errors
        )
        assert _effect_rows(conn, tenant) == (1, 1)
        assert _approval_state(conn, tenant, approval_id)[0] == "CONSUMED"
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
@w1_required
def test_recovery_same_operation_reuses_consumed_approval():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        approver = _security(
            registry, tenant, f"{run_id}-approver", roles=("approval_admin",)
        )
        first_conn = _service_conn(tenant)
        try:
            approval_id, token = _create_approval(
                first_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
            first = _direct_execute(
                ctx,
                first_conn,
                security,
                eff,
                approval_id=approval_id,
                approval_token=token,
            )
        finally:
            first_conn.close()
        assert first.status == "COMMITTED"

        replay_conn = _service_conn(tenant)
        try:
            replay = _direct_execute(
                ctx,
                replay_conn,
                security,
                eff,
                approval_id=approval_id,
                approval_token=token,
            )
        finally:
            replay_conn.close()
        assert replay.effect_id == first.effect_id
        assert replay.replayed is True
        assert replay.result == first.result
        assert _effect_rows(conn, tenant) == (1, 1)
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
@w1_required
def test_unauthorized_approver_refused():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        requester = _security(registry, tenant, run_id, roles=("effect_operator",))
        ctx = _effect_ctx(conn, requester, registry, f"booking-{run_id}", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        try:
            approval_id, _token = _create_pending_approval(
                svc_conn, requester, eff, operation_id=operation_id
            )
            with pytest.raises(ApprovalError) as exc:
                ApprovalService(svc_conn).approve_request(
                    requester, approval_id, "unauthorized approver"
                )
            assert exc.value.code == "approval_forbidden"
        finally:
            svc_conn.close()
        assert _effect_rows(conn, tenant) == (0, 0)
        assert _approval_state(conn, tenant, approval_id)[0] == "PENDING"
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
@w1_required
def test_self_approval_refused():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        requester = _security(
            registry, tenant, run_id,
            roles=("approval_admin", "effect_operator"),
        )
        ctx = _effect_ctx(conn, requester, registry, f"booking-{run_id}", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        try:
            approval_id, _token = _create_pending_approval(
                svc_conn, requester, eff, operation_id=operation_id
            )
            with pytest.raises(ApprovalError) as exc:
                ApprovalService(svc_conn).approve_request(
                    requester, approval_id, "self approval attempt"
                )
            assert exc.value.code == "approval_self_denied"
        finally:
            svc_conn.close()
        assert _effect_rows(conn, tenant) == (0, 0)
        assert _approval_state(conn, tenant, approval_id)[0] == "PENDING"
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
@w1_required
def test_audit_failure_fresh_claim_fails_closed():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        approver = _security(
            registry, tenant, f"{run_id}-approver", roles=("approval_admin",)
        )
        svc_conn = _service_conn(tenant)
        try:
            approval_id, token = _create_approval(
                svc_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
            _install_audit_fail_trigger(svc_conn)
            with pytest.raises((ApprovalError, EffectAuthorizationError, EffectError)) as exc:
                _direct_execute(
                    ctx,
                    svc_conn,
                    security,
                    eff,
                    approval_id=approval_id,
                    approval_token=token,
                )
        finally:
            _drop_audit_fail_trigger(svc_conn)
            svc_conn.close()
        assert _effect_rows(conn, tenant) == (0, 0)
        state = _approval_state(conn, tenant, approval_id)
        assert state[0] == "APPROVED"
        assert state[1] is None and state[2] is None
    finally:
        _cleanup(conn, tenant, [run_id])
