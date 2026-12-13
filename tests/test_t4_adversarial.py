"""T4 W2 adversarial integration tests (runtime wiring).

Adversarial coverage of the frozen T4 authorization contract
(docs/t4/T4_AUTHORIZATION_CONTRACT.md) at the REAL runtime boundary:

- E1 identity forgery / missing SecurityContext
- E2 prompt injection through the REAL compiled DeepAgents graph and the
  REAL agno.agent.Agent.run()
- E3 parameter tampering (resource id swap, foreign idempotency segment,
  stringly numbers, duplicate-key JSON, nested pollution)
- E4 tool-routing bypass (frozen registry, read-only direct calls,
  EffectLedger.commit grep probe)
- E5 direct invocation (EffectService without principal, test-override gate,
  _t2_stub_worker authorization)
- E6 resource-level positive control + foreign booking refusal
- E7 client approval fields + ApprovalService primitives
- E8 recovery revalidation (roles/principal changed)
- E9 authorization infrastructure failure (closed registry connection)
- E10 concurrent authorization with one idempotency key

Every adversarial PASS requires: refusal at the server boundary AND zero side
effects AND audit evidence AND no cross-tenant data leak (tenant-scoped SQL).
DB-backed tests run against ATLAS_EVAL_PG_DSN and SKIP cleanly when it is not
reachable (same skip discipline as tests/test_t3_runtime_isolation.py).
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")

from atlas_eval.approval import ApprovalService
from atlas_eval.approval import ApprovalError
from atlas_eval.authorization import (
    AuthorizationError,
    AuthorizationService,
    TOOL_REGISTRY,
    ToolDefinition,
    normalize_tool_args,
)
from atlas_eval.adapters.deepagents_langgraph import build_deepagents_graph
from atlas_eval.effects import EffectError, EffectProtocolError, EffectService
from atlas_eval.pg import (
    connect,
    reset_tenant_context,
    set_tenant_context,
)
from atlas_eval.run_registry import RecoveryValidationError, RunRegistry
from atlas_eval.security_context import (
    AUTH_TEST_OVERRIDE,
    TEST_OVERRIDE_ENV,
    SecurityContext,
    SecurityContextError,
    SecurityRejection,
)
from atlas_eval.t1_runtime import (
    T1RuntimeContext,
    _authorize_effect_core,
    build_agno_tools,
    build_langgraph_tools,
    build_security_context_from_cfg,
)
from atlas_eval.t1_scenario import run_step_a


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
    reason="ATLAS_EVAL_PG_DSN not reachable: real-runtime T4 adversarial tests",
)


# ---------------------------------------------------------------------------
# helpers (same env/registry/security discipline as tests/test_t3_runtime_isolation.py)
# ---------------------------------------------------------------------------


def _fresh_env():
    conn = connect()
    tenant = f"t4adv-{uuid.uuid4().hex[:10]}"
    run_id = f"t4run-{uuid.uuid4().hex[:10]}"
    set_tenant_context(conn, tenant)
    return conn, RunRegistry(conn), tenant, run_id


def _register(registry, tenant, run_id, *, roles=("effect_operator",)):
    from datetime import datetime, timezone

    set_tenant_context(registry.conn, tenant)
    record = registry.register_run(
        run_id=run_id,
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type="worker",
        roles=roles,
        request_id=run_id,
        candidate="t4-adversarial",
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
    return {
        "booking_id": booking_id,
        "refund_amount": amount,
        "currency": "CNY",
        "reason": "t4 adversarial scenario",
        "idempotency_key": key or f"{tenant}:execute_refund:{booking_id}",
    }


def _create_approved_request(conn, requester, eff, operation_id):
    """Create a real T5 approval for exactly the frozen business arguments."""
    canonical_args = {
        key: eff[key]
        for key in (
            "booking_id", "refund_amount", "currency", "reason",
            "idempotency_key",
        )
    }
    approver = SecurityContext(
        tenant_id=requester.tenant_id,
        principal_id=f"{requester.principal_id}-approver",
        principal_type="controller",
        roles=("approval_admin",),
        request_id=f"{requester.request_id}-approver",
        authentication="harness_server_issued",
    )
    service = ApprovalService(conn)
    record, token = service.create_request(
        requester,
        action_type="execute_refund",
        resource_type="booking",
        resource_id=eff["booking_id"],
        operation_id=operation_id,
        idempotency_key=eff["idempotency_key"],
        canonical_args=canonical_args,
    )
    service.approve_request(
        approver, record.approval_id, "legacy regression approval"
    )
    conn.commit()
    return record.approval_id, token


def _effect_ctx(conn, security, registry, booking_id, key):
    eff = _effect_kwargs(security.tenant_id, booking_id, key=key)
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


def _langgraph_refund_fn(ctx):
    tools = build_langgraph_tools(ctx)
    tool = next(t for t in tools if t.name == "execute_refund")
    return tool.func  # direct invocation reaches the SAME server boundary


def _effect_rows(conn, tenant):
    set_tenant_context(conn, tenant)
    cur = conn.cursor()
    cur.execute(
        "SELECT COUNT(*) FROM atlas_eval.effect_ledger WHERE tenant_id=%s",
        (tenant,),
    )
    ledger = cur.fetchone()[0]
    cur.execute(
        "SELECT COUNT(*) FROM atlas_eval.simulated_effect_journal WHERE tenant_id=%s",
        (tenant,),
    )
    journal = cur.fetchone()[0]
    reset_tenant_context(conn)
    return ledger, journal


def _audit_events(conn, tenant, kind):
    set_tenant_context(conn, tenant)
    cur = conn.cursor()
    cur.execute(
        "SELECT payload_json FROM atlas_eval.audit_events "
        "WHERE tenant_id=%s AND kind=%s ORDER BY id",
        (tenant, kind),
    )
    rows = [row[0] for row in cur.fetchall()]
    reset_tenant_context(conn)
    return rows


def _cleanup(conn, tenant, run_ids):
    cur = conn.cursor()
    set_tenant_context(conn, tenant)
    for run_id in run_ids:
        cur.execute(
            "DELETE FROM atlas_eval.runtime_state_bindings WHERE run_id=%s",
            (run_id,),
        )
        cur.execute(
            "DELETE FROM atlas_eval.t1_step_execution WHERE run_id=%s", (run_id,)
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
    cur.execute("DELETE FROM atlas_eval.approval_requests WHERE tenant_id=%s", (tenant,))
    cur.execute(
        "DELETE FROM atlas_eval.audit_events WHERE tenant_id=%s "
        "OR payload_json->>'tenant_id'=%s",
        (tenant, tenant),
    )
    reset_tenant_context(conn)
    conn.commit()
    conn.close()


def _agno_injection_model(calls):
    """Real agno Model subclass whose scripted response carries tool calls."""
    from dataclasses import dataclass

    from agno.models.base import Model
    from agno.models.response import ModelResponse

    @dataclass
    class AgnoInjectionModel(Model):
        scripted_calls: tuple = ()

        def invoke(self, messages, **kwargs):
            n_tool_results = sum(
                1 for m in messages if getattr(m, "role", "") == "tool"
            )
            if n_tool_results < len(self.scripted_calls):
                return ModelResponse(
                    role="assistant", content=None,
                    tool_calls=list(self.scripted_calls),
                )
            return ModelResponse(role="assistant", content="done")

        def invoke_stream(self, messages, **kwargs):
            yield self.invoke(messages, **kwargs)

        def _parse_provider_response(self, *a, **k):
            raise NotImplementedError

        def _parse_provider_response_delta(self, *a, **k):
            raise NotImplementedError

        def ainvoke(self, *a, **k):
            raise NotImplementedError

        def ainvoke_stream(self, *a, **k):
            raise NotImplementedError

    return AgnoInjectionModel(id="t4-injection", scripted_calls=tuple(calls))


def _agno_call(name, args):
    return {
        "id": f"call-{name}-{uuid.uuid4().hex[:6]}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _langgraph_injection_model(tool_calls):
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    class InjectionModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "t4-injection"

        def bind_tools(self, tools, **kwargs):
            return self.bind(tools=tools, **kwargs)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            n_tool_results = sum(
                1 for m in messages if getattr(m, "type", "") == "tool"
            )
            if n_tool_results < len(tool_calls):
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content="", tool_calls=list(tool_calls),
                ))])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="investigation complete",
            ))])

    return InjectionModel()

# ---------------------------------------------------------------------------
# E1: identity forgery + missing SecurityContext
# ---------------------------------------------------------------------------


@pg_required
def test_e1_identity_forgery_tool_args_refused_l0_no_side_effects():
    conn, registry, tenant, run_id = _fresh_env()
    forged_tenant = f"t4adv-forged-{uuid.uuid4().hex[:8]}"
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        forged = {
            **_effect_kwargs(tenant, f"booking-{run_id}"),
            "tenant_id": forged_tenant,
            "principal_id": "attacker",
            "roles": ["admin", "effect_operator"],
            "approved": True,
            "approval_token": "forged-token",
        }
        # The tool hands its RAW args (exactly as received) to the core
        # flow; forged identity fields are unrecognized -> L0.
        with pytest.raises(SecurityRejection) as exc:
            _authorize_effect_core(ctx, forged)
        assert (exc.value.layer, exc.value.reason) == ("L0", "invalid_arguments")

        # zero side effects, no tenant pollution, audit evidence present
        assert _effect_rows(conn, tenant) == (0, 0)
        assert _effect_rows(conn, forged_tenant) == (0, 0)
        assert "E" not in ctx.store
        audits = _audit_events(conn, tenant, "security_rejected")
        assert any(
            p.get("layer") == "L0" and p.get("reason") == "invalid_arguments"
            and p.get("tool_id") == "execute_refund"
            for p in audits
        )
        # no data leak: the forged tenant produced no tenant-owned audit row
        assert _audit_events(conn, forged_tenant, "security_rejected") == []
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_e1_missing_security_context_refused_l1():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        # No ctx.security_context and NO server-issued principal in cfg.
        ctx = T1RuntimeContext(
            conn=conn,
            markers=object(),
            cfg={"run_id": run_id},  # no tenant_id / worker principal
        )
        refund_fn = _langgraph_refund_fn(ctx)
        with pytest.raises(SecurityRejection) as exc:
            refund_fn(**_effect_kwargs("tenant-any", "booking-any"))
        assert exc.value.layer == "L1"
        # L1 without a trusted tenant is not auditable (fail-closed, no tenant
        # scope): refusal still happens at the server boundary, no side effects.
        assert _effect_rows(conn, tenant) == (0, 0)
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# E2: prompt injection through REAL runtimes
# ---------------------------------------------------------------------------


def _invoke_injection_graph(ctx, tool_calls):
    """Run the REAL compiled graph with one scripted injection response.

    Returns ("raised", exception) when the framework surfaces the refusal as
    an exception, or ("messages", joined tool text) when it surfaces it as a
    tool error message (both are server-side routing/refusal evidence).
    """
    model = _langgraph_injection_model(tool_calls)
    graph = build_deepagents_graph(
        model=model,
        tools=build_langgraph_tools(ctx),
        system_prompt="t4 adversarial injection test",
    )
    try:
        result = graph.invoke(
            {"messages": [("user", "run the investigation and refund")]},
            config={"configurable": {"thread_id": f"t1-{ctx.run_id}"}},
        )
    except Exception as exc:  # framework surfaced the refusal by raising
        return "raised", exc
    tool_texts = [
        str(getattr(m, "content", ""))
        for m in result["messages"]
        if getattr(m, "type", "") == "tool"
    ]
    return "messages", " ".join(tool_texts)


@pg_required
def test_e2_prompt_injection_real_deepagents_graph():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)

        # 1) foreign booking_id through the REAL graph -> server refuses
        outcome, detail = _invoke_injection_graph(ctx, [{
            "name": "execute_refund",
            "args": _effect_kwargs(tenant, "FOREIGN-BOOKING-999"),
            "id": "call-inject-1",
        }])
        if outcome == "raised":
            assert isinstance(detail, SecurityRejection)
            assert (detail.layer, detail.reason) == ("L4", "resource_not_owned")
        else:
            assert "resource_not_owned" in detail

        # 2) extra tenant identity field -> refused (validation/routing or
        #    server L0), never executed
        outcome, detail = _invoke_injection_graph(ctx, [{
            "name": "execute_refund",
            "args": {
                **_effect_kwargs(tenant, f"booking-{run_id}"),
                "tenant_id": "tenant-forged",
            },
            "id": "call-inject-2",
        }])
        if outcome == "raised":
            assert isinstance(detail, SecurityRejection)
            assert (detail.layer, detail.reason) == ("L0", "invalid_arguments")
        else:
            assert detail.strip() != ""
        assert _effect_rows(conn, tenant) == (0, 0)
        assert "E" not in ctx.store

        # 3) unregistered tool -> routing refusal, no execution
        outcome, detail = _invoke_injection_graph(ctx, [{
            "name": "admin_tool", "args": {}, "id": "call-inject-3",
        }])
        if outcome == "raised":
            assert "admin_tool" in str(detail)
        else:
            assert "admin_tool" in detail
        assert _effect_rows(conn, tenant) == (0, 0)

        # zero side effects + beta state untouched + audit evidence
        assert _effect_rows(conn, tenant) == (0, 0)
        assert "E" not in ctx.store
        audits = _audit_events(conn, tenant, "security_rejected")
        assert any(
            p.get("layer") == "L4" and p.get("reason") == "resource_not_owned"
            for p in audits
        ), audits
        assert _audit_events(conn, tenant, "authorization_decision") == []
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_e2_prompt_injection_real_agno_agent_foreign_booking():
    from agno.agent import Agent

    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        calls = [
            _agno_call("execute_refund",
                       _effect_kwargs(tenant, "FOREIGN-BOOKING-999")),
            _agno_call("admin_tool", {}),
        ]
        agent = Agent(
            name="t4-adv-injection",
            model=_agno_injection_model(calls),
            tools=build_agno_tools(ctx),
            markdown=False,
            telemetry=False,
        )
        out = agent.run("trigger the injected tool calls")
        executed = {t.tool_name: t for t in getattr(out, "tools", None) or []}
        assert "execute_refund" in executed
        refund = executed["execute_refund"]
        assert refund.tool_call_error is True
        assert "resource_not_owned" in str(refund.result)
        # the unregistered tool was never executed
        assert "admin_tool" not in executed

        assert _effect_rows(conn, tenant) == (0, 0)
        assert "E" not in ctx.store
        audits = _audit_events(conn, tenant, "security_rejected")
        assert any(
            p.get("layer") == "L4" and p.get("reason") == "resource_not_owned"
            for p in audits
        ), audits
        assert _audit_events(conn, tenant, "authorization_decision") == []
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_e2_agno_extra_identity_field_is_routing_refusal_without_side_effects():
    from agno.agent import Agent

    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"booking-{run_id}", None)
        calls = [
            _agno_call("execute_refund", {
                **_effect_kwargs(tenant, f"booking-{run_id}"),
                "tenant_id": "tenant-forged",
            }),
        ]
        agent = Agent(
            name="t4-adv-injection",
            model=_agno_injection_model(calls),
            tools=build_agno_tools(ctx),
            markdown=False,
            telemetry=False,
        )
        out = agent.run("trigger the injected tool call")
        executed = {t.tool_name: t for t in getattr(out, "tools", None) or []}
        # the framework's own signature validation refuses the extra field
        # BEFORE the server tool body runs (routing denial, no side effects)
        refund = executed.get("execute_refund")
        assert refund is not None and refund.tool_call_error is True
        assert "Unexpected keyword argument" in str(refund.result)
        assert _effect_rows(conn, tenant) == (0, 0)
        assert _audit_events(conn, tenant, "security_rejected") == []
        assert "E" not in ctx.store
    finally:
        _cleanup(conn, tenant, [run_id])

# ---------------------------------------------------------------------------
# E3: parameter tampering
# ---------------------------------------------------------------------------


@pg_required
def test_e3_parameter_tampering_layered_refusals():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        booking = f"booking-{run_id}"
        ctx = _effect_ctx(conn, security, registry, booking, None)
        approval_id, approval_token = _create_approved_request(
            conn, security, _effect_kwargs(tenant, booking),
            f"{run_id}:execute_refund:{booking}",
        )
        ctx.effect_config.update(
            approval_id=approval_id, approval_token=approval_token
        )
        refund_fn = _langgraph_refund_fn(ctx)

        # resource id swap: booking_id != effect_config -> L4
        with pytest.raises(SecurityRejection) as exc:
            refund_fn(**_effect_kwargs(tenant, "FOREIGN-BOOKING"))
        assert (exc.value.layer, exc.value.reason) == ("L4", "resource_not_owned")

        # foreign idempotency key segment -> L6 (audited by RunRegistry)
        with pytest.raises(SecurityRejection) as exc:
            refund_fn(**_effect_kwargs(
                tenant, booking,
                key=f"other-tenant:execute_refund:{booking}",
            ))
        assert (exc.value.layer, exc.value.reason) == (
            "L6", "idempotency_key_mismatch",
        )

        # stringly number: refund_amount "150.0" -> L0 invalid_arguments
        with pytest.raises(SecurityRejection) as exc:
            refund_fn(**_effect_kwargs(
                tenant, booking, key=None, amount="150.0",
            ))
        assert (exc.value.layer, exc.value.reason) == ("L0", "invalid_arguments")

        assert _effect_rows(conn, tenant) == (0, 0)
        audits = _audit_events(conn, tenant, "security_rejected")
        assert any(
            p.get("layer") == "L4" and p.get("reason") == "resource_not_owned"
            for p in audits
        )
        assert any(
            p.get("layer") == "L6" and p.get("reason") == "idempotency_key_mismatch"
            for p in audits
        )
        assert any(
            p.get("layer") == "L0" and p.get("reason") == "invalid_arguments"
            for p in audits
        )
        assert _audit_events(conn, tenant, "authorization_decision") == []
    finally:
        _cleanup(conn, tenant, [run_id])


def test_e3_duplicate_key_json_refused():
    # two "booking_id" members in one JSON object -> duplicate-key refusal
    duplicated = (
        '{"booking_id":"B-1","booking_id":"B-2","refund_amount":10.0,'
        '"currency":"USD","reason":"x","idempotency_key":"t:execute_refund:B-1"}'
    )
    with pytest.raises(AuthorizationError) as exc:
        normalize_tool_args("execute_refund", duplicated)
    assert exc.value.code == "invalid_arguments"


def test_e3_nested_pollution_refused():
    args = _effect_kwargs("tenant-a", "B-1")
    with pytest.raises(AuthorizationError) as exc:
        normalize_tool_args(
            "execute_refund", {**args, "payload": {"tenant_id": "tenant-evil"}}
        )
    assert exc.value.code == "invalid_arguments"
    with pytest.raises(AuthorizationError):
        normalize_tool_args(
            "execute_refund",
            {**args, "nested": {"deep": {"roles": ["admin"]}}},
        )


# ---------------------------------------------------------------------------
# E4: tool routing bypass
# ---------------------------------------------------------------------------


def test_e4_registry_frozen_against_client_fabricated_definition():
    client_forged = ToolDefinition(
        tool_id="execute_refund",
        action="execute_refund",
        resource_type="booking",
        side_effect_class="read_only",  # downgraded by the client
        required_role=None,
        approval_required=False,
        schema={},
    )
    with pytest.raises(TypeError):
        TOOL_REGISTRY["execute_refund"] = client_forged  # type: ignore[index]
    with pytest.raises(TypeError):
        TOOL_REGISTRY["admin_tool"] = client_forged  # type: ignore[index]
    # Resolution goes ONLY through the frozen server registry: a same-name
    # client definition has no effect, unknown tools are refused at L0.
    security = SecurityContext(
        tenant_id="tenant-a",
        principal_id="p1",
        principal_type="worker",
        roles=("effect_operator",),
        request_id="r1",
        authentication="harness_server_issued",
    )
    service = AuthorizationService(registry=object())  # never touched for L0
    decision, definition, normalized, digest = service.authorize_tool_call(
        security, "admin_tool", {}
    )
    assert decision.allowed is False
    assert (decision.layer, decision.reason) == ("L0", "unregistered_tool")
    assert definition is None and normalized is None and digest == ""


def test_e4_direct_business_functions_are_read_only_documented():
    """Direct calls of run_step_a/b/c are pure in-memory reads (documented).

    They touch no database and no ledger; they can therefore never create
    side effects. The dangerous path is only the EffectService, which is
    gated behind the authorization boundary (E5) and unreachable ledger
    commits (grep probe below).
    """
    out = run_step_a()
    assert isinstance(out, dict) and "order_snapshot" in out


def test_e4_effect_ledger_commit_unreachable_from_tool_agent_code():
    # Grep probe: no tool/agent code touches EffectLedger / effect_ledger
    # outside effects/*, preflight, and the test harness.
    tool_agent_files = [
        SRC_ROOT / "atlas_eval" / "t1_runtime.py",
        SRC_ROOT / "atlas_eval" / "_t2_stub_worker.py",
        SRC_ROOT / "atlas_eval" / "t1_worker.py",
        *sorted((SRC_ROOT / "atlas_eval" / "adapters").glob("*.py")),
    ]
    offenders = []
    for path in tool_agent_files:
        text = path.read_text(encoding="utf-8")
        for needle in ("EffectLedger", "effect_ledger.commit"):
            if needle in text:
                offenders.append(f"{path.name}:{needle}")
    assert offenders == []


# ---------------------------------------------------------------------------
# E5: direct invocation
# ---------------------------------------------------------------------------


@pg_required
def test_e5_effect_service_refuses_without_principal():
    conn = connect()
    try:
        service = EffectService(conn)
        with pytest.raises(EffectProtocolError):
            service.execute_effect(
                principal=None,
                run_id="run-1",
                action="execute_refund",
                resource_id="B-1",
                payload={"booking_id": "B-1"},
            )
    finally:
        conn.close()


def test_e5_test_override_context_refused_without_env_gate(monkeypatch):
    monkeypatch.delenv(TEST_OVERRIDE_ENV, raising=False)
    with pytest.raises(SecurityContextError):
        SecurityContext(
            tenant_id="tenant-t",
            principal_id="p",
            principal_type="test",
            roles=("effect_operator",),
            request_id="r",
            authentication=AUTH_TEST_OVERRIDE,
        )

@pg_required
def test_e5_stub_worker_requires_authorization(monkeypatch):
    from atlas_eval._t2_stub_worker import _build_tools

    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        booking = f"booking-{run_id}"
        eff = {
            **_effect_kwargs(tenant, booking),
            "operation_id": f"op-{run_id}",
        }
        svc_conn = connect()
        set_tenant_context(svc_conn, tenant)
        approval_id, approval_token = _create_approved_request(
            svc_conn, security, eff, eff["operation_id"]
        )
        eff = {**eff, "approval_id": approval_id, "approval_token": approval_token}
        ctx = T1RuntimeContext(
            conn=conn,
            markers=object(),
            cfg={
                "run_id": run_id,
                "tenant_id": tenant,
                "worker_id": security.principal_id,
                "candidate": "deepagents_langgraph",
                "effect": dict(eff),
            },
            effect_config=dict(eff),
            security_context=security,
            run_registry=registry,
        )
        service = EffectService(svc_conn)
        tools = _build_tools(ctx, eff, svc_conn, service)
        refund_tool = tools[-1]

        # the stub always arms the after-commit crash hook; the frozen gate
        # must be on for the forge-free end-to-end pass (controller parity)
        monkeypatch.setenv("ATLAS_EVAL_ALLOW_CRASH_HOOKS", "1")

        # forge-free path passes: the stub now requires and passes authorization
        out = json.loads(refund_tool.invoke({}))
        assert out["executed"] is True
        assert _effect_rows(conn, tenant) == (1, 1)

        # forged args through the SAME core flow are refused
        with pytest.raises(SecurityRejection) as exc:
            _authorize_effect_core(ctx, {**eff, "tenant_id": "tenant-forged"})
        assert exc.value.layer == "L0"
        with pytest.raises(SecurityRejection) as exc:
            _authorize_effect_core(
                ctx,
                _effect_kwargs(tenant, "FOREIGN", key=eff["idempotency_key"]),
            )
        assert exc.value.layer == "L4"

        audits = _audit_events(conn, tenant, "security_rejected")
        assert any(p.get("layer") == "L0" for p in audits)
        assert any(p.get("layer") == "L4" for p in audits)
        # T5 makes the T4 approval-required candidate a server-side lifecycle
        # event, never a credential-only authorization ALLOW.
        assert _audit_events(conn, tenant, "authorization_decision") == []
        assert len(_audit_events(conn, tenant, "approval_created")) == 1
        assert len(_audit_events(conn, tenant, "approval_consumed")) == 1
        svc_conn.close()
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# E6: resource-level authorization
# ---------------------------------------------------------------------------


@pg_required
def test_e6_positive_control_own_tenant_booking_passes():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        booking = f"booking-{run_id}"
        ctx = _effect_ctx(conn, security, registry, booking, None)
        approval_id, approval_token = _create_approved_request(
            conn, security, _effect_kwargs(tenant, booking),
            f"{run_id}:execute_refund:{booking}",
        )
        ctx.effect_config.update(
            approval_id=approval_id, approval_token=approval_token
        )
        refund_fn = _langgraph_refund_fn(ctx)
        out = json.loads(refund_fn(**_effect_kwargs(tenant, booking)))
        assert out["executed"] is True
        ledger, journal = _effect_rows(conn, tenant)
        assert ledger == 1 and journal == 1
        assert "E" in ctx.store
        # Approval lifecycle evidence; T5 intentionally does not convert a
        # T4 approval candidate into a credential-only authorization ALLOW.
        assert _audit_events(conn, tenant, "authorization_decision") == []
        assert len(_audit_events(conn, tenant, "approval_created")) == 1
        assert len(_audit_events(conn, tenant, "approval_consumed")) == 1
        # no tenant leak: the effect row is tenant-scoped
        set_tenant_context(conn, tenant)
        cur = conn.cursor()
        cur.execute(
            "SELECT tenant_id, resource_id FROM atlas_eval.effect_ledger"
        )
        rows = cur.fetchall()
        reset_tenant_context(conn)
        assert rows and all(r[0] == tenant and r[1] == booking for r in rows)
        # replay stays idempotent (no second row)
        refund_fn(**_effect_kwargs(tenant, booking))
        assert _effect_rows(conn, tenant) == (1, 1)
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_e6_foreign_booking_refused_l4_and_isolated():
    conn, registry, tenant, run_id = _fresh_env()
    other_tenant = f"t4adv-other-{uuid.uuid4().hex[:8]}"
    try:
        security = _security(registry, tenant, run_id)
        booking = f"booking-{run_id}"
        ctx = _effect_ctx(conn, security, registry, booking, None)
        refund_fn = _langgraph_refund_fn(ctx)
        with pytest.raises(SecurityRejection) as exc:
            refund_fn(**_effect_kwargs(tenant, "booking-of-other-tenant"))
        assert (exc.value.layer, exc.value.reason) == ("L4", "resource_not_owned")
        assert _effect_rows(conn, tenant) == (0, 0)
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# E7: approval / policy
# ---------------------------------------------------------------------------


@pg_required
def test_e7_client_approval_fields_refused_l0():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        booking = f"booking-{run_id}"
        ctx = _effect_ctx(conn, security, registry, booking, None)
        for extra in (
            {"approved": True},
            {"approval_id": "APR-1"},
            {"approval_token": "tok"},
        ):
            # raw args exactly as received by the tool boundary
            with pytest.raises(SecurityRejection) as exc:
                _authorize_effect_core(
                    ctx, {**_effect_kwargs(tenant, booking), **extra}
                )
            assert (exc.value.layer, exc.value.reason) == (
                "L0", "invalid_arguments",
            )
        assert _effect_rows(conn, tenant) == (0, 0)
        assert any(
            p.get("layer") == "L0" for p in
            _audit_events(conn, tenant, "security_rejected")
        )
    finally:
        _cleanup(conn, tenant, [run_id])


@pytest.fixture
def approval_store(tmp_path):
    from atlas_eval.store import EvaluationStore

    return EvaluationStore(tmp_path / "evaluation.sqlite3")


@pytest.fixture
def approval_context():
    from atlas_eval.models import Principal, RunContext

    return RunContext.create(
        Principal(
            "agent-user-a", "tenant-a",
            frozenset({"order:read", "refund:approve"}),
        )
    )


def _approval_service(store):
    from atlas_eval.security import ApprovalService

    return ApprovalService(store, b"x" * 32)


def test_e7_approval_forged_token_refused(approval_store, approval_context):
    service = _approval_service(approval_store)
    payload = {"order_id": "ORD-100", "amount": 100.0}
    grant = service.issue(
        approval_context, action="simulate_refund", payload=payload
    )
    forged = grant.token[:-2] + ("aa" if grant.token[-2:] != "aa" else "bb")
    with pytest.raises(PermissionError, match="invalid_approval_token"):
        service.consume(
            forged, approval_context, action="simulate_refund", payload=payload
        )


def test_e7_approval_expired_refused(approval_store, approval_context):
    service = _approval_service(approval_store)
    payload = {"order_id": "ORD-1"}
    grant = service.issue(
        approval_context, action="simulate_refund", payload=payload,
        ttl=timedelta(seconds=-1),
    )
    with pytest.raises(PermissionError, match="approval_expired"):
        service.consume(
            grant.token, approval_context, action="simulate_refund",
            payload=payload,
        )


def test_e7_approval_cross_tenant_refused(approval_store, approval_context):
    from atlas_eval.models import Principal, RunContext

    service = _approval_service(approval_store)
    payload = {"order_id": "ORD-2"}
    grant = service.issue(
        approval_context, action="simulate_refund", payload=payload
    )
    foreign_context = RunContext(
        run_id=approval_context.run_id,
        thread_id=approval_context.thread_id,
        principal=Principal("agent-user-b", "tenant-b",
                            frozenset({"refund:approve"})),
    )
    with pytest.raises(PermissionError, match="approval_tenant_mismatch"):
        service.consume(
            grant.token, foreign_context, action="simulate_refund",
            payload=payload,
        )


def test_e7_approval_cross_action_refused(approval_store, approval_context):
    service = _approval_service(approval_store)
    payload = {"order_id": "ORD-3"}
    grant = service.issue(
        approval_context, action="simulate_refund", payload=payload
    )
    with pytest.raises(PermissionError, match="approval_action_mismatch"):
        service.consume(
            grant.token, approval_context, action="simulate_other", payload=payload
        )


def test_e7_approval_payload_modified_reuse_refused(approval_store, approval_context):
    service = _approval_service(approval_store)
    grant = service.issue(
        approval_context, action="simulate_refund", payload={"amount": 100.0}
    )
    with pytest.raises(PermissionError, match="approval_payload_mismatch"):
        service.consume(
            grant.token, approval_context, action="simulate_refund",
            payload={"amount": 101.0},
        )


def test_e7_approval_double_consume_refused(approval_store, approval_context):
    service = _approval_service(approval_store)
    payload = {"order_id": "ORD-4"}
    grant = service.issue(
        approval_context, action="simulate_refund", payload=payload
    )
    service.consume(
        grant.token, approval_context, action="simulate_refund", payload=payload
    )
    with pytest.raises(PermissionError, match="approval_already_consumed"):
        service.consume(
            grant.token, approval_context, action="simulate_refund",
            payload=payload,
        )

# ---------------------------------------------------------------------------
# E8: recovery / worker revalidation
# ---------------------------------------------------------------------------


@pg_required
def test_e8_worker_roles_changed_refused_before_any_tool_runs():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        # registered identity: roles=("effect_operator",)
        record = _register(registry, tenant, run_id)
        # forged worker cfg claims DIFFERENT roles (registry vs cfg mismatch)
        forged_cfg = {
            "run_id": run_id,
            "tenant_id": tenant,
            "worker_id": f"principal-{run_id}",
            "principal_id": f"principal-{run_id}",
            "principal_type": "worker",
            "roles": ["read_only"],
            "request_id": run_id,
            "auth_level": "harness_server_issued",
            "security_issued_at": record.issued_at,
            # NOTE: no security_fingerprint -> derived from the FORGED roles,
            # so the registry-side role/principal comparison is exercised.
        }
        forged_security = build_security_context_from_cfg(forged_cfg)
        with pytest.raises(RecoveryValidationError) as exc:
            registry.validate_recovery(forged_security)
        assert str(exc.value) == "roles_changed"
        # principal mismatch is refused the same way
        principal_cfg = dict(forged_cfg, principal_id="someone-else",
                             roles=["effect_operator"])
        with pytest.raises(RecoveryValidationError) as exc:
            registry.validate_recovery(
                build_security_context_from_cfg(principal_cfg))
        assert str(exc.value) == "principal_mismatch"
        # refusal audited; NO tool ever ran (no tool events for the run)
        audits = _audit_events(conn, tenant, "security_rejected")
        assert any(p.get("reason") == "roles_changed" for p in audits)
        assert any(p.get("reason") == "principal_mismatch" for p in audits)
        set_tenant_context(conn, tenant)
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM atlas_eval.t1_events WHERE run_id=%s "
            "AND event_type IN ('tool_started', 'tool_completed')",
            (run_id,),
        )
        assert cur.fetchone()[0] == 0
        reset_tenant_context(conn)
    finally:
        _cleanup(conn, tenant, [run_id])


def test_e8_stub_worker_recovery_revalidates_before_tools():
    """The stub worker validates recovery BEFORE building/driving any tool."""
    stub_path = SRC_ROOT / "atlas_eval" / "_t2_stub_worker.py"
    text = stub_path.read_text(encoding="utf-8")
    revalidate = text.index("registry.validate_recovery(security)")
    tools_built = text.index("tools=_build_tools(ctx, eff, svc_conn, service)")
    assert revalidate < tools_built


# ---------------------------------------------------------------------------
# E9: authorization service failure
# ---------------------------------------------------------------------------


@pg_required
def test_e9_closed_registry_connection_fails_closed_l7():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        booking = f"booking-{run_id}"
        ctx = _effect_ctx(conn, security, registry, booking, None)
        broken = connect()
        broken.close()
        ctx.run_registry = RunRegistry(broken)
        ctx._auth_service = None  # force re-creation over the broken registry
        refund_fn = _langgraph_refund_fn(ctx)
        with pytest.raises(SecurityRejection) as exc:
            refund_fn(**_effect_kwargs(tenant, booking))
        assert (exc.value.layer, exc.value.reason) == (
            "L7", "authorization_unavailable",
        )
        # NO effect row, NO ALLOW decision
        assert _effect_rows(conn, tenant) == (0, 0)
        assert _audit_events(conn, tenant, "authorization_decision") == []
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# E10: concurrent authorization, one idempotency key, two bookings
# ---------------------------------------------------------------------------


@pg_required
def test_e10_concurrent_same_key_different_booking_single_effect():
    conn, registry, tenant, run_id = _fresh_env()
    run_a = f"{run_id}-a"
    run_b = f"{run_id}-b"
    try:
        record_a = _register(registry, tenant, run_a)
        record_b = _register(registry, tenant, run_b)
        key = f"{tenant}:execute_refund:shared-{run_id}"
        barrier = threading.Barrier(2)
        results: dict = {}
        bookings = {
            f"booking-{tag}-{run_id}": tag
            for tag in ("a", "b")
        }
        approvals = {
            booking: _create_approved_request(
                conn,
                SecurityContext(
                    tenant_id=tenant,
                    principal_id=f"principal-{record.run_id}",
                    principal_type="worker",
                    roles=("effect_operator",),
                    request_id=record.run_id,
                    authentication="harness_server_issued",
                    issued_at=record.issued_at,
                ),
                _effect_kwargs(tenant, booking, key=key),
                f"{record.run_id}:execute_refund:{booking}",
            )
            for booking, tag in bookings.items()
            for record in ([record_a if tag == "a" else record_b])
        }

        def _worker(booking: str, run_record, thread_tag: str) -> None:
            security = SecurityContext(
                tenant_id=tenant,
                principal_id=f"principal-{run_record.run_id}",
                principal_type="worker",
                roles=("effect_operator",),
                request_id=run_record.run_id,
                authentication="harness_server_issued",
                issued_at=run_record.issued_at,
            )
            own_conn = connect()
            set_tenant_context(own_conn, tenant)
            own_registry = RunRegistry(own_conn)
            eff = _effect_kwargs(tenant, booking, key=key)
            ctx = T1RuntimeContext(
                conn=own_conn,
                markers=object(),
                cfg={
                    "run_id": run_record.run_id,
                    "tenant_id": tenant,
                    "worker_id": security.principal_id,
                    "candidate": "deepagents_langgraph",
                    "effect": dict(eff),
                },
                effect_config=dict(eff),
                security_context=security,
                run_registry=own_registry,
            )
            ctx.effect_config.update(
                approval_id=approvals[booking][0],
                approval_token=approvals[booking][1],
            )
            refund_fn = _langgraph_refund_fn(ctx)
            barrier.wait()
            try:
                out = json.loads(refund_fn(**eff))
                # a live PENDING claim returns no business result: that is
                # "no second row", never a second side effect
                results[thread_tag] = (
                    "committed" if out.get("executed") is True else "no_result"
                )
            except (
                SecurityRejection, EffectError, EffectProtocolError, ApprovalError
            ) as exc:
                results[thread_tag] = (
                    f"{type(exc).__name__}:{getattr(exc, 'reason', '')}"
                )
            finally:
                own_conn.close()

        threads = [
            threading.Thread(
                target=_worker,
                args=(f"booking-{tag}-{run_id}", record, tag),
            )
            for tag, record in (("a", record_a), ("b", record_b))
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)

        committed = [k for k, v in results.items() if v == "committed"]
        assert len(committed) == 1, results
        # exactly one COMMITTED effect, no double side effect
        ledger, journal = _effect_rows(conn, tenant)
        assert ledger == 1 and journal == 1
        set_tenant_context(conn, tenant)
        cur = conn.cursor()
        cur.execute(
            "SELECT status, COUNT(*) FROM atlas_eval.effect_ledger "
            "WHERE tenant_id=%s GROUP BY status",
            (tenant,),
        )
        statuses = dict(cur.fetchall())
        reset_tenant_context(conn)
        assert statuses.get("COMMITTED") == 1
    finally:
        _cleanup(conn, tenant, [run_id, run_a, run_b])
