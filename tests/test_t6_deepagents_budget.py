"""T6 W2 DeepAgents/LangGraph runtime budget guard tests.

Real runtime evidence over the frozen W1 ``BudgetService`` interface: every
test drives a REAL compiled DeepAgents graph (``build_deepagents_graph``) whose
model/tool middleware is the real ``wrap_model_call``/``wrap_tool_call`` budget
guard, against real PostgreSQL (ATLAS_EVAL_PG_DSN). Direct service calls are
never used as a substitute for the runtime path; the scripted LangChain chat
model only simulates the provider boundary (with/without usage metadata,
provider interruptions).

The suite skips with an explicit documented reason when PostgreSQL is
unreachable - a skip is NOT a pass.
"""

from __future__ import annotations

import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from atlas_eval.adapters.langgraph_tenant_checkpointer import (
    open_tenant_scoped_saver,
)
from atlas_eval.run_registry import RunRegistry
from atlas_eval.security_context import SecurityContext
from atlas_eval.pg import set_tenant_context

from atlas_eval.adapters.deepagents_langgraph import (
    build_deepagents_graph,
    in_memory_checkpointer,
    inject_budget_middleware_into_subagents,
)
from atlas_eval.budget import (
    BudgetError,
    BudgetExhausted,
    BudgetPolicy,
    BudgetService,
    _SERVER_TOKEN,
)
from atlas_eval.budget_integration import (
    BudgetGuardMiddleware,
    BudgetInvocationError,
    BudgetRuntime,
)
from atlas_eval.pg import HARNESS_SCHEMA, connect, ensure_harness_schema

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")
POLICY_ID = "t6-w2-runtime"

# Guard harness estimates (server-side configuration, never model/tool data).
TOKEN_ESTIMATE = 3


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
        "ATLAS_EVAL_PG_DSN not reachable: T6 W2 DeepAgents runtime tests need "
        "real PostgreSQL"
    ),
)


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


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


def _policy(version: str, dimension: str, scope: str, limit: int) -> BudgetPolicy:
    return BudgetPolicy(
        policy_id=POLICY_ID,
        policy_version=version,
        dimension=dimension,
        scope=scope,
        unit=dimension,
        limit_value=Decimal(limit),
        estimate_kind="fixed",
        estimate_value=Decimal(1),
        token=_SERVER_TOKEN,
    )


class BudgetEnv:
    """Fresh tenant/run/policy/context bundle backed by real PostgreSQL."""

    def __init__(
        self,
        conn,
        run_limits: dict,
        tenant_limits: dict,
        *,
        tenant: str | None = None,
        version: str | None = None,
        registry_run: bool = False,
    ) -> None:
        self.conn = conn
        self.tenant = tenant or f"t6w2-{uuid.uuid4().hex[:10]}"
        self.run = f"run-{uuid.uuid4().hex[:10]}"
        self.version = version or f"v-{uuid.uuid4().hex[:10]}"
        self.registry_record = None
        self.svc = BudgetService(conn)
        policies = [
            _policy(self.version, dim, "run", limit)
            for dim, limit in run_limits.items()
        ]
        policies += [
            _policy(self.version, dim, "tenant", limit)
            for dim, limit in tenant_limits.items()
        ]
        self.svc.ensure_policies(policies)
        if registry_run:
            self._register_run_via_registry()
        else:
            self._register_run()
        self.ctx = self.svc.create_budget_context(
            tenant_id=self.tenant,
            run_id=self.run,
            policy_id=POLICY_ID,
            policy_version=self.version,
            principal_id="controller",
        )

    def _register_run_via_registry(self) -> None:
        """Controller-path run registration (RunRegistry, committed)."""
        registry = RunRegistry(self.conn)
        set_tenant_context(self.conn, self.tenant)
        self.registry_record = registry.register_run(
            run_id=self.run,
            tenant_id=self.tenant,
            principal_id=f"principal-{self.run}",
            principal_type="worker",
            roles=("effect_operator",),
            request_id=self.run,
            candidate="langgraph",
            auth_level="harness_server_issued",
        )
        self.conn.commit()

    def _register_run(self) -> None:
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

    def runtime(self, *, principal_id="worker") -> BudgetRuntime:
        return BudgetRuntime(
            dsn=DSN,
            policy_id=POLICY_ID,
            policy_version=self.version,
            principal_id=principal_id,
        )

    def guard(self, runtime: BudgetRuntime) -> BudgetGuardMiddleware:
        return BudgetGuardMiddleware(
            runtime, estimates={"token": TOKEN_ESTIMATE}
        )

    def reservation_rows(self) -> list:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            cur.execute(
                f"SELECT reservation_id, dimension, status, tool_id, "
                f"estimated_amount, actual_amount, measurement_source "
                f"FROM {HARNESS_SCHEMA}.budget_reservations "
                f"WHERE tenant_id = %s AND run_id = %s ORDER BY reservation_id",
                (self.tenant, self.run),
            )
            cols = [
                "reservation_id", "dimension", "status", "tool_id",
                "estimated_amount", "actual_amount", "measurement_source",
            ]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def _states(self) -> list:
        return self.svc.get_budget_states(
            tenant_id=self.tenant,
            run_id=self.run,
            policy_id=POLICY_ID,
            policy_version=self.version,
        )

    def run_state(self, dimension: str):
        matches = [
            s for s in self._states()
            if s.dimension == dimension and s.scope_type == "run"
        ]
        assert matches, f"missing run state for {dimension}"
        return matches[0]

    def tenant_state(self, dimension: str):
        matches = [
            s for s in self._states()
            if s.dimension == dimension and s.scope_type == "tenant"
        ]
        assert matches, f"missing tenant state for {dimension}"
        return matches[0]

    def audit_count(self, kind: str, reason=None) -> int:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            if reason is None:
                cur.execute(
                    f"SELECT count(*) FROM {HARNESS_SCHEMA}.audit_events "
                    f"WHERE tenant_id = %s AND kind = %s",
                    (self.tenant, kind),
                )
            else:
                cur.execute(
                    f"SELECT count(*) FROM {HARNESS_SCHEMA}.audit_events "
                    f"WHERE tenant_id = %s AND kind = %s "
                    f"AND payload_json->>'reason' = %s",
                    (self.tenant, kind, reason),
                )
            return int(cur.fetchone()[0])

    def audit_count_source(self, kind: str, source: str) -> int:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.audit_events "
                f"WHERE tenant_id = %s AND kind = %s "
                f"AND payload_json->>'measurement_source' = %s",
                (self.tenant, kind, source),
            )
            return int(cur.fetchone()[0])


DEFAULT_RUN_LIMITS = {
    "model_call": 10,
    "token": 30,
    "tool_call": 10,
}
DEFAULT_TENANT_LIMITS = {
    "model_call": 100,
    "token": 300,
    "tool_call": 100,
}


# -- scripted provider-boundary model ----------------------------------------


def _scripted_model(plan, *, usage=None, fail_n_tool_1=0):
    """Deterministic LangChain chat model (function of checkpointed messages).

    ``plan`` entries: {"tool_calls": [...]} or {"content": "..."}. The response
    for a model node evaluation is selected by the number of tool results in
    the messages, so a checkpoint replay after recovery evaluates identically.
    ``usage`` attaches provider usage metadata; ``fail_n_tool_1`` raises a
    simulated provider interruption for the first N evaluations with exactly
    one tool result (uncertain dispatch/outcome).
    """
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    class ScriptedModel(BaseChatModel):
        plan: list = []
        usage: dict | None = None
        fail_n_tool_1: int = 0
        calls: int = 0

        @property
        def _llm_type(self) -> str:
            return "t6-w2-scripted"

        def bind_tools(self, tools, **kwargs):
            return self.bind(tools=tools, **kwargs)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.calls += 1
            n_tool = sum(
                1 for m in messages if getattr(m, "type", "") == "tool"
            )
            if n_tool == 1 and self.fail_n_tool_1 > 0:
                self.fail_n_tool_1 -= 1
                raise RuntimeError("simulated provider interruption")
            step = self.plan[min(n_tool, len(self.plan) - 1)]
            if "tool_calls" in step:
                message = AIMessage(
                    content="",
                    tool_calls=step["tool_calls"],
                    usage_metadata=self.usage,
                )
            else:
                message = AIMessage(
                    content=step["content"], usage_metadata=self.usage
                )
            return ChatResult(generations=[ChatGeneration(message=message)])

    return ScriptedModel(
        plan=plan, usage=usage, fail_n_tool_1=fail_n_tool_1
    )


def _lookup_tool():
    """Real LangChain tool with an execution counter."""
    from langchain_core.tools import tool

    counter = {"executions": 0, "args": []}

    @tool
    def lookup(q: str) -> dict:
        """Read-only evaluation lookup."""
        counter["executions"] += 1
        counter["args"].append(q)
        return {"ok": True, "q": q}

    return lookup, counter


def _tool_call(name: str, call_id: str, args: dict) -> dict:
    return {"name": name, "args": args, "id": call_id}


USAGE = {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}


def _events(runtime: BudgetRuntime, kind: str) -> list:
    return [e for e in runtime.events if e["kind"] == kind]


# ---------------------------------------------------------------------------
# positive model + tool flow (provider usage settlement)
# ---------------------------------------------------------------------------


def test_positive_model_and_tool_calls_reserve_and_settle_provider_usage(conn):
    env = BudgetEnv(conn, DEFAULT_RUN_LIMITS, DEFAULT_TENANT_LIMITS)
    runtime = env.runtime()
    lookup, counter = _lookup_tool()
    model = _scripted_model(
        [
            {"tool_calls": [_tool_call("lookup", "call-1", {"q": "a"})]},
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
    assert counter["executions"] == 1

    rows = env.reservation_rows()
    dims = sorted((r["dimension"], r["status"]) for r in rows)
    assert dims == [
        ("model_call", "COMMITTED"),
        ("model_call", "COMMITTED"),
        ("token", "COMMITTED"),
        ("token", "COMMITTED"),
        ("tool_call", "COMMITTED"),
    ]
    assert env.run_state("model_call").used_amount == Decimal(2)
    assert env.run_state("token").used_amount == Decimal(12)
    assert env.run_state("tool_call").used_amount == Decimal(1)

    settled = _events(runtime, "budget_settled")
    token_settlements = [e for e in settled if e["dimension"] == "token"]
    assert all(
        e["measurement_source"] == "provider_report"
        and e["settled_amount"] == "6"
        for e in token_settlements
    )
    assert all(
        e["measurement_source"] == "executor_report"
        for e in settled if e["dimension"] in ("model_call", "tool_call")
    )
    assert env.audit_count("budget_denied") == 0


def test_missing_usage_settles_estimate_fallback_never_zero(conn):
    env = BudgetEnv(conn, DEFAULT_RUN_LIMITS, DEFAULT_TENANT_LIMITS)
    runtime = env.runtime()
    model = _scripted_model([{"content": "done"}], usage=None)
    graph = build_deepagents_graph(
        model=model,
        tools=[],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    out = runtime.invoke(
        graph,
        {"messages": [{"role": "user", "content": "hello"}]},
        tenant_id=env.tenant,
        run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}"}},
    )
    runtime.close()

    assert out["messages"][-1].content == "done"
    token_settlements = [
        e for e in _events(runtime, "budget_settled")
        if e["dimension"] == "token"
    ]
    assert token_settlements, "token reservation was not settled"
    assert token_settlements[0]["measurement_source"] == "estimate_fallback"
    assert Decimal(token_settlements[0]["settled_amount"]) == Decimal(
        TOKEN_ESTIMATE
    )

    rows = env.reservation_rows()
    token_row = next(r for r in rows if r["dimension"] == "token")
    assert token_row["status"] == "COMMITTED"
    assert token_row["measurement_source"] == "estimate_fallback"
    assert Decimal(token_row["actual_amount"]) == Decimal(TOKEN_ESTIMATE)
    assert env.audit_count_source(
        "budget_settled", "estimate_fallback"
    ) >= 1


# ---------------------------------------------------------------------------
# exhaustion: deterministic typed refusals, subsequent denials
# ---------------------------------------------------------------------------


def test_model_budget_exhaustion_raises_typed_refusal_before_provider_call(conn):
    env = BudgetEnv(
        conn,
        {"model_call": 1, "token": 30, "tool_call": 10},
        DEFAULT_TENANT_LIMITS,
    )
    runtime = env.runtime()
    model = _scripted_model(
        [
            {"tool_calls": [_tool_call("lookup", "call-1", {"q": "a"})]},
            {"content": "done"},
        ],
        usage=USAGE,
    )
    lookup, counter = _lookup_tool()
    graph = build_deepagents_graph(
        model=model,
        tools=[lookup],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    with pytest.raises(BudgetExhausted) as exc:
        runtime.invoke(
            graph,
            {"messages": [{"role": "user", "content": "investigate"}]},
            tenant_id=env.tenant,
            run_id=env.run,
            config={"configurable": {"thread_id": f"th-{env.run}"}},
        )
    runtime.close()

    assert exc.value.code == "MODEL_CALL_BUDGET_EXHAUSTED"
    assert exc.value.dimension == "model_call"
    assert model.calls == 1  # provider invoked only for the admitted call
    assert env.run_state("model_call").used_amount == Decimal(1)
    assert env.audit_count(
        "budget_denied", "MODEL_CALL_BUDGET_EXHAUSTED"
    ) == 1
    rows = env.reservation_rows()
    assert [r["status"] for r in rows if r["dimension"] == "model_call"] == [
        "COMMITTED"
    ]


def test_tool_budget_exhaustion_returns_structured_refusal_never_executes(conn):
    env = BudgetEnv(
        conn,
        {"model_call": 10, "token": 30, "tool_call": 1},
        DEFAULT_TENANT_LIMITS,
    )
    runtime = env.runtime()
    model = _scripted_model(
        [
            {"tool_calls": [_tool_call("lookup", "call-1", {"q": "a"})]},
            {"tool_calls": [_tool_call("lookup", "call-2", {"q": "b"})]},
            {"content": "done"},
        ],
        usage=USAGE,
    )
    lookup, counter = _lookup_tool()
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
    assert counter["executions"] == 1  # the refused call never executed

    refusals = [
        m for m in out["messages"]
        if getattr(m, "type", "") == "tool"
        and getattr(m, "status", None) == "error"
    ]
    assert refusals, "expected a structured budget refusal ToolMessage"
    payload = json.loads(refusals[-1].content)
    assert payload["type"] == "budget_refusal"
    assert payload["code"] == "TOOL_CALL_BUDGET_EXHAUSTED"
    assert payload["dimension"] == "tool_call"

    rows = env.reservation_rows()
    assert [r["status"] for r in rows if r["dimension"] == "tool_call"] == [
        "COMMITTED"
    ]
    assert env.run_state("tool_call").used_amount == Decimal(1)
    assert env.audit_count(
        "budget_denied", "TOOL_CALL_BUDGET_EXHAUSTED"
    ) == 1


def test_unknown_outcome_keeps_hold_and_denies_subsequent_reservations(conn):
    # token limit 11: usage 6 committed + UNKNOWN hold 3 leaves < estimate 3
    env = BudgetEnv(
        conn,
        {"model_call": 10, "token": 11, "tool_call": 10},
        DEFAULT_TENANT_LIMITS,
    )
    runtime = env.runtime()
    model = _scripted_model(
        [
            {"tool_calls": [_tool_call("lookup", "call-1", {"q": "a"})]},
            {"content": "done"},
        ],
        usage=USAGE,
        fail_n_tool_1=1,
    )
    graph = build_deepagents_graph(
        model=model,
        tools=[_lookup_tool()[0]],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    with pytest.raises(RuntimeError):
        runtime.invoke(
            graph,
            {"messages": [{"role": "user", "content": "investigate"}]},
            tenant_id=env.tenant,
            run_id=env.run,
            config={"configurable": {"thread_id": f"th-{env.run}"}},
        )

    unknown_rows = [
        r for r in env.reservation_rows() if r["status"] == "UNKNOWN"
    ]
    assert sorted(r["dimension"] for r in unknown_rows) == [
        "model_call", "token"
    ]
    assert env.audit_count("budget_reconciled") >= 2

    # A NEW logical model call on the same run is denied: the UNKNOWN holds
    # keep occupying the token pool (no silent refund, no fresh reservation).
    model2 = _scripted_model([{"content": "done"}], usage=USAGE)
    graph2 = build_deepagents_graph(
        model=model2,
        tools=[],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    with pytest.raises(BudgetExhausted) as exc:
        runtime.invoke(
            graph2,
            {
                "messages": [
                    {"role": "user", "content": "investigate"},
                    {"role": "user", "content": "follow up"},
                ]
            },
            tenant_id=env.tenant,
            run_id=env.run,
            config={"configurable": {"thread_id": f"th-{env.run}-2"}},
        )
    runtime.close()
    assert exc.value.code == "TOKEN_BUDGET_EXHAUSTED"
    assert model2.calls == 0  # denied BEFORE the provider call


# ---------------------------------------------------------------------------
# replay / recovery / worker restart
# ---------------------------------------------------------------------------


def test_recovery_replay_reuses_reservations_without_double_count(conn):
    env = BudgetEnv(
        conn, DEFAULT_RUN_LIMITS, DEFAULT_TENANT_LIMITS, registry_run=True
    )
    thread_id = f"th-{env.run}"
    registry = RunRegistry(conn)
    registry.create_binding(
        run_id=env.run,
        tenant_id=env.tenant,
        resource_type="langgraph_thread",
        external_id=thread_id,
        created_by="controller",
    )
    conn.commit()
    security = SecurityContext(
        tenant_id=env.tenant,
        principal_id=f"principal-{env.run}",
        principal_type="worker",
        roles=("effect_operator",),
        request_id=env.run,
        authentication="harness_server_issued",
        issued_at=env.registry_record.issued_at,
    )

    def _build(model, tools, saver):
        runtime = env.runtime()
        graph = build_deepagents_graph(
            model=model,
            tools=tools,
            checkpointer=saver,
            budget_middleware=[env.guard(runtime)],
        )
        return runtime, graph

    with open_tenant_scoped_saver(
        DSN, security=security, registry=registry, run_id=env.run,
        setup=True,
    ) as saver:
        # Attempt A (worker 1): interrupted INSIDE the second model call.
        runtime_a, graph_a = _build(
            _scripted_model(
                [
                    {"tool_calls": [_tool_call("lookup", "call-1", {"q": "a"})]},
                    {"content": "done"},
                ],
                usage=USAGE,
                fail_n_tool_1=1,
            ),
            [_lookup_tool()[0]],
            saver,
        )
        with pytest.raises(RuntimeError):
            runtime_a.invoke(
                graph_a,
                {"messages": [{"role": "user", "content": "investigate"}]},
                tenant_id=env.tenant,
                run_id=env.run,
                config={
                    "configurable": {
                        "thread_id": thread_id, "checkpoint_ns": ""
                    }
                },
            )
        runtime_a.close()

        before = env.reservation_rows()
        assert len(before) == 5  # 2 model calls x2 dims + 1 tool call

        # Worker restart: a FRESH runtime re-resolves the same run budget by
        # (tenant_id, run_id) and resumes from the PostgreSQL checkpoint.
        model_b = _scripted_model(
            [
                {"tool_calls": [_tool_call("lookup", "call-1", {"q": "a"})]},
                {"content": "done"},
            ],
            usage=USAGE,
            fail_n_tool_1=0,
        )
        runtime_b, graph_b = _build(model_b, [_lookup_tool()[0]], saver)

        # Resume (graph.invoke(None)) replays the interrupted model node:
        # the same logical key hits the UNKNOWN reservation -> typed
        # reconciliation refusal, never a fresh reservation, never a
        # provider call.
        with pytest.raises(BudgetExhausted) as exc:
            runtime_b.invoke(
                graph_b,
                None,
                tenant_id=env.tenant,
                run_id=env.run,
                config={
                    "configurable": {
                        "thread_id": thread_id, "checkpoint_ns": ""
                    }
                },
            )
        assert exc.value.code == "BUDGET_RECONCILIATION_REQUIRED"
        assert model_b.calls == 0

        # Verifier reconciliation: the interrupted call did NOT execute.
        unknown_ids = [
            r["reservation_id"]
            for r in env.reservation_rows() if r["status"] == "UNKNOWN"
        ]
        assert len(unknown_ids) == 2
        for reservation_id in unknown_ids:
            reservation = env.svc.get_reservation(
                tenant_id=env.tenant, reservation_id=reservation_id
            )
            env.svc.reconcile(
                reservation,
                outcome="confirmed_not_executed",
                measurement_source="journal_verifier",
            )

        # Resume again: the replayed call re-reads its existing reservation
        # and completes without a second hold (no double-count).
        out = runtime_b.invoke(
            graph_b,
            None,
            tenant_id=env.tenant,
            run_id=env.run,
            config={
                "configurable": {
                    "thread_id": thread_id, "checkpoint_ns": ""
                }
            },
        )
        runtime_b.close()

    assert out["messages"][-1].content == "done"
    after = env.reservation_rows()
    assert len(after) == len(before)  # replay reused rows, no double-count
    assert sorted(r["reservation_id"] for r in after) == sorted(
        r["reservation_id"] for r in before
    )
    assert env.run_state("model_call").used_amount == Decimal(1)
    assert env.run_state("token").used_amount == Decimal(6)
    assert env.run_state("tool_call").used_amount == Decimal(1)


def test_recovery_rejects_unregistered_run_fail_closed(conn):
    env = BudgetEnv(conn, DEFAULT_RUN_LIMITS, DEFAULT_TENANT_LIMITS)
    runtime = env.runtime()
    model = _scripted_model([{"content": "done"}], usage=USAGE)
    graph = build_deepagents_graph(
        model=model,
        tools=[],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    with pytest.raises(BudgetError) as exc:
        runtime.invoke(
            graph,
            {"messages": [{"role": "user", "content": "hello"}]},
            tenant_id=env.tenant,
            run_id="run-does-not-exist",
            config={"configurable": {"thread_id": f"th-{env.run}-bad"}},
        )
    runtime.close()
    assert exc.value.code == "budget_context_rejected"
    assert model.calls == 0
    assert env.audit_count("budget_context_rejected") >= 1


# ---------------------------------------------------------------------------
# fail-closed identity: missing context / missing principal
# ---------------------------------------------------------------------------


def test_missing_invocation_context_fails_closed_before_any_work(conn):
    env = BudgetEnv(conn, DEFAULT_RUN_LIMITS, DEFAULT_TENANT_LIMITS)
    runtime = env.runtime()
    model = _scripted_model([{"content": "done"}], usage=USAGE)
    graph = build_deepagents_graph(
        model=model,
        tools=[_lookup_tool()[0]],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    with pytest.raises(BudgetInvocationError) as exc:
        graph.invoke(
            {"messages": [{"role": "user", "content": "hello"}]},
            config={"configurable": {"thread_id": f"th-{env.run}"}},
        )
    runtime.close()
    assert exc.value.code == "budget_invocation_context_missing"
    assert model.calls == 0
    assert env.reservation_rows() == []


def test_missing_principal_fails_closed_before_any_work(conn):
    env = BudgetEnv(conn, DEFAULT_RUN_LIMITS, DEFAULT_TENANT_LIMITS)
    runtime = env.runtime(principal_id=None)
    model = _scripted_model([{"content": "done"}], usage=USAGE)
    graph = build_deepagents_graph(
        model=model,
        tools=[_lookup_tool()[0]],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    with pytest.raises(BudgetInvocationError) as exc:
        runtime.invoke(
            graph,
            {"messages": [{"role": "user", "content": "hello"}]},
            tenant_id=env.tenant,
            run_id=env.run,
            config={"configurable": {"thread_id": f"th-{env.run}"}},
        )
    runtime.close()
    assert exc.value.code == "budget_invocation_missing_principal"
    assert model.calls == 0
    assert env.reservation_rows() == []


# ---------------------------------------------------------------------------
# multi-run concurrency (shared tenant budget)
# ---------------------------------------------------------------------------


def test_multi_run_concurrency_enforces_shared_tenant_budget(conn):
    # Same tenant + same server policy version => shared tenant token pool
    # (limit 12; usage 6 per model call). Each run has its own run pool.
    tenant_limits = {"model_call": 100, "token": 12, "tool_call": 100}
    run_limits = {"model_call": 10, "token": 30, "tool_call": 10}
    env_a = BudgetEnv(conn, run_limits, tenant_limits)
    env_b = BudgetEnv(
        conn, run_limits, tenant_limits,
        tenant=env_a.tenant, version=env_a.version,
    )
    env_c = BudgetEnv(
        conn, run_limits, tenant_limits,
        tenant=env_a.tenant, version=env_a.version,
    )
    errors = []

    def _run_one(env, index: int) -> str:
        try:
            runtime = env.runtime()
            model = _scripted_model(
                [{"content": f"done-{index}"}], usage=USAGE
            )
            graph = build_deepagents_graph(
                model=model,
                tools=[],
                checkpointer=in_memory_checkpointer(),
                budget_middleware=[env.guard(runtime)],
            )
            out = runtime.invoke(
                graph,
                {"messages": [{"role": "user", "content": "hello"}]},
                tenant_id=env.tenant,
                run_id=env.run,
                config={
                    "configurable": {
                        "thread_id": f"th-{env.run}-{index}"
                    }
                },
            )
            runtime.close()
            return out["messages"][-1].content
        except Exception as exc:  # noqa: BLE001 - collected below
            errors.append(exc)
            raise

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_run_one, env_a, 0),
            pool.submit(_run_one, env_b, 1),
        ]
        results = [f.result() for f in futures]
    assert sorted(results) == ["done-0", "done-1"]
    assert errors == []
    assert env_a.tenant_state("token").used_amount == Decimal(12)
    assert env_a.run_state("token").used_amount == Decimal(6)
    assert env_b.run_state("token").used_amount == Decimal(6)

    # A THIRD run on the same tenant pool is denied (tenant exhaustion) and
    # its reservation attempt is audited.
    runtime_c = env_c.runtime()
    model_c = _scripted_model([{"content": "done-3"}], usage=USAGE)
    graph_c = build_deepagents_graph(
        model=model_c,
        tools=[],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env_c.guard(runtime_c)],
    )
    with pytest.raises(BudgetExhausted) as exc:
        runtime_c.invoke(
            graph_c,
            {"messages": [{"role": "user", "content": "hello"}]},
            tenant_id=env_c.tenant,
            run_id=env_c.run,
            config={"configurable": {"thread_id": f"th-{env_c.run}-3"}},
        )
    runtime_c.close()
    assert exc.value.code == "TOKEN_BUDGET_EXHAUSTED"
    assert model_c.calls == 0
    assert env_a.tenant_state("token").used_amount == Decimal(12)
    assert env_c.audit_count(
        "budget_denied", "TOKEN_BUDGET_EXHAUSTED"
    ) >= 1


# ---------------------------------------------------------------------------
# async symmetry
# ---------------------------------------------------------------------------


def test_async_guard_symmetric_reserve_settle(conn):
    import asyncio

    env = BudgetEnv(conn, DEFAULT_RUN_LIMITS, DEFAULT_TENANT_LIMITS)
    runtime = env.runtime()
    model = _scripted_model(
        [
            {"tool_calls": [_tool_call("lookup", "call-1", {"q": "a"})]},
            {"content": "done"},
        ],
        usage=USAGE,
    )
    lookup, counter = _lookup_tool()
    graph = build_deepagents_graph(
        model=model,
        tools=[lookup],
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.guard(runtime)],
    )
    out = asyncio.run(runtime.ainvoke(
        graph,
        {"messages": [{"role": "user", "content": "investigate"}]},
        tenant_id=env.tenant,
        run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}"}},
    ))
    runtime.close()

    assert out["messages"][-1].content == "done"
    assert counter["executions"] == 1
    rows = env.reservation_rows()
    assert sorted((r["dimension"], r["status"]) for r in rows) == [
        ("model_call", "COMMITTED"),
        ("model_call", "COMMITTED"),
        ("token", "COMMITTED"),
        ("token", "COMMITTED"),
        ("tool_call", "COMMITTED"),
    ]
    settled = _events(runtime, "budget_settled")
    assert {
        (e["dimension"], e["measurement_source"]) for e in settled
    } == {
        ("model_call", "executor_report"),
        ("token", "provider_report"),
        ("tool_call", "executor_report"),
    }


# ---------------------------------------------------------------------------
# builder completeness: sub-agent middleware coverage
# ---------------------------------------------------------------------------


def test_builder_completeness_subagent_middleware(conn, monkeypatch):
    env = BudgetEnv(conn, DEFAULT_RUN_LIMITS, DEFAULT_TENANT_LIMITS)
    runtime = env.runtime()
    guard = env.guard(runtime)
    parent_model = _scripted_model(
        [
            {
                "tool_calls": [
                    _tool_call(
                        "task",
                        "call-task",
                        {"description": "delegate", "subagent_type": "worker"},
                    )
                ]
            },
            {"content": "parent done"},
        ],
        usage=USAGE,
    )
    sub_model = _scripted_model([{"content": "sub done"}], usage=USAGE)
    spec = {
        "name": "worker",
        "description": "evaluation worker",
        "model": sub_model,
        "tools": [],
    }
    # Structural: intercept deepagents' REAL sub-agent compilation path
    # BEFORE building and assert every compiled declarative sub-agent
    # carries the budget guard middleware outermost (before any custom
    # middleware).
    import deepagents.middleware.subagents as sub_mod

    captured = []
    original = sub_mod.create_sub_agent

    def _spy(sub_spec, **kwargs):
        captured.append(sub_spec)
        return original(sub_spec, **kwargs)

    monkeypatch.setattr(sub_mod, "create_sub_agent", _spy)

    graph = build_deepagents_graph(
        model=parent_model,
        tools=[],
        checkpointer=in_memory_checkpointer(),
        subagents=[spec],
        budget_middleware=[guard],
    )

    # Behavioral: parent model call, sub-agent model call and parent final
    # call are ALL guarded on the SAME budget (3 model_call reservations).
    out = runtime.invoke(
        graph,
        {"messages": [{"role": "user", "content": "go"}]},
        tenant_id=env.tenant,
        run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}"}},
    )
    runtime.close()

    assert out["messages"][-1].content == "parent done"
    assert captured, "declarative sub-agent compilation path not exercised"
    for sub_spec in captured:
        guards_in_spec = [
            m for m in sub_spec.get("middleware", [])
            if isinstance(m, BudgetGuardMiddleware)
        ]
        assert guards_in_spec, (
            f"compiled sub-agent {sub_spec.get('name')!r} lacks budget "
            "guard middleware"
        )
        # DeepAgents inherits the parent's custom middleware into every
        # declarative sub-agent stack (merged by name); the injected spec
        # guard and the inherited guard are the same single instance.
        assert guards_in_spec[0] is guard

    model_reservations = [
        r for r in env.reservation_rows() if r["dimension"] == "model_call"
    ]
    assert len(model_reservations) == 3
    assert all(r["status"] == "COMMITTED" for r in model_reservations)


def test_inject_budget_middleware_into_subagents_prepends_guards():
    class _FakeGuard:
        pass

    spec = {"name": "a", "description": "d", "middleware": [{"existing": 1}]}
    compiled = {"name": "b", "description": "d", "runnable": object()}
    out = inject_budget_middleware_into_subagents(
        [spec, compiled], [_FakeGuard()]
    )
    assert out[0]["middleware"][0].__class__ is _FakeGuard
    assert out[0]["middleware"][1] == {"existing": 1}
    assert out[1] is compiled  # compiled runnables are caller responsibility
