"""T6FP-W3 audit-only tests: cost binding + builder-completeness + tool-hook
hold lifecycle.

Evidence for findings T6FP-W3-006 (cost interface), T6FP-W3-007
(parser_model/output_model bypass the guarded seam) and T6FP-W3-008
(StopAgentRun raised inside the guarded chain leaves the tool hold RESERVED
until the sweep over-charges a tool that never executed).
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from atlas_eval.agno_budget import AgnoBudgetRuntime, build_guarded_agno_agent
from atlas_eval.budget import BudgetPolicy, BudgetService, _SERVER_TOKEN
from atlas_eval.pg import HARNESS_SCHEMA, connect, ensure_harness_schema

pytest.importorskip("agno", reason="agno 3.3.2 runtime required")

from agno.exceptions import StopAgentRun  # noqa: E402
from agno.metrics import MessageMetrics  # noqa: E402
from agno.models.base import Model  # noqa: E402
from agno.models.response import ModelResponse  # noqa: E402

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")
POLICY_ID = "t6-w3-audit-cost"


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        connect().close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _pg_available(), reason="real PostgreSQL required for W3 audit evidence"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class _ToolModel(Model):
    """Scripted model: emits one tool call, then final content."""

    id: str = "t6-w3-gap-model"
    model_id: str = "t6-w3-gap-model"
    tool_name: str = "audit_tool"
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
        new = object.__new__(type(self))
        new.__dict__.update(self.__dict__)
        return new

    def invoke(self, messages=None, **kwargs) -> ModelResponse:
        with self._lock:
            n = self._shared.get("count", 0)
            self._shared["count"] = n + 1
        tool_results = [m for m in (messages or []) if getattr(m, "role", None) == "tool"]
        if not tool_results:
            return ModelResponse(
                role="assistant",
                content=None,
                tool_calls=[{
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": self.tool_name,
                        "arguments": json.dumps({}),
                    },
                }],
            )
        return ModelResponse(
            role="assistant",
            content="done",
            response_usage=MessageMetrics(input_tokens=5, output_tokens=5, total_tokens=10),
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


@dataclass
class _CountingModel(Model):
    id: str = "t6-w3-count-model"
    model_id: str = "t6-w3-count-model"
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
        new = object.__new__(type(self))
        new.__dict__.update(self.__dict__)
        return new

    def invoke(self, messages=None, **kwargs) -> ModelResponse:
        with self._lock:
            self._shared["count"] = self._shared.get("count", 0) + 1
        return ModelResponse(
            role="assistant",
            content='{"answer": "structured"}',
            response_usage=MessageMetrics(input_tokens=5, output_tokens=5, total_tokens=10),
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
    def __init__(self, conn, dims) -> None:
        self.conn = conn
        self.tenant = f"t6w3cost-{uuid.uuid4().hex[:10]}"
        self.run = f"t6w3costrun-{uuid.uuid4().hex[:10]}"
        self.version = f"v-{uuid.uuid4().hex[:10]}"
        self.svc = BudgetService(conn)
        policies: list[BudgetPolicy] = []
        for dimension, (run_limit, tenant_limit) in dims.items():
            est = 1 if dimension != "token" else 512
            if dimension == "cost":
                est = 100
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
                        tool_id=None,
                        token=_SERVER_TOKEN,
                    )
                )
        self.svc.ensure_policies(policies)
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
        self.ctx = self.svc.create_budget_context(
            tenant_id=self.tenant,
            run_id=self.run,
            policy_id=POLICY_ID,
            policy_version=self.version,
            principal_id="controller",
        )

    def reservations(self) -> list[dict]:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            cur.execute(
                f"SELECT dimension, tool_id, status, estimated_amount,"
                f" actual_amount, measurement_source, approximate, operation_id "
                f"FROM {HARNESS_SCHEMA}.budget_reservations "
                f"WHERE tenant_id = %s AND run_id = %s "
                f"ORDER BY created_at, reservation_id",
                (self.tenant, self.run),
            )
            cols = [
                "dimension", "tool_id", "status", "estimated_amount",
                "actual_amount", "measurement_source", "approximate",
                "operation_id",
            ]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def expire_leases(self, *, status: str = "RESERVED") -> None:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            self.conn.execute(
                f"UPDATE {HARNESS_SCHEMA}.budget_reservations "
                f"SET owner_expires_at = now() - interval '1 second' "
                f"WHERE tenant_id = %s AND run_id = %s AND status = %s",
                (self.tenant, self.run, status),
            )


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
# T6FP-W3-006: cost dimension interface + price-version binding (W1 core)
# ---------------------------------------------------------------------------


def test_audit_cost_reserve_requires_price_version_and_binds(conn):
    """Cost is design-supported in the W1 core only: reserve/settle without a
    price_version is refused; the price_version is bound on the reservation
    and a replay under a different price_version conflicts. No runtime path
    (agno_budget or deepagents) ever reserves cost, and no price catalog
    exists: real-cost claims are NOT_VERIFIABLE."""
    env = Env(conn, {"cost": (10_000, 50_000)})
    from atlas_eval.budget import BudgetError

    # 1. reserve without price_version -> refused
    with pytest.raises(BudgetError, match="price_version"):
        env.svc.reserve(
            env.ctx,
            dimension="cost",
            operation_id="cost-op-1",
            idempotency_key="audit-cost-1",
            owner_token="w3-audit",
            principal_id="worker",
        )

    # 2. reserve with price_version -> bound on the reservation
    res = env.svc.reserve(
        env.ctx,
        dimension="cost",
        operation_id="cost-op-2",
        idempotency_key="audit-cost-2",
        owner_token="w3-audit",
        principal_id="worker",
        price_version="catalog-2026Q1",
    )
    assert res.price_version == "catalog-2026Q1"

    # 3. settle without an explicit price_version -> falls back to the
    #    reservation binding (price-version traceability preserved)
    env.svc.settle(
        res,
        measurement_source="executor_report",
        actual_amount=250,
    )
    row = next(r for r in env.reservations() if r["dimension"] == "cost")
    assert row["status"] == "COMMITTED"

    # 4. replay under a DIFFERENT price_version -> idempotency conflict
    with pytest.raises(BudgetError) as excinfo:
        env.svc.reserve(
            env.ctx,
            dimension="cost",
            operation_id="cost-op-2",
            idempotency_key="audit-cost-2",
            owner_token="w3-audit-2",
            principal_id="worker",
            price_version="catalog-2026Q2",
        )
    assert excinfo.value.code == "budget_idempotency_conflict"


# ---------------------------------------------------------------------------
# T6FP-W3-007: parser_model / output_model bypass the guarded seam
# ---------------------------------------------------------------------------


def test_audit_parser_model_bypasses_budget_seam(conn):
    """build_guarded_agno_agent wraps only `model`: a parser_model supplied to
    the Agent runs OUTSIDE the budget seam (no reservation, no metering)."""
    from pydantic import BaseModel

    class Answer(BaseModel):
        answer: str

    env = Env(conn, {"model_call": (1000, 5000), "token": (1_000_000, 5_000_000)})
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    primary = _CountingModel(model_id="t6-w3-count-primary")
    parser = _CountingModel(model_id="t6-w3-count-parser")
    agent = build_guarded_agno_agent(
        model=primary,
        runtime=runtime,
        parser_model=parser,
        output_schema=Answer,
    )
    out = agent.run("Structured run.")
    assert str(getattr(out, "status", "")) not in ("ERROR", "RunStatus.error")
    assert primary.invoke_count == 1
    # FINDING: the parser model really executed a provider call...
    assert parser.invoke_count == 1
    # ...but only the PRIMARY model's call was metered.
    ops = [r["operation_id"] for r in env.reservations()]
    assert any("t6-w3-count-primary" in op for op in ops)
    assert not any("t6-w3-count-parser" in op for op in ops)


# ---------------------------------------------------------------------------
# T6FP-W3-008: StopAgentRun from the guarded chain leaks a RESERVED hold
# ---------------------------------------------------------------------------


def test_audit_stop_agent_run_from_chain_leaves_hold_reserved(conn):
    """A composed hook raising StopAgentRun inside the guarded chain stops the
    run, but the budget hook never settles/releases/marks the tool hold: it
    stays RESERVED until the lease sweep commits it at estimate (over-charge
    for a tool that never executed)."""
    executed = []

    def denying_hook(name=None, func=None, args=None, **_):
        # Composed hook placed INSIDE the budget hook chain (T5-like denial).
        return func(**dict(args or {})) if False else (_ for _ in ()).throw(
            StopAgentRun("denied by composed hook")
        )

    def audit_tool() -> str:
        executed.append(1)
        return "executed"

    env = Env(conn, {
        "model_call": (1000, 5000),
        "token": (1_000_000, 5_000_000),
        "tool_call": (1000, 5000),
    })
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    model = _ToolModel(model_id="t6-w3-gap-model")
    agent = build_guarded_agno_agent(
        model=model,
        runtime=runtime,
        tools=[audit_tool],
        tool_hooks=[denying_hook],
    )
    out = agent.run("Run the tool.")
    # Agno treats StopAgentRun as a graceful stop (run completes), but the
    # underlying tool never executed.
    assert not executed

    tool_rows = [
        r for r in env.reservations()
        if r["dimension"] == "tool_call" or r["dimension"] == "per_tool_call"
    ]
    assert tool_rows, "tool hold was created by the budget hook"
    # FINDING: the hold stays RESERVED (no settle/release/mark_unknown).
    assert all(r["status"] == "RESERVED" for r in tool_rows)
    assert all(r["actual_amount"] is None for r in tool_rows)

    # Conservative sweep later commits the estimate: over-charge for a tool
    # that never executed (fail-closed direction, but the leak is real).
    env.expire_leases()
    env.svc.reclaim_expired_leases(tenant_id=env.tenant, run_id=env.run)
    env.svc.sweep_unknown(tenant_id=env.tenant, run_id=env.run)
    tool_rows = [
        r for r in env.reservations()
        if r["dimension"] == "tool_call" or r["dimension"] == "per_tool_call"
    ]
    assert all(r["status"] == "COMMITTED" and r["approximate"] is True for r in tool_rows)
