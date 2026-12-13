"""T6 Phase 1 W3: Agno 3.3.2 budget runtime integration tests.

Runtime evidence discipline (frozen contract section 5): every test drives a
REAL ``Agent.run()`` (or ``Agent.arun()``) through the guarded model/tool
seams in ``atlas_eval.agno_budget`` and a real PostgreSQL budget store
(ATLAS_EVAL_PG_DSN). W1 ``BudgetService`` semantics are used exactly as
published; a skip is NOT a pass.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from atlas_eval.agno_budget import (
    AgnoBudgetRecovery,
    AgnoBudgetRuntime,
    build_guarded_agno_agent,
)
from atlas_eval.authorization import AuthorizationService
from atlas_eval.budget import (  # noqa: E402  _SERVER_TOKEN: private ctor token
    _SERVER_TOKEN,
    BudgetError,
    BudgetExhausted,
    BudgetPolicy,
    BudgetService,
)
from atlas_eval.pg import HARNESS_SCHEMA, connect, ensure_harness_schema
from atlas_eval.run_registry import RunRegistry
from atlas_eval.security_context import SecurityContext, SecurityRejection

pytest.importorskip("agno", reason="agno 3.3.2 runtime required for W3 evidence")

from agno.exceptions import ModelProviderError  # noqa: E402
from agno.metrics import MessageMetrics  # noqa: E402
from agno.models.base import Model  # noqa: E402
from agno.models.response import ModelResponse  # noqa: E402

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")

POLICY_ID = "t6-w3-agno-tests"


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        connect().close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _pg_available(),
    reason=(
        "ATLAS_EVAL_PG_DSN not reachable: T6 W3 Agno runtime tests need real "
        "PostgreSQL"
    ),
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _new_tenant() -> str:
    return f"t6w3-{uuid.uuid4().hex[:10]}"


def _new_run() -> str:
    return f"t6w3run-{uuid.uuid4().hex[:10]}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _security(tenant: str, run_id: str, *, authentication="harness_server_issued",
              roles=("effect_operator",)) -> SecurityContext:
    return SecurityContext(
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type="worker",
        roles=roles,
        request_id=run_id,
        authentication=authentication,
        issued_at=_now_iso(),
    )


@dataclass
class _ScriptedModel(Model):
    """Deterministic scripted provider for Agent.run() evidence.

    Script entries: ``{"tool": (name, args)}`` issue a tool call;
    ``{"content": str, "usage_tokens": int|None}`` finish with content and
    optional provider usage; ``{"error": str}`` raise a provider error.
    """

    id: str = "t6-scripted-primary"
    model_id: str = "t6-scripted-primary"
    script: list = field(default_factory=list)
    _shared: dict = field(default_factory=dict, repr=False, compare=False)
    _lock: object = field(default=None, repr=False, compare=False)

    @property
    def invoke_count(self) -> int:
        return int(self._shared.get("count", 0))

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", self.model_id)
        if self._lock is None:
            object.__setattr__(self, "_lock", threading.Lock())

    def __deepcopy__(self, memo):
        # Test model: keep counters shared across Agno's fallback deepcopy so
        # assertions can observe the copy the runtime actually executes.
        new = object.__new__(type(self))
        new.__dict__.update(self.__dict__)
        return new

    def invoke(self, messages=None, **kwargs) -> ModelResponse:
        with self._lock:
            self._shared["count"] = self._shared.get("count", 0) + 1
            index = sum(
                1 for m in (messages or []) if getattr(m, "role", None) == "tool"
            )
            entry = self.script[min(index, len(self.script) - 1)]
        if "error" in entry:
            raise ModelProviderError(
                entry["error"], status_code=500, model_id=self.model_id
            )
        if "tool" in entry:
            name, args = entry["tool"]
            return ModelResponse(
                role="assistant",
                content=None,
                tool_calls=[
                    {
                        "id": f"call-{self.model_id}-{index}",
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(args),
                        },
                    }
                ],
            )
        usage = None
        if entry.get("usage_tokens"):
            total = int(entry["usage_tokens"])
            usage = MessageMetrics(
                input_tokens=max(1, total // 2),
                output_tokens=max(1, total - max(1, total // 2)),
                total_tokens=total,
            )
        return ModelResponse(
            role="assistant",
            content=entry.get("content", "done"),
            response_usage=usage,
        )

    def invoke_stream(self, messages=None, **kwargs):
        yield self.invoke(messages=messages, **kwargs)

    async def ainvoke(self, messages=None, **kwargs) -> ModelResponse:
        return self.invoke(messages=messages, **kwargs)

    async def ainvoke_stream(self, messages=None, **kwargs):
        yield self.invoke(messages=messages, **kwargs)

    def _parse_provider_response(self, response, **kwargs):
        raise NotImplementedError

    def _parse_provider_response_delta(self, response):
        raise NotImplementedError


class Env:
    """Fresh tenant/run/policy/context bundle backed by real PostgreSQL."""

    def __init__(
        self,
        conn,
        dims: dict,
        *,
        tenant: str | None = None,
        run_id: str | None = None,
        version: str | None = None,
        estimate: int | dict | None = None,
    ) -> None:
        self.conn = conn
        self.tenant = tenant or _new_tenant()
        self.run = run_id or _new_run()
        self.version = version or f"v-{uuid.uuid4().hex[:10]}"
        self.svc = BudgetService(conn)
        policies: list[BudgetPolicy] = []
        for key, limits in dims.items():
            dimension, tool = key if isinstance(key, tuple) else (key, None)
            run_limit, tenant_limit = limits
            if isinstance(estimate, dict):
                est = estimate.get(dimension, 512)
            elif estimate is None:
                est = {
                    "token": 512,
                    "model_call": 1,
                    "tool_call": 1,
                    "per_tool_call": 1,
                    "retry": 1,
                }.get(dimension, 1)
            else:
                est = estimate
            for scope, limit in (("run", run_limit), ("tenant", tenant_limit)):
                policies.append(
                    BudgetPolicy(
                        policy_id=POLICY_ID,
                        policy_version=self.version,
                        dimension=dimension,
                        scope=scope,
                        unit=dimension,
                        limit_value=Decimal(limit),
                        estimate_kind="fixed",
                        estimate_value=Decimal(est),
                        tool_id=tool,
                        token=_SERVER_TOKEN,
                    )
                )
        self.svc.ensure_policies(policies)
        self._register_run()
        self.ctx = self.svc.create_budget_context(
            tenant_id=self.tenant,
            run_id=self.run,
            policy_id=POLICY_ID,
            policy_version=self.version,
            principal_id="controller",
        )

    def _register_run(self) -> None:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            self.conn.execute(
                f"INSERT INTO {HARNESS_SCHEMA}.runs"
                f"(run_id, tenant_id, candidate, status) "
                f"VALUES (%s, %s, 'agno', 'running')",
                (self.run, self.tenant),
            )

    # -- evidence readers ---------------------------------------------------

    def _scoped(self):
        return self.conn

    def audit_events(self, kind: str) -> list[dict]:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            cur.execute(
                f"SELECT id, payload_json FROM {HARNESS_SCHEMA}.audit_events "
                f"WHERE tenant_id = %s AND kind = %s ORDER BY id",
                (self.tenant, kind),
            )
            return [
                {"id": row[0], "payload": row[1]}
                for row in cur.fetchall()
            ]

    def reservations(self) -> list[dict]:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            cur.execute(
                f"SELECT reservation_id, dimension, tool_id, status, "
                f"estimated_amount, actual_amount, measurement_source, "
                f"approximate, idempotency_key, operation_id "
                f"FROM {HARNESS_SCHEMA}.budget_reservations "
                f"WHERE tenant_id = %s AND run_id = %s ORDER BY created_at, reservation_id",
                (self.tenant, self.run),
            )
            cols = [
                "reservation_id", "dimension", "tool_id", "status",
                "estimated_amount", "actual_amount", "measurement_source",
                "approximate", "idempotency_key", "operation_id",
            ]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def state(self, dimension: str, scope: str = "run", tool: str | None = None):
        states = self.svc.get_budget_states(
            tenant_id=self.tenant,
            run_id=self.run,
            policy_id=POLICY_ID,
            policy_version=self.version,
        )
        matches = [
            s for s in states
            if s.dimension == dimension
            and s.scope_type == scope
            and (s.tool_id or None) == tool
        ]
        assert matches, f"missing {scope} state for {dimension}/{tool}"
        return matches[0]


@pytest.fixture(scope="module")
def _schema():
    conn = connect()
    ensure_harness_schema(conn)
    conn.close()


@pytest.fixture()
def conn(_schema):
    c = connect()
    yield c
    if c.info.transaction_status != 0:
        c.rollback()
    c.close()

# ---------------------------------------------------------------------------
# model seam: primary call, usage settlement, estimate fallback, cache hits
# ---------------------------------------------------------------------------


def test_primary_model_call_reserves_and_settles_provider_usage(conn):
    env = Env(conn, {"model_call": (100, 500), "token": (100_000, 500_000)})
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"content": "investigation complete", "usage_tokens": 15}],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)

    out = agent.run("Investigate the order exception.")
    assert out.content == "investigation complete"
    assert model.invoke_count == 1

    token_state = env.state("token")
    assert token_state.used_amount == Decimal(15)
    assert token_state.committed_amount == Decimal(15)
    model_state = env.state("model_call")
    assert model_state.used_amount == Decimal(1)

    reservations = env.reservations()
    by_dim = {r["dimension"]: r for r in reservations}
    assert by_dim["token"]["measurement_source"] == "provider_report"
    assert Decimal(by_dim["token"]["actual_amount"]) == Decimal(15)
    assert by_dim["token"]["approximate"] is False
    assert by_dim["token"]["status"] == "COMMITTED"
    assert by_dim["model_call"]["measurement_source"] == "executor_report"
    assert by_dim["model_call"]["status"] == "COMMITTED"
    # budget identity is the run identity, not a job id
    assert env.ctx.budget_id == f"bg:{env.tenant}:{env.run}"
    assert all(env.run in r["idempotency_key"] for r in reservations)


def test_missing_usage_settles_estimate_fallback_never_zero(conn):
    env = Env(conn, {"model_call": (100, 500), "token": (100_000, 500_000)})
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"content": "done without usage", "usage_tokens": 0}],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)

    out = agent.run("Investigate without provider usage.")
    assert out.content == "done without usage"

    row = next(r for r in env.reservations() if r["dimension"] == "token")
    assert row["status"] == "COMMITTED"
    assert row["measurement_source"] == "estimate_fallback"
    assert row["approximate"] is True
    assert Decimal(row["actual_amount"]) == Decimal(512)


def test_cache_hit_settles_zero_cost_without_double_count(conn, tmp_path):
    env_a = Env(
        conn, {"model_call": (100, 500), "token": (100_000, 500_000)}
    )
    env_b = Env(
        conn, {"model_call": (100, 500), "token": (100_000, 500_000)},
        tenant=env_a.tenant, version=env_a.version,
    )
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"content": "cached answer", "usage_tokens": 42}],
    )
    model.cache_response = True
    model.cache_dir = str(tmp_path)

    runtime_a = AgnoBudgetRuntime(env_a.ctx, env_a.svc, principal_id="worker")
    agent_a = build_guarded_agno_agent(model=model, runtime=runtime_a)
    first = agent_a.run("Ask the cached question.")
    assert first.content == "cached answer"
    assert model.invoke_count == 1

    # second run (same tenant, its own run budget) hits the model cache
    runtime_b = AgnoBudgetRuntime(env_b.ctx, env_b.svc, principal_id="worker")
    agent_b = build_guarded_agno_agent(model=model, runtime=runtime_b)
    second = agent_b.run("Ask the cached question.")
    assert second.content == "cached answer"
    # provider is not called again
    assert model.invoke_count == 1

    token_rows = [
        r for r in env_b.reservations() if r["dimension"] == "token"
    ]
    assert len(token_rows) == 1
    assert token_rows[0]["measurement_source"] == "zero_cache_hit"
    assert Decimal(token_rows[0]["actual_amount"]) == Decimal(0)
    assert token_rows[0]["approximate"] is False
    model_rows = [
        r for r in env_b.reservations() if r["dimension"] == "model_call"
    ]
    assert model_rows[0]["measurement_source"] == "zero_cache_hit"
    # the tenant ledger only carries the first run's real usage
    states = env_a.svc.get_budget_states(
        tenant_id=env_a.tenant,
        run_id=env_a.run,
        policy_id=POLICY_ID,
        policy_version=env_a.version,
    )
    tenant_token = [
        s for s in states if s.scope_type == "tenant" and s.dimension == "token"
    ][0]
    assert tenant_token.used_amount == Decimal(42)

# ---------------------------------------------------------------------------
# tool seam: T4 -> budget ordering, settlement, T4 denial, budget denial
# ---------------------------------------------------------------------------


def _make_tool(recorder, lock=None):
    guard = lock or threading.Lock()

    def step_a_tool() -> str:
        with guard:
            recorder.append("executed")
        return json.dumps({"status": "ok", "step": "A"})

    step_a_tool.__name__ = "step_a_tool"
    step_a_tool.__doc__ = "T1 scenario step A (read-only evaluation tool)."
    return step_a_tool


def _make_authorize(env, registry, *, security_factory):
    def authorize(tool_id, args, run_context):
        security = security_factory()
        decision, _, _, _ = AuthorizationService(registry).authorize_tool_call(
            security, tool_id, args
        )
        # Harness-side decision evidence so the T4 -> budget ordering is
        # observable in the audit stream (read-only ALLOWs are unaudited by
        # the T4 core itself).
        registry.append_audit_event(
            tenant_id=security.tenant_id,
            run_id=security.request_id,
            kind="authorization_decision",
            payload={
                "tool_id": tool_id,
                "decision": "ALLOW" if decision.allowed else "DENY",
                "layer": decision.layer,
            },
        )
        if not decision.allowed:
            raise SecurityRejection(decision.layer, decision.reason or "refused")

    return authorize


def test_tool_call_guard_reserves_settles_and_orders_t4_before_budget(conn):
    env = Env(
        conn,
        {
            "model_call": (100, 500),
            "token": (100_000, 500_000),
            "tool_call": (10, 50),
            ("per_tool_call", "step_a_tool"): (5, 25),
        },
    )
    recorder: list = []
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[
            {"tool": ("step_a_tool", {})},
            {"content": "step A done", "usage_tokens": 9},
        ],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    registry = RunRegistry(conn)
    agent = build_guarded_agno_agent(
        model=model,
        runtime=runtime,
        tools=[_make_tool(recorder)],
        authorize=_make_authorize(
            env, registry,
            security_factory=lambda: _security(env.tenant, env.run),
        ),
    )

    out = agent.run("Run step A.")
    assert out.content == "step A done"
    assert recorder == ["executed"]

    reservations = env.reservations()
    by_dim = {r["dimension"]: r for r in reservations}
    assert by_dim["tool_call"]["status"] == "COMMITTED"
    assert by_dim["tool_call"]["measurement_source"] == "executor_report"
    assert by_dim["per_tool_call"]["status"] == "COMMITTED"
    assert env.state("tool_call").used_amount == Decimal(1)
    assert env.state("per_tool_call", tool="step_a_tool").used_amount == Decimal(1)

    # frozen order evidence: the T4 decision audit id precedes both budget
    # reservations for the run
    auth = env.audit_events("authorization_decision")
    reserved = env.audit_events("budget_reserved")
    assert auth and reserved
    tool_reserves = [
        r for r in reserved
        if r["payload"].get("dimension") in ("tool_call", "per_tool_call")
    ]
    assert tool_reserves
    assert all(a["id"] < min(r["id"] for r in tool_reserves) for a in auth)


def test_t4_denial_stops_run_and_never_reserves_budget(conn):
    env = Env(
        conn,
        {
            "model_call": (100, 500),
            "token": (100_000, 500_000),
            "tool_call": (10, 50),
        },
    )
    recorder: list = []

    def execute_refund(booking_id: str, refund_amount: float, currency: str,
                       reason: str, idempotency_key: str) -> str:
        recorder.append("executed")
        return json.dumps({"status": "ok"})

    execute_refund.__name__ = "execute_refund"
    effect_args = {
        "booking_id": "B-1",
        "refund_amount": 120.5,
        "currency": "USD",
        "reason": "simulated",
        "idempotency_key": f"{env.tenant}:refund:B-1",
    }
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"tool": ("execute_refund", effect_args)}],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    registry = RunRegistry(conn)
    agent = build_guarded_agno_agent(
        model=model,
        runtime=runtime,
        tools=[execute_refund],
        authorize=_make_authorize(
            env, registry,
            # no effect_operator role: frozen L3 role denial
            security_factory=lambda: _security(
                env.tenant, env.run, roles=("worker",)
            ),
        ),
    )

    # Agno surfaces StopAgentRun as a stopped run (no exception out of
    # Agent.run); the frozen requirement is: run stops, tool never executes,
    # and no budget reservation was admitted for the denied tool.
    out = agent.run("Try to refund without the required role.")
    assert recorder == []
    assert str(out.content) == ""

    reservations = env.reservations()
    assert all(r["dimension"] != "tool_call" for r in reservations)
    assert env.audit_events("budget_denied") == []
    rejected = env.audit_events("security_rejected")
    assert any(e["payload"].get("layer") == "L3" for e in rejected)
    decisions = env.audit_events("authorization_decision")
    assert any(d["payload"].get("decision") == "DENY" for d in decisions)


def test_tool_budget_exhaustion_denies_before_side_effects(conn):
    env = Env(
        conn,
        {
            "model_call": (100, 500),
            "token": (100_000, 500_000),
            "tool_call": (1, 10),
            ("per_tool_call", "step_a_tool"): (1, 10),
        },
    )
    recorder: list = []
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")

    def fresh_agent(model_id):
        model = _ScriptedModel(
            model_id=model_id,
            script=[{"tool": ("step_a_tool", {})}],
        )
        return build_guarded_agno_agent(
            model=model,
            runtime=runtime,
            tools=[_make_tool(recorder)],
        )

    first = fresh_agent("t6-scripted-1")
    first.run("First tool call.")
    assert recorder == ["executed"]

    second = fresh_agent("t6-scripted-2")
    # Agno surfaces the typed StopAgentRun denial as a stopped run; the
    # frozen requirement is that the underlying tool never executes again
    # and the denial is audited with the frozen reason code.
    out = second.run("Second tool call must be denied.")
    assert recorder == ["executed"]
    assert str(out.content) == ""

    denial = [
        e for e in env.audit_events("budget_denied")
        if e["payload"].get("reason") == "TOOL_CALL_BUDGET_EXHAUSTED"
    ]
    assert denial

# ---------------------------------------------------------------------------
# exhaustion semantics: model seam denial never triggers provider fallback
# ---------------------------------------------------------------------------


def test_model_budget_exhaustion_raises_typed_and_skips_fallback(conn):
    env = Env(
        conn,
        {
            "model_call": (1, 10),
            "token": (100_000, 500_000),
        },
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")

    from agno.models.fallback import FallbackConfig

    primary_1 = _ScriptedModel(
        model_id="t6-primary-a",
        script=[{"content": "first run ok", "usage_tokens": 7}],
    )
    agent_1 = build_guarded_agno_agent(model=primary_1, runtime=runtime)
    agent_1.run("First call consumes the model_call budget.")

    fallback = _ScriptedModel(
        model_id="t6-fallback",
        script=[{"content": "fallback should never run", "usage_tokens": 5}],
    )
    primary_2 = _ScriptedModel(
        model_id="t6-primary-b",
        script=[{"content": "denied before provider", "usage_tokens": 9}],
    )
    agent_2 = build_guarded_agno_agent(
        model=primary_2,
        runtime=runtime,
        fallback_config=FallbackConfig(on_error=[fallback]),
    )
    # Agno surfaces the typed seam denial as a failed run output (never a
    # provider error); it must NOT trigger provider fallback or model retry.
    out = agent_2.run("Second call must be denied at the seam.")
    assert "model_call budget exhausted" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")
    # neither the second primary nor the fallback reached the provider
    assert primary_2.invoke_count == 0
    assert fallback.invoke_count == 0

    # direct seam evidence: the wrapper raises the typed, harness-defined
    # BudgetExhausted (never a ModelProviderError) before any provider call
    with pytest.raises(BudgetExhausted) as excinfo:
        agent_2.model.response(messages=[], run_response=None)
    assert excinfo.value.code == "MODEL_CALL_BUDGET_EXHAUSTED"

    denial = [
        e for e in env.audit_events("budget_denied")
        if e["payload"].get("reason") == "MODEL_CALL_BUDGET_EXHAUSTED"
    ]
    assert denial


def test_token_budget_exhaustion_denies_before_provider(conn):
    env = Env(
        conn,
        {"model_call": (100, 500), "token": (100, 500)},
    )
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"content": "never reached", "usage_tokens": 5}],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)

    out = agent.run("Token estimate exceeds the token budget.")
    assert "token budget exhausted" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")
    assert model.invoke_count == 0
    rows = env.reservations()
    assert all(r["dimension"] != "token" for r in rows)
    assert all(
        r["status"] == "RELEASED"
        for r in rows
        if r["dimension"] == "model_call"
    )
    denial = [
        e for e in env.audit_events("budget_denied")
        if e["payload"].get("reason") == "TOKEN_BUDGET_EXHAUSTED"
    ]
    assert denial


# ---------------------------------------------------------------------------
# fallback + retry: every fallback model is wrapped and metered
# ---------------------------------------------------------------------------


def test_fallback_models_are_wrapped_metered_and_primary_unknown(conn):
    env = Env(
        conn,
        {
            "model_call": (100, 500),
            "token": (100_000, 500_000),
            "retry": (5, 25),
        },
    )
    from agno.models.fallback import FallbackConfig

    primary = _ScriptedModel(
        model_id="t6-primary",
        script=[{"error": "provider unavailable"}],
    )
    fallback = _ScriptedModel(
        model_id="t6-fallback",
        script=[{"content": "fallback answered", "usage_tokens": 21}],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(
        model=primary,
        runtime=runtime,
        fallback_config=FallbackConfig(on_error=[fallback]),
    )

    out = agent.run("Call something that fails over.")
    assert out.content == "fallback answered"
    assert primary.invoke_count == 1
    assert fallback.invoke_count == 1

    rows = env.reservations()
    primary_rows = [
        r for r in rows if r["operation_id"].startswith(
            f"model-call|t6-primary|"
        )
    ]
    fallback_rows = [
        r for r in rows if r["operation_id"].startswith(
            f"model-call|t6-fallback|"
        )
    ]
    assert primary_rows and all(r["status"] == "UNKNOWN" for r in primary_rows)
    assert fallback_rows and all(r["status"] == "COMMITTED" for r in fallback_rows)
    assert any(
        r["dimension"] == "token" and r["measurement_source"] == "provider_report"
        and Decimal(r["actual_amount"]) == Decimal(21)
        for r in fallback_rows
    )
    # fallback attempt reserves the retry dimension (attempt 1)
    retry_rows = [r for r in rows if r["dimension"] == "retry"]
    assert retry_rows and retry_rows[0]["status"] == "COMMITTED"
    assert env.state("retry").used_amount == Decimal(1)

# ---------------------------------------------------------------------------
# UNKNOWN outcome, recovery job, queue retry, worker crash
# ---------------------------------------------------------------------------


def test_provider_failure_marks_unknown_and_recovery_sweep_settles(conn):
    env = Env(
        conn,
        {"model_call": (100, 500), "token": (100_000, 500_000)},
    )
    model = _ScriptedModel(
        model_id="t6-primary",
        script=[{"error": "provider outage"}],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)

    out = agent.run("Interrupted provider call.")
    assert "provider outage" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")

    rows = env.reservations()
    assert rows and all(r["status"] == "UNKNOWN" for r in rows)
    assert all(r["measurement_source"] == "unknown_keep_estimate" for r in rows)

    # queue/worker recovery re-resolves the SAME (tenant_id, run_id) budget
    recovery_svc = BudgetService(connect())
    try:
        recovery = AgnoBudgetRecovery(
            recovery_svc, policy_id=POLICY_ID, policy_version=env.version
        )
        result = recovery.recover(
            tenant_id=env.tenant, run_id=env.run, sweep_after_seconds=0
        )
    finally:
        recovery_svc.close()
    assert result["budget_id"] == env.ctx.budget_id
    assert len(result["swept_unknowns"]) == len(rows)

    rows = env.reservations()
    assert all(r["status"] == "COMMITTED" for r in rows)
    assert all(r["approximate"] is True for r in rows)
    token_row = next(r for r in rows if r["dimension"] == "token")
    assert Decimal(token_row["actual_amount"]) == Decimal(512)
    assert env.state("token").used_amount == Decimal(512)


def test_queue_retry_replays_same_reservations_idempotently(conn):
    env = Env(
        conn,
        {"model_call": (1000, 5000), "token": (100_000, 500_000)},
    )
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"content": "same answer", "usage_tokens": 33}],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent_1 = build_guarded_agno_agent(model=model, runtime=runtime)
    agent_1.run("Queue attempt 1.")

    rows_1 = env.reservations()
    reserved_audit_1 = len(env.audit_events("budget_reserved"))

    # queue retry: fresh agent, NEW owner token, same (tenant_id, run_id)
    runtime_2 = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    model_2 = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"content": "same answer", "usage_tokens": 33}],
    )
    agent_2 = build_guarded_agno_agent(model=model_2, runtime=runtime_2)
    agent_2.run("Queue attempt 2 replays the same logical calls.")

    rows_2 = env.reservations()
    assert len(rows_2) == len(rows_1)
    reserved_audit_2 = len(env.audit_events("budget_reserved"))
    assert reserved_audit_2 == reserved_audit_1


class _LeakyRuntime(AgnoBudgetRuntime):
    """Fault injection: metering cannot persist settlements (worker crash)."""

    def _settle_reservations(self, entries, *, detail):
        raise BudgetError("budget_metering_failed", "simulated metering outage")


def test_worker_crash_recovery_rebinds_same_budget_identity(conn):
    env = Env(
        conn,
        {"model_call": (100, 500), "token": (100_000, 500_000)},
    )
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"content": "worker died after provider call", "usage_tokens": 17}],
    )
    runtime = _LeakyRuntime(
        env.ctx, env.svc, principal_id="worker", owner_ttl_seconds=0.5
    )
    agent = build_guarded_agno_agent(model=model, runtime=runtime)

    # Agno surfaces the fail-closed metering error as a failed run output.
    out = agent.run("Worker crashes before metering persists.")
    assert "metering" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")

    rows = env.reservations()
    assert rows and all(r["status"] == "RESERVED" for r in rows)
    # budget identity before recovery
    assert env.ctx.budget_id == f"bg:{env.tenant}:{env.run}"

    time.sleep(0.7)  # owner lease expires; simulate worker restart delay
    recovery_svc = BudgetService(connect())
    try:
        recovery = AgnoBudgetRecovery(
            recovery_svc, policy_id=POLICY_ID, policy_version=env.version
        )
        result = recovery.recover(
            tenant_id=env.tenant, run_id=env.run
        )
    finally:
        recovery_svc.close()

    # same budget identity after restart/recovery/deployment affinity move
    assert result["budget_id"] == env.ctx.budget_id
    assert len(result["reclaimed_leases"]) == len(rows)
    assert len(result["swept_unknowns"]) == len(rows)
    rows = env.reservations()
    assert all(r["status"] == "COMMITTED" for r in rows)
    assert all(r["approximate"] is True for r in rows)


def test_metering_persistence_failure_fails_closed_and_keeps_unknown(conn):
    env = Env(
        conn,
        {"model_call": (100, 500), "token": (100_000, 500_000)},
    )
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"content": "provider ok", "usage_tokens": 11}],
    )

    class _BrokenSettleService(BudgetService):
        def settle(self, reservation, **kwargs):
            raise BudgetError("budget_metering_failed", "settlement insert failed")

    broken_svc = _BrokenSettleService(connect())
    runtime = AgnoBudgetRuntime(env.ctx, broken_svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)

    out = agent.run("Provider succeeded but metering could not persist.")
    assert "budget_metering_failed" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")

    # holds never settle as zero; the best-effort UNKNOWN keeps the estimate
    rows = env.reservations()
    assert rows and all(r["status"] == "UNKNOWN" for r in rows)
    assert all(
        Decimal(r["estimated_amount"]) > 0 and r["actual_amount"] is None
        for r in rows
    )
    broken_svc.close()

# ---------------------------------------------------------------------------
# fail-closed preconditions and concurrency
# ---------------------------------------------------------------------------


def test_missing_principal_fails_closed_before_any_work(conn):
    env = Env(
        conn,
        {"model_call": (100, 500), "token": (100_000, 500_000)},
    )
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"content": "never reached"}],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id=None)
    agent = build_guarded_agno_agent(model=model, runtime=runtime)

    out = agent.run("No server-issued principal.")
    assert "missing server-issued principal" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")
    assert model.invoke_count == 0
    assert env.reservations() == []
    rejected = env.audit_events("budget_context_rejected")
    assert any(
        e["payload"].get("reason") == "missing_principal"
        for e in rejected
    )


def test_missing_budget_context_fails_closed_before_any_work(conn):
    env = Env(
        conn,
        {"model_call": (100, 500), "token": (100_000, 500_000)},
    )
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"content": "never reached"}],
    )
    runtime = AgnoBudgetRuntime(None, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)

    out = agent.run("No budget context.")
    assert "budget context missing" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")
    assert model.invoke_count == 0
    assert env.reservations() == []


def test_async_model_seam_reserves_and_settles(conn):
    import asyncio

    env = Env(
        conn,
        {"model_call": (100, 500), "token": (100_000, 500_000)},
    )
    model = _ScriptedModel(
        model_id="t6-scripted-primary",
        script=[{"content": "async answer", "usage_tokens": 19}],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)

    out = asyncio.run(agent.arun("Async investigation."))
    assert out.content == "async answer"

    token_row = next(
        r for r in env.reservations() if r["dimension"] == "token"
    )
    assert token_row["status"] == "COMMITTED"
    assert token_row["measurement_source"] == "provider_report"
    assert Decimal(token_row["actual_amount"]) == Decimal(19)


def test_multi_run_concurrency_shares_tenant_budget(conn):
    env_a = Env(
        conn,
        {"model_call": (100, 2), "token": (100_000, 500_000)},
    )
    env_b = Env(
        conn,
        {"model_call": (100, 2), "token": (100_000, 500_000)},
        tenant=env_a.tenant, version=env_a.version,
    )
    barrier = threading.Barrier(2)

    def run_one(env):
        service = BudgetService(connect())
        try:
            runtime = AgnoBudgetRuntime(
                env.ctx, service, principal_id="worker"
            )
            model = _ScriptedModel(
                model_id="t6-scripted-primary",
                script=[{"content": "concurrent ok", "usage_tokens": 5}],
            )
            agent = build_guarded_agno_agent(model=model, runtime=runtime)
            barrier.wait()
            out = agent.run("Concurrent run.")
            return out.content
        finally:
            service.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(run_one, env) for env in (env_a, env_b)
        ]
        results = [f.result(timeout=60) for f in futures]
    assert results == ["concurrent ok", "concurrent ok"]

    # tenant-scope ledger carried BOTH runs under one tenant budget
    states = env_a.svc.get_budget_states(
        tenant_id=env_a.tenant,
        run_id=env_a.run,
        policy_id=POLICY_ID,
        policy_version=env_a.version,
    )
    tenant_states = [
        s for s in states if s.scope_type == "tenant"
        and s.dimension == "model_call"
    ]
    assert tenant_states and tenant_states[0].used_amount == Decimal(2)
