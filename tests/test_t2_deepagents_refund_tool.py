"""T2 DeepAgents + LangGraph execute_refund_tool unit tests.

Tests the runtime tool wiring against the frozen Effect Protocol V1
interface WITHOUT requiring the full EffectService implementation (which
raises NotImplementedError pending the Phase 0 implementation commit).
A lightweight in-memory mock satisfies the frozen interface contract.

Also verifies T1 regression: the 3-call scripted model is unchanged when
no effect config is present.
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


# ---------------------------------------------------------------------------
# Lightweight mock that satisfies the frozen EffectService interface
# ---------------------------------------------------------------------------


class MockEffectResult:
    """Minimal stand-in for effects.EffectResult (frozen dataclass)."""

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


class MockEffectService:
    """In-memory mock satisfying EffectService.execute_effect() contract."""

    def __init__(self, conn):
        self.conn = conn
        self.store = {}  # (tenant_id, idempotency_key) -> MockEffectResult
        self.call_count = 0

    def execute_effect(self, *, principal, run_id, action, resource_id,
                       payload, idempotency_key=None, payload_hash=None,
                       effect_executor=None, crash_hook=None,
                       operation_id=None, claim_ttl_seconds=None):
        from atlas_eval.effects.canonical import canonical_payload_hash

        self.call_count += 1
        tenant_id = getattr(principal, "tenant_id", None)
        if tenant_id is None:
            raise ValueError("principal must carry tenant_id")
        key = idempotency_key or f"{tenant_id}:{action}:{resource_id}"
        canonical_hash = canonical_payload_hash(payload)

        # Verify caller-supplied hash against canonical
        if payload_hash is not None and payload_hash != canonical_hash:
            raise ValueError(
                f"payload_hash mismatch: caller={payload_hash} canonical={canonical_hash}"
            )

        existing = self.store.get((tenant_id, key))
        if existing is not None:
            if existing.payload_hash == canonical_hash and existing.status == "COMMITTED":
                return MockEffectResult(
                    effect_id=existing.effect_id,
                    status="COMMITTED",
                    replayed=True,
                    payload_hash=canonical_hash,
                    result=existing.result,
                    operation_id=operation_id,
                )
            if existing.payload_hash != canonical_hash:
                raise ValueError(
                    f"EffectConflictError: key {key} bound to different payload_hash"
                )
            if existing.status == "UNKNOWN":
                raise ValueError("EffectUnknownError: reconciliation required")

        # Fresh key: execute, then commit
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
            effect_id=effect_id,
            status="COMMITTED",
            replayed=False,
            payload_hash=canonical_hash,
            result=exec_result,
            operation_id=operation_id,
        )
        self.store[(tenant_id, key)] = stored
        return stored


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

TENANT = "tenant-t2-test"
EFFECT_CFG = {
    "tenant_id": TENANT,
    "effect_booking_id": "T2-1001",
    "effect_refund_amount": 120.0,
    "effect_currency": "CNY",
    "effect_reason": "anomaly investigation",
    "idempotency_key": f"{TENANT}:refund:T2-1001",
}


def _make_ctx(**overrides):
    """Create a T1RuntimeContext suitable for unit testing."""
    from atlas_eval.t1_runtime import T1RuntimeContext

    cfg = {"run_id": "t2-test-001", "tenant_id": TENANT, "worker_id": "w1",
           "attempt": 0, "crash_points": [], **EFFECT_CFG, **overrides}
    markers = type("M", (), {"write_marker": staticmethod(lambda **kw: None)})()

    class _Ctx(T1RuntimeContext):
        """Subclass that stubs DB-dependent methods for unit tests."""

        def event(self, *a, **kw): pass
        def step_execution(self, *a, **kw): pass
        def write_crash_marker(self, *args, **kw):
            self.crash_log.append({"args": args, **kw})
        def wait_for_kill(self): pass

    ctx = _Ctx(conn=None, cfg=cfg, markers=markers,
               crash_point=overrides.get("crash_point", ""),
               attempt=overrides.get("attempt", 0))
    ctx.crash_log = []
    return ctx


def _build_tools_and_model(ctx):
    from atlas_eval.t1_runtime import build_langgraph_tools, build_scripted_tool_call_model

    tools = build_langgraph_tools(ctx)
    model = build_scripted_tool_call_model(ctx)
    return tools, model


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestExecuteRefundTool:
    """Unit tests for execute_refund_tool with a mock EffectService."""

    def _find_tool(self, tools, name):
        for t in tools:
            if t.name == name:
                return t
        pytest.fail(f"tool {name} not found in {[t.name for t in tools]}")

    def test_tool_registered(self):
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        names = [t.name for t in tools]
        assert "execute_refund_tool" in names
        assert "step_a_tool" in names
        assert "step_b_tool" in names
        assert "step_c_tool" in names

    def test_scripted_model_emits_4_calls_with_effect(self):
        ctx = _make_ctx()
        _, model = _build_tools_and_model(ctx)
        # n_tool_results=0 → step_a
        r0 = model._generate([])
        assert r0.generations[0].message.tool_calls[0]["name"] == "step_a_tool"
        # n_tool_results=1 → step_b
        r1 = model._generate([_fake_tool_msg()] * 1)
        assert r1.generations[0].message.tool_calls[0]["name"] == "step_b_tool"
        # n_tool_results=2 → execute_refund
        r2 = model._generate([_fake_tool_msg()] * 2)
        tc = r2.generations[0].message.tool_calls[0]
        assert tc["name"] == "execute_refund_tool"
        args = tc["args"]
        assert args["tenant_id"] == TENANT
        assert args["idempotency_key"] == f"{TENANT}:refund:T2-1001"
        assert args["booking_id"] == "T2-1001"
        # n_tool_results=3 → step_c
        r3 = model._generate([_fake_tool_msg()] * 3)
        assert r3.generations[0].message.tool_calls[0]["name"] == "step_c_tool"
        # n_tool_results=4 → done
        r4 = model._generate([_fake_tool_msg()] * 4)
        assert r4.generations[0].message.tool_calls == []

    def test_scripted_model_3_calls_without_effect(self):
        cfg = {"run_id": "t1-regression", "tenant_id": "tenant-t1", "worker_id": "w1"}
        ctx = _make_ctx(**{k: v for k, v in cfg.items()})
        # Remove effect keys to simulate T1
        for k in ("effect_booking_id", "effect_refund_amount", "effect_currency",
                  "effect_reason", "idempotency_key"):
            ctx.cfg.pop(k, None)
        _, model = _build_tools_and_model(ctx)
        r2 = model._generate([_fake_tool_msg()] * 2)
        assert r2.generations[0].message.tool_calls[0]["name"] == "step_c_tool"

    def test_first_call_creates_effect(self):
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund_tool")

        mock_svc = MockEffectService(conn=None)
        with patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            result_json = tool.invoke({
                "tenant_id": TENANT,
                "booking_id": "T2-1001",
                "refund_amount": 120.0,
                "currency": "CNY",
                "reason": "anomaly investigation",
                "idempotency_key": f"{TENANT}:refund:T2-1001",
            })

        result = json.loads(result_json)
        assert result["executed"] is True
        assert result["refund_id"] == "R-T2-1001"
        assert mock_svc.call_count == 1
        assert ctx.store["REFUND"]["executed"] is True

    def test_second_call_replays_original_result(self):
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund_tool")

        mock_svc = MockEffectService(conn=None)
        args = {
            "tenant_id": TENANT,
            "booking_id": "T2-1001",
            "refund_amount": 120.0,
            "currency": "CNY",
            "reason": "anomaly investigation",
            "idempotency_key": f"{TENANT}:refund:T2-1001",
        }

        with patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            r1 = json.loads(tool.invoke(dict(args)))
            r2 = json.loads(tool.invoke(dict(args)))

        assert mock_svc.call_count == 2
        assert r1 == r2  # original result reused
        assert len(mock_svc.store) == 1  # only one effect row

    def test_conflict_rejected_on_different_payload(self):
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund_tool")

        mock_svc = MockEffectService(conn=None)
        args = {
            "tenant_id": TENANT,
            "booking_id": "T2-1001",
            "refund_amount": 120.0,
            "currency": "CNY",
            "reason": "anomaly investigation",
            "idempotency_key": f"{TENANT}:refund:T2-1001",
        }

        with patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            tool.invoke(dict(args))
            # Different amount → different payload_hash → conflict
            args2 = dict(args, refund_amount=999.0)
            with pytest.raises(Exception, match="Conflict|conflict|mismatch"):
                tool.invoke(args2)

        assert len(mock_svc.store) == 1  # no second effect

    def test_effect_replayed_event_emitted(self):
        ctx = _make_ctx()
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund_tool")

        mock_svc = MockEffectService(conn=None)
        args = {
            "tenant_id": TENANT,
            "booking_id": "T2-1001",
            "refund_amount": 120.0,
            "currency": "CNY",
            "reason": "test",
            "idempotency_key": f"{TENANT}:refund:T2-1001",
        }

        events = []
        with patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            with patch.object(type(ctx), "event",
                              side_effect=lambda t, **kw: events.append((t, kw))):
                tool.invoke(dict(args))  # created
                tool.invoke(dict(args))  # replayed

        reused = [e for e in events if e[0] == "existing_effect_reused"]
        assert len(reused) == 1

    def test_crash_injection_after_effect_commit(self):
        """Verify the crash marker + wait_for_kill sequence fires correctly."""
        ctx = _make_ctx(crash_point="after_effect_commit", attempt=0)
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund_tool")

        mock_svc = MockEffectService(conn=None)

        with patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            with patch.dict(os.environ, {"ATLAS_EVAL_ALLOW_CRASH_HOOKS": "1"}):
                tool.invoke({
                            "tenant_id": TENANT,
                            "booking_id": "T2-1001",
                            "refund_amount": 120.0,
                            "currency": "CNY",
                            "reason": "test",
                            "idempotency_key": f"{TENANT}:refund:T2-1001",
                        })

        assert len(ctx.crash_log) == 1
        assert ctx.crash_log[0]["args"][0] == "after_effect_commit"

    def test_crash_injection_gated_by_env(self):
        """Without ATLAS_EVAL_ALLOW_CRASH_HOOKS=1, no crash injection."""
        ctx = _make_ctx(crash_point="after_effect_commit", attempt=0)
        tools, _ = _build_tools_and_model(ctx)
        tool = self._find_tool(tools, "execute_refund_tool")

        mock_svc = MockEffectService(conn=None)

        env = {k: v for k, v in os.environ.items() if k != "ATLAS_EVAL_ALLOW_CRASH_HOOKS"}
        with patch("atlas_eval.effects.EffectService", return_value=mock_svc):
            with patch.dict(os.environ, env, clear=True):
                tool.invoke({
                            "tenant_id": TENANT,
                            "booking_id": "T2-1001",
                            "refund_amount": 120.0,
                            "currency": "CNY",
                            "reason": "test",
                            "idempotency_key": f"{TENANT}:refund:T2-1001",
                        })

        assert len(ctx.crash_log) == 0  # NOT injected without the env gate

    def test_canonical_hash_deterministic(self):
        from atlas_eval.effects.canonical import canonical_payload_hash

        payload = {"tenant_id": TENANT, "booking_id": "T2-1001",
                   "refund_amount": 120.0, "currency": "CNY", "reason": "test"}
        h1 = canonical_payload_hash(payload)
        h2 = canonical_payload_hash(dict(reversed(list(payload.items()))))
        assert h1 == h2  # key order irrelevant
        assert h1 != canonical_payload_hash(dict(payload, refund_amount=999.0))


def _fake_tool_msg():
    from langchain_core.messages import ToolMessage
    return ToolMessage(content='{"ok": true}', tool_call_id="fake")


# ---------------------------------------------------------------------------
# Principal derivation test
# ---------------------------------------------------------------------------


class TestPrincipal:
    def test_principal_carries_tenant(self):
        ctx = _make_ctx()
        # Unified interface: principal is derived from the run config via
        # effective_principal (explicit override still wins when set).
        assert ctx.effective_principal.tenant_id == TENANT
        assert ctx.effective_principal.principal_id == "w1"