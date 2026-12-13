"""T2 DeepAgents + LangGraph execute_refund tool unit tests.

Tests the runtime tool wiring against the frozen T2 Runtime Contract V1
(docs/t2/T2_RUNTIME_CONTRACT_V1.md, §1-§4) WITHOUT requiring the full
EffectService implementation. A lightweight in-memory mock satisfies the
frozen interface contract.

Contract verified:
- §1: registered tool name = "execute_refund"
- §2: 5-key args (no tenant_id; tenant from ctx.effective_principal)
- §3: step_id="E"; tool_started(tool_name/args_digest/args);
       tool_completed(tool_name/effect_id/replayed/result_digest);
       effect_ledger_committed(effect_id/status/outcome/payload_hash)
- §5: EffectService on an EXCLUSIVE connection (not ctx.conn)
- T1 regression: 3-call scripted model unchanged when no effect config.
"""

import json
import os
from dataclasses import dataclass, field
from unittest.mock import patch

import pytest

pytest.importorskip(
    "langchain_core",
    reason="langchain_core not installed (unit CI job has no framework deps)",
)

import atlas_eval.t1_runtime as t1_runtime_module
from atlas_eval.effects.canonical import canonical_payload_hash


# ---------------------------------------------------------------------------
# Lightweight mock that satisfies the frozen EffectService interface
# ---------------------------------------------------------------------------


class MockEffectResult:
    def __init__(self, effect_id, status, replayed, payload_hash, result,
                 operation_id=None, fencing_token=None, reconciled=False):
        self.effect_id = effect_id
        self.status = status
        self.replayed = replayed
        self.payload_hash = payload_hash
        self.result = result
        self.operation_id = operation_id
        self.fencing_token = fencing_token
        self.reconciled = reconciled


class MockRunRegistry:
    """In-memory allow-path registry satisfying the frozen authorization
    interface for unit tests (T3 Phase 1 adaptation, addendum V1.2-F).

    Real L1-L6 refusal semantics are covered by tests/test_t3_security.py
    (NT-12, real RunRegistry) and tests/test_t3_runtime_isolation.py
    (tool bypass suite, real registry + real runtime)."""

    def __init__(self, conn=None):
        self.conn = conn
        self.audits = []

    def append_audit_event(self, **kw):
        self.audits.append(kw)

    def authorize_tool(self, security, **kw):
        from atlas_eval.run_registry import AuthorizationDecision

        return AuthorizationDecision(
            allowed=True, layer="L4", reason=None,
        )


class MockEffectService:
    """In-memory mock satisfying EffectService.execute_effect() contract."""

    def __init__(self, conn):
        self.conn = conn
        self.store = {}  # (tenant_id, idempotency_key) -> MockEffectResult
        self.call_count = 0

    def execute_effect(self, *, principal, run_id, action, resource_id,
                       payload, idempotency_key=None, payload_hash=None,
                       effect_executor=None, crash_hook=None,
                       operation_id=None, claim_ttl_seconds=None,
                       approval=None):
        self.call_count += 1
        assert approval is not None, "T5 approval handle required"
        tenant_id = getattr(principal, "tenant_id", None)
        if tenant_id is None:
            raise ValueError("principal must carry tenant_id")
        key = idempotency_key or f"{tenant_id}:{action}:{resource_id}"
        canonical_hash = canonical_payload_hash(payload)

        if payload_hash is not None and payload_hash != canonical_hash:
            raise ValueError(
                f"payload_hash mismatch: caller={payload_hash} canonical={canonical_hash}"
            )

        existing = self.store.get((tenant_id, key))
        if existing is not None:
            if existing.payload_hash == canonical_hash and existing.status == "COMMITTED":
                return MockEffectResult(
                    effect_id=existing.effect_id, status="COMMITTED",
                    replayed=True, payload_hash=canonical_hash,
                    result=existing.result, operation_id=operation_id,
                )
            if existing.payload_hash != canonical_hash:
                raise ValueError(
                    f"EffectConflictError: key {key} bound to different payload_hash"
                )
            if existing.status == "UNKNOWN":
                raise ValueError("EffectUnknownError: reconciliation required")

        if effect_executor is None:
            raise ValueError("effect_executor required for fresh claim")

        @dataclass
        class MockExecCtx:
            tenant_id: str = ""
            run_id: str = ""
            action: str = ""
            resource_id: str = ""
            idempotency_key: str = ""
            payload_hash: str = ""
            operation_id: str | None = None
            effect_id: str = ""
            owner_token: str = ""
            fencing_token: int = 0

        exec_result = effect_executor(payload, MockExecCtx())
        effect_id = f"fx-mock-{self.call_count:04d}"
        stored = MockEffectResult(
            effect_id=effect_id, status="COMMITTED", replayed=False,
            payload_hash=canonical_hash, result=exec_result,
            operation_id=operation_id,
        )
        self.store[(tenant_id, key)] = stored
        return stored


@pytest.fixture(autouse=True)
def fake_t5_approval(monkeypatch):
    """Unit-level T5 boundary: the mock service requires a nonnull handle."""
    grant = type("Grant", (), {})()
    def fake_grant(ctx, conn, security, **kwargs):
        grant.approval_id = "approval-unit"
        grant.tenant_id = security.tenant_id
        grant.action_type = "execute_refund"
        grant.resource_type = "booking"
        grant.resource_id = kwargs["normalized_args"]["booking_id"]
        grant.operation_id = kwargs["operation_id"]
        grant.idempotency_key = kwargs["normalized_args"]["idempotency_key"]
        grant.payload_hash = "fake"
        grant.args_digest = "fake"
        grant.effect_id = None
        return {"service": object(), "grant": grant, "execution": {}}
    monkeypatch.setattr(t1_runtime_module, "_approval_grant_for_effect", fake_grant)


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

TENANT = "tenant-t2-test"
KEY = f"{TENANT}:refund:T2-1001"

# Unified config key: cfg["effect"] (contract §1 gap-1 fix)
EFFECT_DICT = {
    "booking_id": "T2-1001",
    "refund_amount": 120.0,
    "currency": "CNY",
    "reason": "anomaly investigation",
    "idempotency_key": KEY,
}

# Unified tool-call args: 5 keys, NO tenant_id (contract §2)
TOOL_ARGS = {
    "booking_id": "T2-1001",
    "refund_amount": 120.0,
    "currency": "CNY",
    "reason": "anomaly investigation",
    "idempotency_key": KEY,
}


def _make_ctx(**overrides):
    """Create a T1RuntimeContext suitable for unit testing."""
    from atlas_eval.t1_runtime import T1RuntimeContext

    cfg = {"run_id": "t2-test-001", "tenant_id": TENANT, "worker_id": "w1",
           "attempt": 0, "crash_points": [], "effect": EFFECT_DICT, **overrides}
    markers = type("M", (), {"write_marker": staticmethod(lambda **kw: None)})()

    class _Ctx(T1RuntimeContext):
        def event(self, *a, **kw): pass
        def step_execution(self, *a, **kw): pass
        def write_crash_marker(self, *args, **kw):
            self.crash_log.append({"args": args, **kw})
        def wait_for_kill(self): pass

    ctx = _Ctx(conn=None, cfg=cfg, markers=markers,
               crash_point=overrides.get("crash_point", ""),
               attempt=overrides.get("attempt", 0))
    ctx.crash_log = []
    # T3 Phase 1 adaptation (addendum V1.2-F): the tool path now runs frozen
    # L1-L6 authorization; unit tests inject the allow-path mock registry so
    # the frozen T2 contract assertions stay DB-free.
    ctx.run_registry = MockRunRegistry()
    if ctx.cfg.get("effect"):
        ctx.effect_config = {
            **ctx.cfg["effect"],
            "approval_id": "approval-unit",
            "approval_token": "approval-unit-token",
        }
    return ctx


def _build_tools_and_model(ctx):
    from atlas_eval.t1_runtime import (
        build_langgraph_tools,
        build_scripted_tool_call_model,
    )
    return build_langgraph_tools(ctx), build_scripted_tool_call_model(ctx)


def _fake_tool_msg():
    from langchain_core.messages import ToolMessage
    return ToolMessage(content='{"ok": true}', tool_call_id="fake")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestExecuteRefund:
    """Unit tests for the execute_refund tool with a mock EffectService."""

    def _find_tool(self, tools, name):
        for t in tools:
            if t.name == name:
                return t
        pytest.fail(f"tool {name} not found in {[t.name for t in tools]}")

    def test_tool_registered_as_execute_refund(self):
        """Contract §1: registered name = execute_refund."""
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        names = [t.name for t in tools]
        assert "execute_refund" in names, f"got {names}"
        assert "execute_refund_tool" not in names  # retired name
        assert "step_a_tool" in names
        assert "step_b_tool" in names
        assert "step_c_tool" in names

    def test_scripted_model_emits_4_calls_with_effect(self):
        """Contract §2: 5-key args (no tenant_id) from cfg["effect"]."""
        ctx = _make_ctx()
        _, model = _build_tools_and_model(ctx)
        r0 = model._generate([])
        assert r0.generations[0].message.tool_calls[0]["name"] == "step_a_tool"
        r1 = model._generate([_fake_tool_msg()] * 1)
        assert r1.generations[0].message.tool_calls[0]["name"] == "step_b_tool"
        r2 = model._generate([_fake_tool_msg()] * 2)
        tc = r2.generations[0].message.tool_calls[0]
        assert tc["name"] == "execute_refund"
        args = tc["args"]
        # Exactly 5 keys, no tenant_id (contract §2.1)
        assert set(args.keys()) == set(TOOL_ARGS.keys())
        assert args == TOOL_ARGS
        r3 = model._generate([_fake_tool_msg()] * 3)
        assert r3.generations[0].message.tool_calls[0]["name"] == "step_c_tool"
        r4 = model._generate([_fake_tool_msg()] * 4)
        assert r4.generations[0].message.tool_calls == []

    def test_scripted_model_3_calls_without_effect(self):
        """T1 regression: no effect dict → 3-call sequence (A, B, C)."""
        cfg = {"run_id": "t1-regression", "tenant_id": "tenant-t1", "worker_id": "w1"}
        ctx = _make_ctx(**cfg)
        ctx.cfg.pop("effect", None)
        ctx.effect_config = {}
        _, model = _build_tools_and_model(ctx)
        r2 = model._generate([_fake_tool_msg()] * 2)
        assert r2.generations[0].message.tool_calls[0]["name"] == "step_c_tool"

    def test_first_call_creates_effect(self):
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund")

        mock_svc = MockEffectService(conn=None)
        with patch("atlas_eval.pg.connect", return_value=None), patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            result_json = tool.invoke(dict(TOOL_ARGS))

        result = json.loads(result_json)
        assert result["executed"] is True
        assert result["refund_id"] == "R-T2-1001"
        assert mock_svc.call_count == 1
        assert ctx.store["E"]["executed"] is True

    def test_second_call_replays_original_result(self):
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund")

        mock_svc = MockEffectService(conn=None)
        with patch("atlas_eval.pg.connect", return_value=None), patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            r1 = json.loads(tool.invoke(dict(TOOL_ARGS)))
            r2 = json.loads(tool.invoke(dict(TOOL_ARGS)))

        assert mock_svc.call_count == 2
        assert r1 == r2  # original result reused
        assert len(mock_svc.store) == 1  # exactly one effect row

    def test_conflict_rejected_on_different_payload(self):
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund")

        mock_svc = MockEffectService(conn=None)
        with patch("atlas_eval.pg.connect", return_value=None), patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            tool.invoke(dict(TOOL_ARGS))
            args2 = dict(TOOL_ARGS, refund_amount=999.0)
            with pytest.raises(Exception, match="Conflict|conflict|mismatch"):
                tool.invoke(args2)

        assert len(mock_svc.store) == 1  # no second effect

    def test_event_contract_tool_started(self):
        """Contract §3: tool_started has tool_name, args_digest, args; step_id=E."""
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund")

        mock_svc = MockEffectService(conn=None)
        events = []
        with patch("atlas_eval.pg.connect", return_value=None), patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            with patch.object(type(ctx), "event",
                              side_effect=lambda t, **kw: events.append((t, kw))):
                tool.invoke(dict(TOOL_ARGS))

        started = [kw for t, kw in events if t == "tool_started"]
        assert len(started) == 1
        s = started[0]
        assert s["step_id"] == "E"
        assert s["tool_name"] == "execute_refund"
        assert s["args_digest"] == canonical_payload_hash(TOOL_ARGS)
        assert s["args"] == TOOL_ARGS

    def test_event_contract_tool_completed(self):
        """Contract §3: tool_completed has tool_name, effect_id, replayed, result_digest."""
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund")

        mock_svc = MockEffectService(conn=None)
        events = []
        with patch("atlas_eval.pg.connect", return_value=None), patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            with patch.object(type(ctx), "event",
                              side_effect=lambda t, **kw: events.append((t, kw))):
                tool.invoke(dict(TOOL_ARGS))

        completed = [kw for t, kw in events if t == "tool_completed"]
        assert len(completed) == 1
        c = completed[0]
        assert c["step_id"] == "E"
        assert c["tool_name"] == "execute_refund"
        assert "effect_id" in c
        assert c["replayed"] is False
        assert c["result_digest"] == canonical_payload_hash(json.loads(json.dumps(
            {"refund_id": "R-T2-1001", "executed": True, "amount": 120.0, "currency": "CNY"}
        )))

    def test_event_contract_effect_ledger_committed(self):
        """Contract §3: effect_ledger_committed emitted after service returns."""
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund")

        mock_svc = MockEffectService(conn=None)
        events = []
        with patch("atlas_eval.pg.connect", return_value=None), patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            with patch.object(type(ctx), "event",
                              side_effect=lambda t, **kw: events.append((t, kw))):
                tool.invoke(dict(TOOL_ARGS))  # created
                tool.invoke(dict(TOOL_ARGS))  # replayed

        committed = [kw for t, kw in events if t == "effect_ledger_committed"]
        assert len(committed) == 2
        assert committed[0]["outcome"] == "created"
        assert committed[1]["outcome"] == "replayed"
        assert committed[0]["status"] == "COMMITTED"
        assert committed[0]["effect_id"] == committed[1]["effect_id"]
        assert committed[0]["payload_hash"] == committed[1]["payload_hash"]

    def test_crash_injection_after_effect_commit(self):
        """Verify crash marker fires with ATLAS_EVAL_ALLOW_CRASH_HOOKS=1."""
        ctx = _make_ctx(crash_point="after_effect_commit", attempt=0)
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund")

        mock_svc = MockEffectService(conn=None)
        with patch("atlas_eval.pg.connect", return_value=None), patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            with patch.dict(os.environ, {"ATLAS_EVAL_ALLOW_CRASH_HOOKS": "1"}):
                tool.invoke(dict(TOOL_ARGS))

        assert len(ctx.crash_log) == 1
        assert ctx.crash_log[0]["args"][0] == "after_effect_commit"

    def test_crash_injection_gated_by_env(self):
        """Without ATLAS_EVAL_ALLOW_CRASH_HOOKS=1, no crash injection."""
        ctx = _make_ctx(crash_point="after_effect_commit", attempt=0)
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund")

        mock_svc = MockEffectService(conn=None)
        env = {k: v for k, v in os.environ.items() if k != "ATLAS_EVAL_ALLOW_CRASH_HOOKS"}
        with patch("atlas_eval.pg.connect", return_value=None), patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            with patch.dict(os.environ, env, clear=True):
                tool.invoke(dict(TOOL_ARGS))

        assert len(ctx.crash_log) == 0

    def test_canonical_hash_deterministic(self):
        payload = {"tenant_id": TENANT, "booking_id": "T2-1001",
                   "refund_amount": 120.0, "currency": "CNY", "reason": "test"}
        h1 = canonical_payload_hash(payload)
        h2 = canonical_payload_hash(dict(reversed(list(payload.items()))))
        assert h1 == h2  # key order irrelevant
        assert h1 != canonical_payload_hash(dict(payload, refund_amount=999.0))

    def test_effect_service_uses_independent_connection(self):
        """Contract §5: EffectService must NOT receive ctx.conn."""
        ctx = _make_ctx()
        ctx.conn = object()  # sentinel; must NOT appear in the service conn
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund")

        service_conns = []
        def _fake_service(conn, **kw):
            service_conns.append(conn)
            return MockEffectService(conn=conn)

        with patch("atlas_eval.effects.EffectService", side_effect=_fake_service):
            with patch("atlas_eval.pg.connect", return_value=object()):
                tool.invoke(dict(TOOL_ARGS))

        assert len(service_conns) == 1
        assert service_conns[0] is not ctx.conn  # independent connection


class TestPrincipal:
    def test_principal_carries_tenant(self):
        ctx = _make_ctx()
        assert ctx.effective_principal.tenant_id == TENANT
        assert ctx.effective_principal.principal_id == "w1"