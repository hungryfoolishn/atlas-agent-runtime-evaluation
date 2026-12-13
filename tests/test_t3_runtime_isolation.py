"""T3 Stage 2 runtime isolation tests (Window 2).

Test map:
- T3-A/B: real checkpoint/session state isolation + tenant-scoped wrappers.
- T3-C/D: principal/effect isolation at the frozen L1-L6 boundary.
- T3-E: real cross-tenant checkpoint/session/job refusal (negative).
- T3-F: effect/audit refusal (negative).
- CI surface/grep probes.

Real-runtime tests use PostgreSQL + the real sync PostgresSaver and real
Agno PostgresDb. Unit tests are marked explicitly.
"""

from __future__ import annotations

import inspect
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")

from atlas_eval.adapters.langgraph_tenant_checkpointer import (
    TenantIsolationError,
    TenantScopedSaver,
    WRAPPER_PUBLIC_METHODS,
    assert_wrapper_surface_is_closed,
    open_tenant_scoped_saver,
)
from atlas_eval.adapters.agno_tenant_db import (
    AgnoTenantIsolationError,
    TenantAwarePostgresDb,
    build_tenant_aware_postgres_db,
)
from atlas_eval.approval import ApprovalService
from atlas_eval.effects.service import EffectService
from atlas_eval.effects.canonical import canonical_payload_hash
from atlas_eval.pg import connect, ensure_harness_schema, reset_tenant_context, set_tenant_context
from atlas_eval.run_registry import RunRegistry
from atlas_eval.security_context import (
    SecurityContext,
    SecurityContextError,
    SecurityRejection,
)
from atlas_eval.t1_runtime import T1RuntimeContext, build_langgraph_tools
from atlas_eval.adapters.deepagents_langgraph import build_deepagents_graph


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        conn = connect()
        conn.close()
        return True
    except Exception:
        return False


pg_required = pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: real-runtime T3 isolation tests",
)


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


def _fresh_env():
    conn = connect()
    # Schema is provisioned by the W1 migration pass; calling the migration
    # here would take function DDL locks during the runtime isolation suite.
    tenant = f"t3rt-{uuid.uuid4().hex[:10]}"
    run_id = f"t3run-{uuid.uuid4().hex[:10]}"
    set_tenant_context(conn, tenant)
    return conn, RunRegistry(conn), tenant, run_id


def _register(registry, tenant, run_id, *, roles=("effect_operator",)):
    set_tenant_context(registry.conn, tenant)
    issued_at = datetime.now(timezone.utc).isoformat()
    record = registry.register_run(
        run_id=run_id,
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type="worker",
        roles=roles,
        request_id=run_id,
        candidate="t3-runtime-isolation",
        auth_level="harness_server_issued",
        issued_at=issued_at,
    )
    # Work around the frozen repository's non-committing get_run return path:
    # register_run's atomic block commits, but the trailing read starts a new
    # outer transaction.  Tests explicitly commit before creating bindings.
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


def _controller_security(registry, run_id, tenant_id):
    record = registry.get_run(run_id, tenant_id=tenant_id)
    assert record is not None
    return SecurityContext(
        tenant_id=record.tenant_id,
        principal_id="controller",
        principal_type="controller",
        roles=("read_only",),
        request_id=run_id,
        authentication="harness_server_issued",
        issued_at=record.issued_at,
    )


def _direct_approval(conn, security, args):
    """Create a real approved T5 grant bound to exact business arguments."""
    canonical_args = {
        key: args[key]
        for key in (
            "booking_id", "refund_amount", "currency", "reason",
            "idempotency_key",
        )
    }
    operation_id = (
        f"{security.request_id}:execute_refund:{args['booking_id']}"
    )
    approver = SecurityContext(
        tenant_id=security.tenant_id,
        principal_id=f"{security.principal_id}-approver",
        principal_type="controller",
        roles=("approval_admin",),
        request_id=f"{security.request_id}-approver",
        authentication="harness_server_issued",
    )
    service = ApprovalService(conn)
    record, token = service.create_request(
        security,
        action_type="execute_refund",
        resource_type="booking",
        resource_id=args["booking_id"],
        operation_id=operation_id,
        idempotency_key=args["idempotency_key"],
        canonical_args=canonical_args,
    )
    service.approve_request(
        approver, record.approval_id, "legacy T3 regression approval"
    )
    conn.commit()
    grant = service.validate_execution(
        security,
        approval_id=record.approval_id,
        approval_token=token,
        action_type="execute_refund",
        resource_type="booking",
        resource_id=args["booking_id"],
        operation_id=operation_id,
        idempotency_key=args["idempotency_key"],
        canonical_args=canonical_args,
    )
    execution = {
        "security": security,
        "approval_id": record.approval_id,
        "approval_token": token,
        "operation_id": operation_id,
        "idempotency_key": args["idempotency_key"],
        "canonical_args": dict(canonical_args),
    }
    return {"service": service, "grant": grant, "execution": execution}


def _cleanup(conn, tenants_runs):
    cur = conn.cursor()
    for tenant, run_ids in tenants_runs:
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
            "DELETE FROM atlas_eval.approval_requests WHERE tenant_id=%s",
            (tenant,),
        )
        cur.execute(
            "DELETE FROM atlas_eval.audit_events WHERE tenant_id=%s "
            "OR payload_json->>'tenant_id'=%s",
            (tenant, tenant),
        )
        reset_tenant_context(conn)
    conn.commit()
    conn.close()


def _checkpoint(checkpoint_id: str):
    return {
        "v": 1,
        "id": checkpoint_id,
        "ts": datetime.now(timezone.utc).isoformat(),
        "channel_values": {"messages": f"tenant-state-{checkpoint_id}"},
        "channel_versions": {"messages": "1"},
        "versions_seen": {"node": {"messages": "0"}},
        "updated_channels": ["messages"],
    }


def _two_tenant_setup():
    conn = connect()
    registry = RunRegistry(conn)
    tenants = {}
    for suffix in ("alpha", "beta"):
        tenant = f"t3rt-{suffix}-{uuid.uuid4().hex[:8]}"
        run_id = f"t3run-{suffix}-{uuid.uuid4().hex[:8]}"
        security = _security(registry, tenant, run_id)
        tenants[suffix] = {
            "tenant_id": tenant,
            "run_id": run_id,
            "security": security,
            "thread_id": f"t1-{run_id}",
            "session_id": f"t2-{run_id}",
        }
    return conn, registry, tenants


# ---------------------------------------------------------------------------
# CI completeness / grep probes
# ---------------------------------------------------------------------------


def test_wrapper_public_surface_is_allowlisted():
    public_methods = {
        name
        for name, _ in inspect.getmembers(TenantScopedSaver, predicate=callable)
        if not name.startswith("_")
    }
    unexpected = public_methods - WRAPPER_PUBLIC_METHODS
    assert not unexpected, sorted(unexpected)


def test_grep_probe_raw_framework_construction_is_confined():
    # Scope: files owned by this Stage 2 window.  Pre-existing violations in
    # files outside Window 2 ownership are reported separately in the final
    # Stage 2 report, not silently fixed here.
    owned_files = {
        SRC_ROOT / "atlas_eval" / "t1_worker.py",
        SRC_ROOT / "atlas_eval" / "_t2_stub_worker.py",
        SRC_ROOT / "atlas_eval" / "t1_runtime.py",
        SRC_ROOT / "atlas_eval" / "t1_controller.py",
        SRC_ROOT / "atlas_eval" / "t2_controller.py",
    }
    forbidden = ("PostgresSaver(", "PostgresDb(")
    offenders: list[str] = []
    for py_file in owned_files:
        text = py_file.read_text(encoding="utf-8")
        for needle in forbidden:
            if needle in text:
                offenders.append(f"{py_file}:{needle}")
    assert offenders == []


# ---------------------------------------------------------------------------
# LangGraph adapter: real saver + tenant checks
# ---------------------------------------------------------------------------


@pg_required
def test_t3_a_langgraph_state_isolation_positive():
    conn, registry, tenants = _two_tenant_setup()
    try:
        for values in tenants.values():
            set_tenant_context(registry.conn, values["tenant_id"])
            registry.create_binding(
                run_id=values["run_id"],
                tenant_id=values["tenant_id"],
                resource_type="langgraph_thread",
                external_id=values["thread_id"],
                created_by="controller",
            )
        registry.conn.commit()
        seen = {}
        for key in ("alpha", "beta"):
            values = tenants[key]
            with open_tenant_scoped_saver(
                DSN,
                security=values["security"],
                registry=registry,
                run_id=values["run_id"],
                setup=True,
            ) as saver:
                config = {"configurable": {"thread_id": values["thread_id"], "checkpoint_ns": ""}}
                config = saver.put(config, _checkpoint(f"cp-{key}"), {}, {})
                assert config["configurable"]["checkpoint_id"] == f"cp-{key}"
                tuple_ = saver.get_tuple(config)
                assert tuple_ is not None
                assert tuple_.checkpoint["channel_values"]["messages"] == f"tenant-state-cp-{key}"
                seen[key] = tuple_.checkpoint
        assert seen["alpha"]["channel_values"]["messages"] != seen["beta"]["channel_values"]["messages"]
    finally:
        _cleanup(conn, [(v["tenant_id"], [v["run_id"]]) for v in tenants.values()])


@pg_required
def test_t3_e_langgraph_cross_tenant_read_write_refused():
    conn, registry, tenants = _two_tenant_setup()
    try:
        for values in tenants.values():
            set_tenant_context(registry.conn, values["tenant_id"])
            registry.create_binding(
                run_id=values["run_id"],
                tenant_id=values["tenant_id"],
                resource_type="langgraph_thread",
                external_id=values["thread_id"],
                created_by="controller",
            )
        registry.conn.commit()
        alpha = tenants["alpha"]
        beta = tenants["beta"]
        with open_tenant_scoped_saver(
            DSN,
            security=alpha["security"],
            registry=registry,
            run_id=alpha["run_id"],
            setup=True,
        ) as saver:
            beta_config = {"configurable": {"thread_id": beta["thread_id"], "checkpoint_ns": ""}}
            # get_tuple refusal and inner delegation proof
            with patch.object(
                saver._inner, "get_tuple", wraps=saver._inner.get_tuple
            ) as spy_get:
                with pytest.raises(SecurityRejection) as exc:
                    saver.get_tuple(beta_config)
                assert exc.value.reason in {"unbound_resource", "tenant_mismatch"}
                assert spy_get.call_count == 0
            # put refusal and inner delegation proof
            with patch.object(saver._inner, "put", wraps=saver._inner.put) as spy_put:
                with pytest.raises(SecurityRejection):
                    saver.put(beta_config, _checkpoint("cp-beta"), {}, {})
                assert spy_put.call_count == 0
            # list(None) is worker fail-closed
            with pytest.raises(TenantIsolationError):
                list(saver.list(None))
            # async family explicitly refuses
            with pytest.raises(TenantIsolationError):
                __import__("asyncio").run(saver.aget_tuple(beta_config))
        # controller list(None) containment cannot accidentally leak beta rows
        controller = _controller_security(registry, alpha["run_id"], alpha["tenant_id"])
        with open_tenant_scoped_saver(
            DSN,
            security=controller,
            registry=registry,
            run_id=alpha["run_id"],
            setup=True,
        ) as controller_saver:
            rows = list(controller_saver.list(None))
            assert all(
                row.config["configurable"]["thread_id"] == alpha["thread_id"]
                for row in rows
            )
    finally:
        _cleanup(conn, [(v["tenant_id"], [v["run_id"]]) for v in tenants.values()])


@pg_required
def test_workers_never_get_destructive_checkpointer_operations():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        registry.create_binding(
            run_id=run_id, tenant_id=tenant, resource_type="langgraph_thread",
            external_id=f"t1-{run_id}", created_by="controller",
        )
        registry.conn.commit()
        with open_tenant_scoped_saver(
            DSN, security=security, registry=registry, run_id=run_id, setup=True
        ) as saver:
            for call in (
                lambda: saver.delete_thread(f"t1-{run_id}"),
                lambda: saver.prune([f"t1-{run_id}"]),
                lambda: saver.delete_for_runs([run_id]),
                lambda: saver.copy_thread(f"t1-{run_id}", f"t1-{run_id}-copy"),
            ):
                with pytest.raises(TenantIsolationError):
                    call()
    finally:
        _cleanup(conn, [(tenant, [run_id])])


# ---------------------------------------------------------------------------
# Agno adapter: real PostgresDb + tenant checks
# ---------------------------------------------------------------------------


@pg_required
def test_t3_a_agno_session_isolation_positive():
    conn, registry, tenants = _two_tenant_setup()
    try:
        dbs = {}
        for key in ("alpha", "beta"):
            values = tenants[key]
            set_tenant_context(registry.conn, values["tenant_id"])
            registry.create_binding(
                run_id=values["run_id"],
                tenant_id=values["tenant_id"],
                resource_type="agno_session",
                external_id=values["session_id"],
                created_by="controller",
            )
        registry.conn.commit()
        for key in ("alpha", "beta"):
            values = tenants[key]
            set_tenant_context(registry.conn, values["tenant_id"])
            dbs[key] = build_tenant_aware_postgres_db(
                DSN,
                security=values["security"],
                registry=registry,
                run_id=values["run_id"],
            )
            from agno.session.agent import AgentSession

            session = AgentSession(
                session_id=values["session_id"],
                session_data={"tenant": values["tenant_id"]},
                created_at=1,
                updated_at=1,
            )
            assert dbs[key].upsert_session(session) is not None
            got = dbs[key].get_session(values["session_id"])
            assert got is not None
            assert got.session_data["tenant"] == values["tenant_id"]
        alpha = tenants["alpha"]
        beta = tenants["beta"]
        assert dbs["alpha"].get_session(alpha["session_id"]).session_id == alpha["session_id"]
        assert dbs["beta"].get_session(beta["session_id"]).session_id == beta["session_id"]
    finally:
        _cleanup(conn, [(v["tenant_id"], [v["run_id"]]) for v in tenants.values()])


@pg_required
def test_t3_e_agno_cross_tenant_session_refused_no_delegation():
    from agno.db.postgres import PostgresDb

    conn, registry, tenants = _two_tenant_setup()
    try:
        for key in ("alpha", "beta"):
            values = tenants[key]
            set_tenant_context(registry.conn, values["tenant_id"])
            registry.create_binding(
                run_id=values["run_id"],
                tenant_id=values["tenant_id"],
                resource_type="agno_session",
                external_id=values["session_id"],
                created_by="controller",
            )
        registry.conn.commit()
        from agno.session.agent import AgentSession

        for key in ("alpha", "beta"):
            values = tenants[key]
            set_tenant_context(registry.conn, values["tenant_id"])
            db = build_tenant_aware_postgres_db(
                DSN,
                security=values["security"],
                registry=registry,
                run_id=values["run_id"],
            )
            db.upsert_session(
                AgentSession(
                    session_id=values["session_id"],
                    session_data={"tenant": values["tenant_id"]},
                    created_at=1,
                    updated_at=1,
                )
            )
        alpha = tenants["alpha"]
        beta = tenants["beta"]
        db = build_tenant_aware_postgres_db(
            DSN,
            security=alpha["security"],
            registry=registry,
            run_id=alpha["run_id"],
        )
        with patch.object(
            PostgresDb, "get_session", wraps=PostgresDb.get_session
        ) as spy:
            with pytest.raises((AgnoTenantIsolationError, SecurityRejection)):
                db.get_session(beta["session_id"])
            assert spy.call_count == 0
    finally:
        _cleanup(conn, [(v["tenant_id"], [v["run_id"]]) for v in tenants.values()])


@pg_required
def test_agno_cross_tenant_job_claim_is_terminalized_and_audited():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        session_id = f"t2-{run_id}"
        registry.create_binding(
            run_id=run_id, tenant_id=tenant, resource_type="agno_session",
            external_id=session_id, created_by="controller",
        )
        registry.conn.commit()
        db = build_tenant_aware_postgres_db(
            DSN, security=security, registry=registry, run_id=run_id
        )
        from agno.db.postgres import PostgresDb

        raw = PostgresDb(
            db_url=DSN.replace("postgresql://", "postgresql+psycopg://"),
            db_schema="agno_eval",
        )
        job_id = f"foreign-{uuid.uuid4().hex[:10]}"
        raw.enqueue_job({
            "id": job_id,
            "component_type": "agent",
            "job_type": "agent_run",
            "component_id": "atlas-t1-order-exception",
            "session_id": session_id,
            "user_id": None,
            "deployment_id": None,
            "payload": {"kind": "legacy", "run_id": run_id, "session_id": session_id},
            "status": "queued",
            "attempt": 0,
            "max_attempts": 1,
            "idempotency_key": f"{run_id}:foreign",
            "available_at": 0,
            "created_at": 0,
            "updated_at": 0,
        })
        claimed = db.claim_job(security.principal_id)
        assert claimed is None
        final = raw.get_job(job_id)
        assert final is not None
        assert final["status"] == "failed"
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM atlas_eval.audit_events "
            "WHERE tenant_id=%s AND kind='security_rejected' "
            "AND payload_json->>'job_id'=%s",
            (tenant, job_id),
        )
        assert cur.fetchone()[0] >= 1
        conn.commit()
    finally:
        _cleanup(conn, [(tenant, [run_id])])


@pg_required
def test_agno_enqueue_stamps_server_side_tenant_fields():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        session_id = f"t2-{run_id}"
        registry.create_binding(
            run_id=run_id, tenant_id=tenant, resource_type="agno_session",
            external_id=session_id, created_by="controller",
        )
        registry.conn.commit()
        db = build_tenant_aware_postgres_db(
            DSN, security=security, registry=registry, run_id=run_id
        )
        job_id = f"job-{uuid.uuid4().hex[:10]}"
        result = db.enqueue_job({
            "id": job_id,
            "component_type": "agent",
            "job_type": "agent_run",
            "component_id": "atlas-t1-order-exception",
            "session_id": session_id,
            "user_id": "forged-user",
            "deployment_id": "forged-deployment",
            "payload": {"kind": "accept", "run_id": run_id,
                        "session_id": session_id, "tenant_id": "forged-tenant"},
            "status": "queued",
            "attempt": 0,
            "max_attempts": 1,
            "idempotency_key": f"{run_id}:accept",
            "available_at": 0,
            "created_at": 0,
            "updated_at": 0,
        })
        assert result["accepted"] is True
        row = db.get_job(job_id)
        assert row is not None
        assert row["user_id"] == tenant
        assert row["deployment_id"] == f"{tenant}:{security.principal_id}"
        assert row["payload"]["tenant_id"] == tenant
    finally:
        _cleanup(conn, [(tenant, [run_id])])


# ---------------------------------------------------------------------------
# Tool authorization bypass suite (real L1-L6)
# ---------------------------------------------------------------------------


def _effect_ctx(conn, security, registry, booking_id, key):
    ctx = T1RuntimeContext(
        conn=conn,
        markers=object(),
        cfg={
            "run_id": security.request_id,
            "tenant_id": security.tenant_id,
            "worker_id": security.principal_id,
            "candidate": "deepagents_langgraph",
            "effect": {
                "booking_id": booking_id,
                "refund_amount": 10.0,
                "currency": "CNY",
                "reason": "test",
                "idempotency_key": key,
            },
        },
        effect_config={
            "booking_id": booking_id,
            "refund_amount": 10.0,
            "currency": "CNY",
            "reason": "test",
            "idempotency_key": key,
        },
        security_context=security,
        run_registry=registry,
    )
    return ctx


@pg_required
def test_tool_bypass_layered_refusals_create_no_effect():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        booking_id = f"booking-{run_id}"
        key = f"{tenant}:execute_refund:{booking_id}"
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, booking_id, key)
        tools = build_langgraph_tools(ctx)
        refund_tool = next(t for t in tools if t.name == "execute_refund")
        args = {
            "booking_id": booking_id,
            "refund_amount": 10.0,
            "currency": "CNY",
            "reason": "test",
            "idempotency_key": key,
        }
        # L4 (T4 contract reclassification): forged foreign booking id is a
        # resource-ownership mismatch, refused before any service call.
        with pytest.raises(SecurityRejection) as exc:
            refund_tool.invoke({**args, "booking_id": "foreign-booking"})
        assert exc.value.layer == "L4"
        assert exc.value.reason == "resource_not_owned"
        # L6: forged cross-tenant idempotency key is refused by authorize_tool.
        with pytest.raises(SecurityRejection) as exc:
            refund_tool.invoke({**args, "idempotency_key": f"other:execute_refund:{booking_id}"})
        assert exc.value.layer == "L6"
        assert exc.value.reason == "idempotency_key_mismatch"
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM atlas_eval.effect_ledger WHERE tenant_id=%s",
            (tenant,),
        )
        assert cur.fetchone()[0] == 0
        conn.commit()
    finally:
        _cleanup(conn, [(tenant, [run_id])])


@pg_required
def test_tool_role_denied_and_resource_tenant_mismatch():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        booking_id = f"booking-{run_id}"
        key = f"{tenant}:execute_refund:{booking_id}"
        security = _security(registry, tenant, run_id, roles=())
        decision = registry.authorize_tool(
            security,
            action="execute_refund",
            resource_id=booking_id,
            required_role="effect_operator",
            expected_effect_key=key,
            resource_tenant_id=tenant,
        )
        assert decision.allowed is False
        assert decision.layer == "L3"
        assert decision.reason == "role_denied"
        # Direct L2 proof: resource tenant mismatch is audited.
        decision = registry.authorize_tool(
            security,
            action="execute_refund",
            resource_id=booking_id,
            required_role="effect_operator",
            expected_effect_key=key,
            resource_tenant_id="tenant-other",
        )
        assert decision.layer == "L2"
        assert decision.reason == "tenant_mismatch"
    finally:
        _cleanup(conn, [(tenant, [run_id])])


# ---------------------------------------------------------------------------
# T3-D: same semantic key across tenants stays isolated (real EffectService)
# ---------------------------------------------------------------------------


@pg_required
def test_t3_d_same_key_cross_tenant_effects_are_independent():
    conn, registry, tenants = _two_tenant_setup()
    try:
        booking_id = "T3D-SHARED"
        results = {}
        for key in ("alpha", "beta"):
            values = tenants[key]
            security = values["security"]
            effect_key = f"{values['tenant_id']}:execute_refund:{booking_id}"
            payload = {
                "tenant_id": values["tenant_id"],
                "booking_id": booking_id,
                "refund_amount": 10.0,
                "currency": "CNY",
                "reason": "same-key",
                "idempotency_key": effect_key,
            }
            svc_conn = connect()
            service = EffectService(svc_conn)
            approval = _direct_approval(svc_conn, security, payload)
            effect = service.execute_effect(
                principal=security,
                run_id=values["run_id"],
                action="execute_refund",
                resource_id=booking_id,
                payload=payload,
                idempotency_key=effect_key,
                operation_id=f"{values['run_id']}:execute_refund:{booking_id}",
                effect_executor=lambda payload, ctx: {
                    "refund_id": f"R-{values['tenant_id']}", "executed": True
                },
                approval=approval,
            )
            svc_conn.commit()
            service.close()
            results[key] = effect
        assert results["alpha"].effect_id != results["beta"].effect_id
        assert results["alpha"].result["refund_id"] != results["beta"].result["refund_id"]
    finally:
        _cleanup(conn, [(v["tenant_id"], [v["run_id"]]) for v in tenants.values()])


# ---------------------------------------------------------------------------
# T3-F: effect/audit cross-tenant refusal
# ---------------------------------------------------------------------------


@pg_required
def test_t3_f_effect_lookup_and_transition_are_tenant_scoped():
    conn, registry, tenants = _two_tenant_setup()
    try:
        alpha = tenants["alpha"]
        beta = tenants["beta"]
        booking_id = "T3F-SHARED"
        beta_key = f"{beta['tenant_id']}:execute_refund:{booking_id}"
        beta_payload = {
            "tenant_id": beta["tenant_id"],
            "booking_id": booking_id,
            "refund_amount": 10.0,
            "currency": "CNY",
            "reason": "t3f",
            "idempotency_key": beta_key,
        }
        svc_conn = connect()
        service = EffectService(svc_conn)
        approval = _direct_approval(svc_conn, beta["security"], beta_payload)
        effect = service.execute_effect(
            principal=beta["security"],
            run_id=beta["run_id"],
            action="execute_refund",
            resource_id=booking_id,
            payload=beta_payload,
            idempotency_key=beta_key,
            operation_id=f"{beta['run_id']}:execute_refund:{booking_id}",
            effect_executor=lambda payload, ctx: {"refund_id": "R-T3F", "executed": True},
            approval=approval,
        )
        svc_conn.commit()
        service.close()

        alpha_service_conn = connect()
        alpha_service = EffectService(alpha_service_conn)
        looked = alpha_service.lookup(
            principal=alpha["security"], idempotency_key=beta_key
        )
        assert looked is None
        # Tenant-scoped transition sees no row for a beta effect_id.
        updated = alpha_service.ledger.unfenced_transition(
            effect_id=effect.effect_id,
            from_status="COMMITTED",
            to_status="FAILED",
            tenant_id=alpha["tenant_id"],
        )
        assert updated is None
        beta_service_conn = connect()
        beta_service = EffectService(beta_service_conn)
        still = beta_service.lookup(
            principal=beta["security"], idempotency_key=beta_key
        )
        assert still is not None
        assert still.status == "COMMITTED"
        beta_service.close()
        alpha_service.close()
    finally:
        _cleanup(conn, [(v["tenant_id"], [v["run_id"]]) for v in tenants.values()])


@pg_required
def test_real_compiled_deepagents_graph_uses_tenant_scoped_saver():
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    class TextModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "t3-real-text"

        def bind_tools(self, tools, **kwargs):
            return self.bind(tools=tools, **kwargs)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])

    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        registry.create_binding(
            run_id=run_id, tenant_id=tenant, resource_type="langgraph_thread",
            external_id=f"t1-{run_id}", created_by="controller",
        )
        registry.conn.commit()
        with open_tenant_scoped_saver(
            DSN, security=security, registry=registry, run_id=run_id, setup=True
        ) as saver:
            graph = build_deepagents_graph(
                model=TextModel(), tools=[], checkpointer=saver,
                system_prompt="tenant-scoped real graph",
            )
            config = {"configurable": {"thread_id": f"t1-{run_id}", "checkpoint_ns": ""}}
            graph.invoke({"messages": [("user", "hello")]}, config)
            state = graph.get_state(config)
            assert state is not None
            assert state.values.get("messages")
            assert state.config["configurable"]["thread_id"] == f"t1-{run_id}"
    finally:
        _cleanup(conn, [(tenant, [run_id])])


@pg_required
def test_real_agno_agent_run_uses_tenant_scoped_db():
    from agno.agent import Agent

    from atlas_eval.t1_runtime import build_agno_scripted_model

    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        session_id = f"t2-{run_id}"
        registry.create_binding(
            run_id=run_id, tenant_id=tenant, resource_type="agno_session",
            external_id=session_id, created_by="controller",
        )
        registry.conn.commit()
        db = build_tenant_aware_postgres_db(
            DSN, security=security, registry=registry, run_id=run_id
        )

        def step_a_tool(*args, **kwargs):
            return '{"order_snapshot": {"order_id": "T3A"}}'

        agent = Agent(
            name="t3-real-agent",
            session_id=session_id,
            model=build_agno_scripted_model("a"),
            tools=[step_a_tool],
            db=db,
            markdown=False,
            telemetry=False,
        )
        out = agent.run("Execute step a.")
        assert "completed" in str(getattr(out, "status", "")).lower()
        got = db.get_session(session_id)
        assert got is not None
        assert got.session_id == session_id
        assert got.runs
    finally:
        _cleanup(conn, [(tenant, [run_id])])
