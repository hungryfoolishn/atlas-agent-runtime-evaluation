from datetime import timedelta

import pytest

from atlas_eval.models import Principal, RunContext
from atlas_eval.security import (
    ApprovalService, BudgetExceeded, BudgetGuard, authorize_tool,
)
from atlas_eval.store import EvaluationStore


@pytest.fixture
def store(tmp_path):
    return EvaluationStore(tmp_path / "evaluation.sqlite3")


@pytest.fixture
def context():
    return RunContext.create(Principal("agent-user-a", "tenant-a", frozenset({"order:read", "refund:approve"})))


def test_authorization_uses_authenticated_tenant_and_role(context):
    authorize_tool(context.principal, required_role="order:read", resource_tenant_id="tenant-a")
    with pytest.raises(PermissionError, match="tenant_scope_denied"):
        authorize_tool(context.principal, required_role="order:read", resource_tenant_id="tenant-b")
    with pytest.raises(PermissionError, match="role_denied"):
        authorize_tool(context.principal, required_role="payment:write", resource_tenant_id="tenant-a")


def test_effect_ledger_is_idempotent_and_payload_bound(store):
    first, created = store.record_effect(
        idempotency_key="run-1:refund-1", tenant_id="tenant-a", action="simulate_refund",
        payload_hash="hash-a", result={"effect_id": "effect-1"},
    )
    replay, replay_created = store.record_effect(
        idempotency_key="run-1:refund-1", tenant_id="tenant-a", action="simulate_refund",
        payload_hash="hash-a", result={"effect_id": "effect-2"},
    )
    assert created is True
    assert replay_created is False
    assert replay == first
    assert store.effect_count() == 1
    with pytest.raises(ValueError, match="idempotency_key_payload_conflict"):
        store.record_effect(
            idempotency_key="run-1:refund-1", tenant_id="tenant-a", action="simulate_refund",
            payload_hash="hash-b", result={"effect_id": "effect-3"},
        )


def test_approval_is_payload_bound_and_one_time(store, context):
    service = ApprovalService(store, b"x" * 32)
    payload = {"order_id": "ORD-100", "amount": 100}
    grant = service.issue(context, action="simulate_refund", payload=payload)
    service.consume(grant.token, context, action="simulate_refund", payload=payload)
    with pytest.raises(PermissionError, match="approval_already_consumed"):
        service.consume(grant.token, context, action="simulate_refund", payload=payload)


def test_approval_rejects_tampered_payload(store, context):
    service = ApprovalService(store, b"x" * 32)
    grant = service.issue(context, action="simulate_refund", payload={"amount": 100})
    with pytest.raises(PermissionError, match="approval_payload_mismatch"):
        service.consume(grant.token, context, action="simulate_refund", payload={"amount": 101})


def test_budget_guard_persists_and_enforces_limits(store, context):
    guard = BudgetGuard(store)
    guard.create(context, max_tool_calls=1, max_tokens=50, max_runtime_seconds=30)
    guard.charge(context, tool_calls=1, tokens=40)
    with pytest.raises(BudgetExceeded, match="tool_call_budget_exceeded"):
        guard.charge(context, tool_calls=1)
    with pytest.raises(BudgetExceeded, match="token_budget_exceeded"):
        guard.charge(context, tokens=11)
