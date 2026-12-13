"""T6 Formal Preflight W2 -- audit-only DeepAgents/LangGraph runtime probes.

Independent audit evidence over the REAL runtime path (real compiled graph +
real ``BudgetGuardMiddleware`` + real PostgreSQL). These tests are NOT part of
the formal suite; they pin observed behavior for audit findings T6FP-W2-*.

Reuse of harness helpers from tests/test_t6_deepagents_budget.py is
intentional: the audited fixtures are the exact ones the formal suite runs.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from decimal import Decimal

import pytest

from test_t6_deepagents_budget import (  # noqa: F401
    DEFAULT_RUN_LIMITS,
    DEFAULT_TENANT_LIMITS,
    DSN,
    USAGE,
    BudgetEnv,
    _events,
    _lookup_tool,
    _scripted_model,
    _tool_call,
)

from atlas_eval.adapters.deepagents_langgraph import (
    build_deepagents_graph,
    in_memory_checkpointer,
)
from atlas_eval.budget import BudgetExhausted, BudgetPolicy, BudgetService, _SERVER_TOKEN
from atlas_eval.budget_integration import BudgetGuardMiddleware, BudgetRuntime
from atlas_eval.pg import HARNESS_SCHEMA

POLICY_ID = "t6fp-w2-audit"


# ---------------------------------------------------------------------------
# fixtures (mirror the audited module's PostgreSQL fixtures)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def _audit_schema():
    from atlas_eval.pg import connect, ensure_harness_schema

    c = connect()
    ensure_harness_schema(c)
    c.close()


@pytest.fixture()
def conn(_audit_schema):
    from atlas_eval.pg import connect

    c = connect()
    yield c
    if c.info.transaction_status != 0:
        c.rollback()
    c.close()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _fresh_env(conn, run_limits=None, tenant_limits=None):
    return BudgetEnv(
        conn,
        run_limits or DEFAULT_RUN_LIMITS,
        tenant_limits or DEFAULT_TENANT_LIMITS,
    )


def _policy(version, dimension, scope, limit, *, tool=None):
    return BudgetPolicy(
        policy_id=POLICY_ID,
        policy_version=version,
        dimension=dimension,
        scope=scope,
        unit=dimension,
        limit_value=Decimal(limit),
        estimate_kind="fixed",
        estimate_value=Decimal(1),
        tool_id=tool,
        token=_SERVER_TOKEN,
    )


class TupleKeyEnv:
    """BudgetEnv variant whose limit dicts may use (dimension, tool) keys."""

    def __init__(self, conn, run_limits, tenant_limits):
        self.conn = conn
        self.tenant = f"t6fpw2-{uuid.uuid4().hex[:10]}"
        self.run = f"run-{uuid.uuid4().hex[:10]}"
        self.version = f"v-{uuid.uuid4().hex[:10]}"
        self.svc = BudgetService(conn)
        policies = []
        for key, limit in run_limits.items():
            dimension, tool = (
                key if isinstance(key, tuple) else (key, None)
            )
            policies.append(
                _policy(self.version, dimension, "run", limit, tool=tool)
            )
        for key, limit in tenant_limits.items():
            dimension, tool = (
                key if isinstance(key, tuple) else (key, None)
            )
            policies.append(
                _policy(self.version, dimension, "tenant", limit, tool=tool)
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
                f"VALUES (%s, %s, 'langgraph', 'running')",
                (self.run, self.tenant),
            )
        self.svc.create_budget_context(
            tenant_id=self.tenant,
            run_id=self.run,
            policy_id=POLICY_ID,
            policy_version=self.version,
            principal_id="controller",
        )

    def runtime(self) -> BudgetRuntime:
        return BudgetRuntime(
            dsn=DSN,
            policy_id=POLICY_ID,
            policy_version=self.version,
            principal_id="worker",
        )

    def guard(self, runtime) -> BudgetGuardMiddleware:
        return BudgetGuardMiddleware(runtime, estimates={"token": 3})

    def reservation_rows(self) -> list:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            cur.execute(
                f"SELECT dimension, status, tool_id, estimated_amount, "
                f"actual_amount FROM {HARNESS_SCHEMA}.budget_reservations "
                f"WHERE tenant_id = %s AND run_id = %s ORDER BY reservation_id",
                (self.tenant, self.run),
            )
            return [
                dict(zip(
                    ["dimension", "status", "tool_id", "estimated_amount",
                     "actual_amount"],
                    row,
                ))
                for row in cur.fetchall()
            ]

    def _states(self):
        return self.svc.get_budget_states(
            tenant_id=self.tenant,
            run_id=self.run,
            policy_id=POLICY_ID,
            policy_version=self.version,
        )

    def run_state(self, dimension, tool=None):
        matches = [
            s for s in self._states()
            if s.dimension == dimension and s.scope_type == "run"
            and (s.tool_id or None) == (tool or None)
        ]
        assert matches, f"missing run state for {dimension}/{tool}"
        return matches[0]


def _statuses(rows, dimension):
    return sorted(r["status"] for r in rows if r["dimension"] == dimension)


# ---------------------------------------------------------------------------
# probes
# ---------------------------------------------------------------------------


def test_audit_parallel_tool_calls_and_forged_args_ignored(conn):
    """W2 probe (PASS): parallel tool calls in ONE model turn each get their
    own guarded reservation, and tenant/run identity smuggled through tool
    args never changes the server-resolved budget context."""
    env = _fresh_env(conn)
    runtime = env.runtime()
    lookup, counter = _lookup_tool()
    model = _scripted_model(
        [
            {
                "tool_calls": [
                    _tool_call(
                        "lookup", "p-1",
                        {"q": "a", "tenant_id": "forged-tenant",
                         "run_id": "forged-run"},
                    ),
                    _tool_call("lookup", "p-2", {"q": "b"}),
                ]
            },
            {"content": "done"},
        ],
        usage=USAGE,
    )
    graph = build_deepagents_graph(
        model=model,
        tools=[lookup],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    out = runtime.invoke(
        graph,
        {"messages": [{"role": "user", "content": "investigate"}]},
        tenant_id=env.tenant,
        run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}"}},
    )
    runtime.close()

    assert out["messages"][-1].content == "done"
    assert counter["executions"] == 2  # both parallel calls executed
    rows = env.reservation_rows()
    assert _statuses(rows, "tool_call") == ["COMMITTED", "COMMITTED"]
    assert env.run_state("tool_call").used_amount == Decimal(2)
    # forged identity was ignored: reservations resolve under the REAL
    # tenant/run (queried here) and nothing was denied
    assert env.audit_count("budget_denied") == 0


def test_audit_subagent_tool_call_guarded(conn):
    """W2 probe (PASS): a declarative sub-agent's OWN model calls and tool
    executions are guarded by the same middleware instance on the same run
    budget (parent task call + sub lookup + parent/sub model calls)."""
    env = _fresh_env(conn)
    runtime = env.runtime()
    lookup, counter = _lookup_tool()
    parent_model = _scripted_model(
        [
            {
                "tool_calls": [
                    _tool_call(
                        "task", "call-task",
                        {"description": "delegate", "subagent_type": "worker"},
                    )
                ]
            },
            {"content": "parent done"},
        ],
        usage=USAGE,
    )
    sub_model = _scripted_model(
        [
            {"tool_calls": [_tool_call("lookup", "sub-call-1", {"q": "s"})]},
            {"content": "sub done"},
        ],
        usage=USAGE,
    )
    graph = build_deepagents_graph(
        model=parent_model,
        tools=[],
        checkpointer=in_memory_checkpointer(),
        subagents=[{
            "name": "worker",
            "description": "evaluation worker",
            "model": sub_model,
            "tools": [lookup],
        }],
        budget_middleware=[env.guard(runtime)],
    )
    out = runtime.invoke(
        graph,
        {"messages": [{"role": "user", "content": "go"}]},
        tenant_id=env.tenant,
        run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}"}},
    )
    runtime.close()

    assert out["messages"][-1].content == "parent done"
    assert counter["executions"] == 1  # sub-agent tool executed, guarded
    rows = env.reservation_rows()
    # 2 parent model calls + 2 sub model calls; matching token reservations;
    # 2 tool calls (parent `task` delegation + sub-agent `lookup`)
    assert _statuses(rows, "model_call") == ["COMMITTED"] * 4
    assert _statuses(rows, "token") == ["COMMITTED"] * 4
    assert _statuses(rows, "tool_call") == ["COMMITTED", "COMMITTED"]
    assert env.run_state("model_call").used_amount == Decimal(4)
    assert env.run_state("tool_call").used_amount == Decimal(2)
    # NOTE (T6FP-W2-005): tool_call rows/events carry tool_id=None by design;
    # per-tool attribution only exists when a per_tool_call policy exists.
    tool_rows = [r for r in rows if r["dimension"] == "tool_call"]
    assert all(r["tool_id"] is None for r in tool_rows)


def test_audit_builtin_filesystem_tool_guarded(conn):
    """W2 probe (PASS): the built-in FilesystemMiddleware tool (read_file)
    also passes through wrap_tool_call (reserved BEFORE execution, settled
    after the tool outcome)."""
    env = _fresh_env(conn)
    runtime = env.runtime()
    model = _scripted_model(
        [
            {
                "tool_calls": [
                    _tool_call(
                        "read_file", "rf-1",
                        {"file_path": "pyproject.toml"},
                    )
                ]
            },
            {"content": "done"},
        ],
        usage=USAGE,
    )
    graph = build_deepagents_graph(
        model=model,
        tools=[],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    out = runtime.invoke(
        graph,
        {"messages": [{"role": "user", "content": "read something"}]},
        tenant_id=env.tenant,
        run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}"}},
    )
    runtime.close()

    assert out["messages"][-1].content == "done"
    rows = env.reservation_rows()
    assert _statuses(rows, "tool_call") == ["COMMITTED"]
    reserved_events = [
        e for e in _events(runtime, "budget_reserved")
        if e["dimension"] == "tool_call"
    ]
    assert reserved_events, "read_file call was never reserved"
    assert any(
        getattr(m, "type", "") == "tool" for m in out["messages"]
    ), "read_file was never dispatched"


def test_audit_distinct_invocation_identical_messages_reuses_reservation(
    conn,
):
    """W2 probe (finding T6FP-W2-002): two DISTINCT graph invocations of the
    same run with identical initial message content (fresh threads) share ONE
    model-seam logical key; the second provider call executes but is NOT
    counted (no new reservation; the replay settlement is silently accepted)."""
    env = _fresh_env(conn)
    runtime = env.runtime()
    model_a = _scripted_model([{"content": "done-a"}], usage=USAGE)
    model_b = _scripted_model([{"content": "done-b"}], usage=USAGE)
    graph_a = build_deepagents_graph(
        model=model_a, tools=[],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    graph_b = build_deepagents_graph(
        model=model_b, tools=[],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    out_a = runtime.invoke(
        graph_a,
        {"messages": [{"role": "user", "content": "investigate"}]},
        tenant_id=env.tenant, run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}-a"}},
    )
    out_b = runtime.invoke(
        graph_b,
        {"messages": [{"role": "user", "content": "investigate"}]},
        tenant_id=env.tenant, run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}-b"}},
    )
    runtime.close()

    assert out_a["messages"][-1].content == "done-a"
    assert out_b["messages"][-1].content == "done-b"
    # the provider was really called twice...
    assert model_a.calls == 1
    assert model_b.calls == 1
    rows = env.reservation_rows()
    # ...but only ONE model_call/token reservation exists (2nd call uncounted)
    assert _statuses(rows, "model_call") == ["COMMITTED"]
    assert _statuses(rows, "token") == ["COMMITTED"]
    assert env.run_state("model_call").used_amount == Decimal(1)


def test_audit_async_parallel_tool_calls(conn):
    """W2 probe (PASS): two parallel tool calls dispatched by the async graph
    are each guarded on the same run budget (the guard's DB work is fully
    synchronous between awaits, so no interleaving occurs on the thread-local
    connection)."""
    env = _fresh_env(conn)
    runtime = env.runtime()
    lookup, counter = _lookup_tool()
    model = _scripted_model(
        [
            {
                "tool_calls": [
                    _tool_call("lookup", "ap-1", {"q": "a"}),
                    _tool_call("lookup", "ap-2", {"q": "b"}),
                ]
            },
            {"content": "done"},
        ],
        usage=USAGE,
    )
    graph = build_deepagents_graph(
        model=model,
        tools=[lookup],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    out = asyncio.run(runtime.ainvoke(
        graph,
        {"messages": [{"role": "user", "content": "investigate"}]},
        tenant_id=env.tenant, run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}"}},
    ))
    runtime.close()

    assert out["messages"][-1].content == "done"
    assert counter["executions"] == 2
    rows = env.reservation_rows()
    assert _statuses(rows, "tool_call") == ["COMMITTED", "COMMITTED"]
    assert env.run_state("tool_call").used_amount == Decimal(2)


def test_audit_per_tool_call_dimension_enforced_on_da_path(conn):
    """W2 probe: server per_tool_call policy for a named tool is enforced
    through the DeepAgents tool seam (finding T6FP-W2-004 evidence: the
    refused call leaks a RESERVED tool_call hold)."""
    env = TupleKeyEnv(
        conn,
        run_limits={
            "model_call": 10, "token": 30, "tool_call": 10,
            ("per_tool_call", "lookup"): 1,
        },
        tenant_limits={
            "model_call": 100, "token": 300, "tool_call": 100,
            ("per_tool_call", "lookup"): 10,
        },
    )
    runtime = env.runtime()
    lookup, counter = _lookup_tool()
    model = _scripted_model(
        [
            {"tool_calls": [_tool_call("lookup", "pt-1", {"q": "a"})]},
            {"tool_calls": [_tool_call("lookup", "pt-2", {"q": "b"})]},
            {"content": "done"},
        ],
        usage=USAGE,
    )
    graph = build_deepagents_graph(
        model=model,
        tools=[lookup],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    out = runtime.invoke(
        graph,
        {"messages": [{"role": "user", "content": "investigate"}]},
        tenant_id=env.tenant, run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}"}},
    )
    runtime.close()

    assert out["messages"][-1].content == "done"
    assert counter["executions"] == 1  # second per-tool call refused
    rows = env.reservation_rows()
    pt_rows = [r for r in rows if r["dimension"] == "per_tool_call"]
    assert len(pt_rows) == 1
    assert pt_rows[0]["tool_id"] == "lookup"
    assert pt_rows[0]["status"] == "COMMITTED"
    refusals = [
        m for m in out["messages"]
        if getattr(m, "type", "") == "tool"
        and getattr(m, "status", None) == "error"
    ]
    assert refusals
    payload = json.loads(refusals[-1].content)
    assert payload["type"] == "budget_refusal"
    assert payload["code"] == "PER_TOOL_CALL_BUDGET_EXHAUSTED"
    # T6FP-W2-004: the refused call's tool_call hold is left RESERVED forever
    # (no settle/unknown/rollback of earlier dimensions in the same reserve)
    assert _statuses(rows, "tool_call") == ["COMMITTED", "RESERVED"]


def test_audit_partial_dimension_reservation_leak_on_exhaustion(conn):
    """W2 probe (finding T6FP-W2-004, model seam): when a later dimension in
    the multi-dimension reserve fails (token exhausted after model_call was
    reserved), the earlier model_call hold stays RESERVED -- no settle /
    unknown / rollback -- and keeps occupying headroom."""
    env = BudgetEnv(
        conn,
        {"model_call": 10, "token": 3, "tool_call": 10},
        DEFAULT_TENANT_LIMITS,
    )
    runtime = env.runtime()
    model = _scripted_model([{"content": "done"}], usage=USAGE)
    graph = build_deepagents_graph(
        model=model,
        tools=[],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    out_a = runtime.invoke(
        graph,
        {"messages": [{"role": "user", "content": "first question"}]},
        tenant_id=env.tenant, run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}-a"}},
    )
    assert out_a["messages"][-1].content == "done"
    with pytest.raises(BudgetExhausted) as exc:
        runtime.invoke(
            graph,
            {"messages": [{"role": "user", "content": "second question"}]},
            tenant_id=env.tenant, run_id=env.run,
            config={"configurable": {"thread_id": f"th-{env.run}-b"}},
        )
    runtime.close()

    assert exc.value.code == "TOKEN_BUDGET_EXHAUSTED"
    assert model.calls == 1  # second call denied BEFORE the provider call
    rows = env.reservation_rows()
    assert _statuses(rows, "model_call") == ["COMMITTED", "RESERVED"]
    assert _statuses(rows, "token") == ["COMMITTED"]
