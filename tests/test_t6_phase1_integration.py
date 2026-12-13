"""T6 Phase 1 W4: independent cross-runtime budget integration validation.

This suite validates the Phase 1 matrix ACROSS the two Phase 1 runtimes using
their REAL worker entry points:

- DeepAgents/LangGraph: real compiled graph (``build_deepagents_graph``) whose
  model/tool middleware is the real ``wrap_model_call``/``wrap_tool_call``
  budget guard, invoked through ``BudgetRuntime.invoke``.
- Agno 3.3.2: real ``Agent.run()`` through the real guarded model seam
  (``BudgetGuardedModel``) and tool hook seam (``make_budget_tool_hook``).

All budget state/reservation/usage/audit evidence is read back from real
PostgreSQL (ATLAS_EVAL_PG_DSN). Scripted deterministic models only simulate
the PROVIDER boundary (usage metadata present/absent, provider interruptions,
fallback); the guards, reservations, idempotency, ledger and audits are the
real frozen W1/W2/W3 implementations - never bypassed.

The suite skips with an explicit reason when PostgreSQL is unreachable - a
skip is NOT a pass.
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

pytest.importorskip("agno", reason="agno runtime required for W4 evidence")
pytest.importorskip(
    "langchain_core", reason="langchain_core runtime required for W4 evidence"
)

from agno.models.base import Model  # noqa: E402
from agno.models.response import ModelResponse  # noqa: E402
from agno.exceptions import ModelProviderError  # noqa: E402
from agno.metrics import MessageMetrics  # noqa: E402
from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

from atlas_eval.adapters.deepagents_langgraph import (  # noqa: E402
    build_deepagents_graph,
    in_memory_checkpointer,
)
from atlas_eval.adapters.langgraph_tenant_checkpointer import (  # noqa: E402
    open_tenant_scoped_saver,
)
from atlas_eval.agno_budget import (  # noqa: E402
    AgnoBudgetRecovery,
    AgnoBudgetRuntime,
    build_guarded_agno_agent,
)
from atlas_eval.approval import ApprovalLedger, ApprovalService  # noqa: E402
from atlas_eval.authorization import AuthorizationService  # noqa: E402
from atlas_eval.budget import (  # noqa: E402  _SERVER_TOKEN: private ctor token
    _SERVER_TOKEN,
    BudgetError,
    BudgetExhausted,
    BudgetPolicy,
    BudgetReservation,
    BudgetService,
)
from atlas_eval.budget_integration import (  # noqa: E402
    BudgetGuardMiddleware,
    BudgetInvocationError,
    BudgetRuntime,
)
from atlas_eval.pg import (  # noqa: E402
    HARNESS_SCHEMA,
    connect,
    ensure_harness_schema,
    set_tenant_context,
)
from atlas_eval.run_registry import RunRegistry  # noqa: E402
from atlas_eval.security_context import SecurityContext, SecurityRejection  # noqa: E402

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")
POLICY_ID = "t6-w4-integration"

#: Harness-side DeepAgents guard token estimate (server-side configuration).
DA_TOKEN_ESTIMATE = 3
#: Provider usage metadata used by the scripted DeepAgents model.
DA_USAGE = {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}

DEFAULT_DIMS = {
    "model_call": (10, 100),
    "token": (100000, 500000),
    "tool_call": (10, 100),
}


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
        "ATLAS_EVAL_PG_DSN not reachable: T6 W4 cross-runtime integration "
        "tests need real PostgreSQL"
    ),
)


# ---------------------------------------------------------------------------
# shared environment / evidence helpers
# ---------------------------------------------------------------------------


def _new_tenant() -> str:
    return f"t6w4-{uuid.uuid4().hex[:10]}"


def _new_run() -> str:
    return f"run-{uuid.uuid4().hex[:10]}"


def _new_version() -> str:
    return f"v-{uuid.uuid4().hex[:10]}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _security(tenant: str, run_id: str, *, roles=("effect_operator",),
              principal_type="worker") -> SecurityContext:
    return SecurityContext(
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type=principal_type,
        roles=roles,
        request_id=run_id,
        authentication="harness_server_issued",
        issued_at=_now_iso(),
    )


class Env:
    """Fresh tenant/run/policy/context bundle backed by real PostgreSQL.

    ``dims`` maps a dimension (or ``(dimension, tool_id)`` for
    ``per_tool_call``) to ``(run_limit, tenant_limit)``.
    """

    def __init__(
        self,
        conn,
        dims: dict | None = None,
        *,
        tenant: str | None = None,
        run_id: str | None = None,
        version: str | None = None,
        candidate: str = "agno",
        registry_run: bool = False,
    ) -> None:
        self.conn = conn
        self.tenant = tenant or _new_tenant()
        self.run = run_id or _new_run()
        self.version = version or _new_version()
        self.candidate = candidate
        self.svc = BudgetService(conn)
        policies: list[BudgetPolicy] = []
        for key, limits in (dims or DEFAULT_DIMS).items():
            dimension, tool = key if isinstance(key, tuple) else (key, None)
            estimate = {
                "token": 512,
                "model_call": 1,
                "tool_call": 1,
                "per_tool_call": 1,
                "retry": 1,
            }.get(dimension, 1)
            for scope, limit in (("run", limits[0]), ("tenant", limits[1])):
                policies.append(
                    BudgetPolicy(
                        policy_id=POLICY_ID,
                        policy_version=self.version,
                        dimension=dimension,
                        scope=scope,
                        unit=dimension,
                        limit_value=Decimal(limit),
                        estimate_kind="fixed",
                        estimate_value=Decimal(estimate),
                        tool_id=tool,
                        token=_SERVER_TOKEN,
                    )
                )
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

    def _register_run(self) -> None:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            self.conn.execute(
                f"INSERT INTO {HARNESS_SCHEMA}.runs"
                f"(run_id, tenant_id, candidate, status) "
                f"VALUES (%s, %s, %s, 'running')",
                (self.run, self.tenant, self.candidate),
            )

    def _register_run_via_registry(self) -> None:
        registry = RunRegistry(self.conn)
        set_tenant_context(self.conn, self.tenant)
        self.registry_record = registry.register_run(
            run_id=self.run,
            tenant_id=self.tenant,
            principal_id=f"principal-{self.run}",
            principal_type="worker",
            roles=("effect_operator",),
            request_id=self.run,
            candidate=self.candidate,
            auth_level="harness_server_issued",
        )
        self.conn.commit()

    # -- runtime factories ---------------------------------------------------

    def deepagents_runtime(self, *, principal_id="worker",
                           service_factory=None) -> BudgetRuntime:
        kwargs = {}
        if service_factory is not None:
            kwargs["service_factory"] = service_factory
        return BudgetRuntime(
            dsn=DSN,
            policy_id=POLICY_ID,
            policy_version=self.version,
            principal_id=principal_id,
            **kwargs,
        )

    def deepagents_guard(self, runtime: BudgetRuntime) -> BudgetGuardMiddleware:
        return BudgetGuardMiddleware(
            runtime, estimates={"token": DA_TOKEN_ESTIMATE}
        )

    def agno_runtime(self, *, principal_id="worker", service=None,
                     owner_ttl_seconds=None) -> AgnoBudgetRuntime:
        return AgnoBudgetRuntime(
            self.ctx,
            service if service is not None else self.svc,
            principal_id=principal_id,
            owner_ttl_seconds=owner_ttl_seconds,
        )

    # -- DB evidence ---------------------------------------------------------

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
                f"WHERE tenant_id = %s AND run_id = %s "
                f"ORDER BY created_at, reservation_id",
                (self.tenant, self.run),
            )
            cols = [
                "reservation_id", "dimension", "tool_id", "status",
                "estimated_amount", "actual_amount", "measurement_source",
                "approximate", "idempotency_key", "operation_id",
            ]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def _states(self) -> list:
        return self.svc.get_budget_states(
            tenant_id=self.tenant,
            run_id=self.run,
            policy_id=POLICY_ID,
            policy_version=self.version,
        )

    def run_state(self, dimension: str, tool: str | None = None):
        matches = [
            s for s in self._states()
            if s.dimension == dimension and s.scope_type == "run"
            and (s.tool_id or None) == tool
        ]
        assert matches, f"missing run state for {dimension}/{tool}"
        return matches[0]

    def tenant_state(self, dimension: str, tool: str | None = None):
        matches = [
            s for s in self._states()
            if s.dimension == dimension and s.scope_type == "tenant"
            and (s.tool_id or None) == tool
        ]
        assert matches, f"missing tenant state for {dimension}/{tool}"
        return matches[0]

    def audit_rows(self, kind: str | None = None,
                   reason: str | None = None) -> list[dict]:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            sql = (
                f"SELECT id, kind, payload_json FROM "
                f"{HARNESS_SCHEMA}.audit_events "
                f"WHERE tenant_id = %s AND run_id = %s"
            )
            params: list = [self.tenant, self.run]
            if kind is not None:
                sql += " AND kind = %s"
                params.append(kind)
            if reason is not None:
                sql += " AND payload_json->>'reason' = %s"
                params.append(reason)
            cur.execute(sql + " ORDER BY id", params)
            return [
                {"id": row[0], "kind": row[1], "payload": row[2]}
                for row in cur.fetchall()
            ]

    def audit_count(self, kind: str, reason: str | None = None) -> int:
        return len(self.audit_rows(kind=kind, reason=reason))

    def tenant_audit_count(self, kind: str, reason: str | None = None) -> int:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            sql = (
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.audit_events "
                f"WHERE tenant_id = %s AND kind = %s"
            )
            params: list = [self.tenant, kind]
            if reason is not None:
                sql += " AND payload_json->>'reason' = %s"
                params.append(reason)
            cur.execute(sql, params)
            return int(cur.fetchone()[0])

    def usage_rows(self, reservation_id: str | None = None) -> list[dict]:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            sql = (
                f"SELECT usage_id, reservation_id, kind, measurement_source, "
                f"estimated_amount, actual_amount, approximate "
                f"FROM {HARNESS_SCHEMA}.budget_usage_records "
                f"WHERE tenant_id = %s AND run_id = %s"
            )
            params: list = [self.tenant, self.run]
            if reservation_id is not None:
                sql += " AND reservation_id = %s"
                params.append(reservation_id)
            cur.execute(sql + " ORDER BY usage_id", params)
            cols = [
                "usage_id", "reservation_id", "kind", "measurement_source",
                "estimated_amount", "actual_amount", "approximate",
            ]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def table_count(self, table: str, where: str, params: tuple) -> int:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.{table} "
                f"WHERE {where}",
                params,
            )
            return int(cur.fetchone()[0])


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
# scripted deterministic PROVIDER boundary (guards are never scripted)
# ---------------------------------------------------------------------------


@dataclass
class ScriptedAgnoModel(Model):
    """Deterministic Agno provider. Entries: {"tool": (name, args)} or
    {"content": str, "usage_tokens": int|None} or {"error": str}."""

    id: str = "t6-w4-scripted-agno"
    model_id: str = "t6-w4-scripted-agno"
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


def _scripted_langchain_model(plan, *, usage=None, fail_n_tool_1=0):
    """Deterministic DeepAgents provider (function of checkpointed messages)."""

    class ScriptedModel(BaseChatModel):
        plan: list = []
        usage: dict | None = None
        fail_n_tool_1: int = 0
        calls: int = 0

        @property
        def _llm_type(self) -> str:
            return "t6-w4-scripted"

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
            step = plan[min(n_tool, len(plan) - 1)]
            if "tool_calls" in step:
                message = AIMessage(
                    content="",
                    tool_calls=step["tool_calls"],
                    usage_metadata=usage,
                )
            else:
                message = AIMessage(
                    content=step["content"], usage_metadata=usage
                )
            return ChatResult(generations=[ChatGeneration(message=message)])

    return ScriptedModel(plan=plan, usage=usage, fail_n_tool_1=fail_n_tool_1)


def _da_tool_call(name: str, call_id: str, args: dict) -> dict:
    return {"name": name, "args": args, "id": call_id}


def _da_invoke(env: Env, runtime: BudgetRuntime, graph, inputs,
               thread_suffix: str = ""):
    return runtime.invoke(
        graph,
        inputs,
        tenant_id=env.tenant,
        run_id=env.run,
        config={"configurable": {"thread_id": f"th-{env.run}{thread_suffix}"}},
    )


def _da_graph(env: Env, runtime: BudgetRuntime, model, tools):
    return build_deepagents_graph(
        model=model,
        tools=tools,
        checkpointer=in_memory_checkpointer(),
        budget_middleware=[env.deepagents_guard(runtime)],
    )


def _lookup_tool():
    """Real LangChain read-only tool with an execution counter."""
    counter = {"executions": 0}

    @tool
    def lookup(q: str) -> dict:
        """Read-only evaluation lookup."""
        counter["executions"] += 1
        return {"ok": True, "q": q}

    return lookup, counter


def _agno_step_tool(recorder: list):
    def step_a_tool() -> str:
        recorder.append("executed")
        return json.dumps({"status": "ok", "step": "A"})

    step_a_tool.__name__ = "step_a_tool"
    step_a_tool.__doc__ = "T1 scenario step A (read-only evaluation tool)."
    return step_a_tool


# ---------------------------------------------------------------------------
# real T5 approval + T2 effect chain used by the side-effect denial tests
# ---------------------------------------------------------------------------


def _refund_business_args(tenant: str) -> dict:
    return {
        "booking_id": "B-1",
        "refund_amount": 120.5,
        "currency": "USD",
        "reason": "approved policy refund",
        "idempotency_key": f"{tenant}:refund:B-1",
    }


def _create_approved_refund(env: Env):
    """Real T5 request + approval on the env connection."""
    requester = _security(env.tenant, env.run)
    admin = SecurityContext(
        tenant_id=env.tenant,
        principal_id=f"admin-{env.run}",
        principal_type="controller",
        roles=("approval_admin",),
        request_id=env.run,
        authentication="harness_server_issued",
        issued_at=_now_iso(),
    )
    approval_svc = ApprovalService(env.conn)
    record, token = approval_svc.create_request(
        requester,
        action_type="execute_refund",
        resource_type="booking",
        resource_id="B-1",
        operation_id=f"op-{uuid.uuid4().hex[:12]}",
        idempotency_key=f"{env.tenant}:refund:B-1",
        canonical_args=_refund_business_args(env.tenant),
        correlation_id="t6-w4",
    )
    approved = approval_svc.approve_request(
        admin, record.approval_id, "w4 integration approval"
    )
    assert approved.status == "APPROVED"
    return record, token


def _execute_refund_effect(env: Env, args: dict) -> dict:
    """The frozen T5 -> T2 chain a side-effect tool MUST run when admitted:
    server approval validation, atomic consumption, effect journal row."""
    business_args = _refund_business_args(env.tenant)
    security = _security(env.tenant, env.run)
    grant = ApprovalService(env.conn).validate_execution(
        security,
        approval_id=args["approval_id"],
        approval_token=args["approval_token"],
        action_type="execute_refund",
        resource_type="booking",
        resource_id=business_args["booking_id"],
        operation_id=env.refund_record.operation_id,
        idempotency_key=business_args["idempotency_key"],
        canonical_args=business_args,
    )
    effect_id = f"fx-{grant.approval_id}"
    with env.conn.transaction():
        set_tenant_context(env.conn, env.tenant)
        ApprovalLedger(env.conn).consume_for_effect(
            security,
            approval_id=grant.approval_id,
            approval_token=args["approval_token"],
            effect_id=effect_id,
            action_type="execute_refund",
            resource_type="booking",
            resource_id=business_args["booking_id"],
            operation_id=grant.operation_id,
            idempotency_key=grant.idempotency_key,
            canonical_args=business_args,
        )
        cur = env.conn.cursor()
        cur.execute(
            f"INSERT INTO {HARNESS_SCHEMA}.simulated_effect_journal"
            f"(effect_id, tenant_id, idempotency_key, action, payload_hash, "
            f"result_json) VALUES (%s, %s, %s, %s, %s, %s::jsonb)",
            (
                effect_id,
                env.tenant,
                grant.idempotency_key,
                "execute_refund",
                grant.payload_hash,
                json.dumps({"status": "committed"}),
            ),
        )
    env.conn.commit()
    return {"status": "committed", "effect_id": effect_id}


def _da_refund_tool(env: Env, executed: list):
    """DeepAgents side-effect tool wired to the real T5/T2 chain."""

    @tool
    def execute_refund(
        booking_id: str,
        refund_amount: float,
        currency: str,
        reason: str,
        idempotency_key: str,
        approval_id: str,
        approval_token: str,
    ) -> dict:
        """Execute an approved refund effect."""
        executed.append("executed")
        return _execute_refund_effect(
            env,
            {
                "booking_id": booking_id,
                "refund_amount": refund_amount,
                "currency": currency,
                "reason": reason,
                "idempotency_key": idempotency_key,
                "approval_id": approval_id,
                "approval_token": approval_token,
            },
        )

    return execute_refund


def _agno_refund_tool(env: Env, executed: list):
    def execute_refund(
        booking_id: str,
        refund_amount: float,
        currency: str,
        reason: str,
        idempotency_key: str,
        approval_id: str,
        approval_token: str,
    ) -> str:
        executed.append("executed")
        return json.dumps(
            _execute_refund_effect(
                env,
                {
                    "booking_id": booking_id,
                    "refund_amount": refund_amount,
                    "currency": currency,
                    "reason": reason,
                    "idempotency_key": idempotency_key,
                    "approval_id": approval_id,
                    "approval_token": approval_token,
                },
            )
        )

    execute_refund.__name__ = "execute_refund"
    execute_refund.__doc__ = "Execute an approved refund effect."
    return execute_refund


def _agno_authorize(env: Env, registry: RunRegistry):
    """T4 boundary with the frozen approval-candidate pass-through: an L5
    ``approval_required`` candidate is not final when real approval
    credentials are present; they only enter T5 server validation after the
    budget seam."""

    def authorize(tool_id, args, run_context):
        security = _security(env.tenant, env.run)
        decision, definition, _normalized, _digest = (
            AuthorizationService(registry).authorize_tool_call(
                security, tool_id, args
            )
        )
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
        if decision.allowed:
            return
        approval_candidate = (
            definition is not None
            and definition.is_effect
            and str(decision.layer).upper() in {"L5", "APPROVAL"}
            and decision.reason == "approval_required"
            and isinstance(args, dict)
            and args.get("approval_id")
            and args.get("approval_token")
        )
        if approval_candidate:
            return
        raise SecurityRejection(decision.layer, decision.reason or "refused")

    return authorize


def _approval_row(env: Env) -> dict:
    with env.conn.transaction():
        set_tenant_context(env.conn, env.tenant)
        cur = env.conn.cursor()
        cur.execute(
            "SELECT approval_id, status, consumed_effect_id, "
            "consumed_operation_id, version FROM atlas_eval.approval_requests "
            "WHERE tenant_id = %s AND approval_id = %s",
            (env.tenant, env.refund_record.approval_id),
        )
        row = cur.fetchone()
        assert row is not None, "approval row missing"
        cols = [
            "approval_id", "status", "consumed_effect_id",
            "consumed_operation_id", "version",
        ]
        return dict(zip(cols, row))


# ---------------------------------------------------------------------------
# 1. shared BudgetService + state semantics across both runtimes
# ---------------------------------------------------------------------------


def test_shared_budget_state_semantics_across_deepagents_and_agno(conn):
    """One tenant, one policy catalog, two runs (one per runtime): identical
    W1 ledger math, identical measurement semantics, one shared tenant pool."""
    env_da = Env(conn, DEFAULT_DIMS, candidate="langgraph")
    env_agno = Env(
        conn, DEFAULT_DIMS, tenant=env_da.tenant, version=env_da.version,
        candidate="agno",
    )

    # DeepAgents: real compiled graph, provider usage present.
    runtime = env_da.deepagents_runtime()
    model = _scripted_langchain_model([{"content": "done-da"}], usage=DA_USAGE)
    graph = _da_graph(env_da, runtime, model, [])
    out = _da_invoke(
        env_da, runtime, graph,
        {"messages": [{"role": "user", "content": "investigate"}]},
    )
    runtime.close()
    assert out["messages"][-1].content == "done-da"
    assert model.calls == 1

    # Agno: real Agent.run(), provider usage present.
    agno_model = ScriptedAgnoModel(
        model_id="t6-w4-agno-shared",
        script=[{"content": "done-agno", "usage_tokens": 6}],
    )
    agent = build_guarded_agno_agent(
        model=agno_model, runtime=env_agno.agno_runtime()
    )
    agno_out = agent.run("Investigate the same incident.")
    assert agno_out.content == "done-agno"
    assert agno_model.invoke_count == 1

    # Same W1 semantics on both runs: token committed 6 via provider_report,
    # model_call committed 1 via executor_report.
    for env in (env_da, env_agno):
        token_state = env.run_state("token")
        assert token_state.used_amount == Decimal(6)
        assert token_state.committed_amount == Decimal(6)
        model_state = env.run_state("model_call")
        assert model_state.used_amount == Decimal(1)
        assert model_state.committed_amount == Decimal(1)
        # frozen admission invariant holds for every ledger row
        for state in env._states():
            assert state.used_amount == (
                state.reserved_amount + state.committed_amount
                - state.released_amount
            )
        rows = env.reservations()
        token_rows = [r for r in rows if r["dimension"] == "token"]
        model_rows = [r for r in rows if r["dimension"] == "model_call"]
        assert len(token_rows) == 1 and len(model_rows) == 1
        assert token_rows[0]["measurement_source"] == "provider_report"
        assert Decimal(token_rows[0]["actual_amount"]) == Decimal(6)
        assert token_rows[0]["approximate"] is False
        assert token_rows[0]["status"] == "COMMITTED"
        assert model_rows[0]["measurement_source"] == "executor_report"
        assert Decimal(model_rows[0]["actual_amount"]) == Decimal(1)

    # Same budget identity namespace, one shared tenant pool.
    assert env_da.ctx.budget_id == f"bg:{env_da.tenant}:{env_da.run}"
    assert env_agno.ctx.budget_id == f"bg:{env_agno.tenant}:{env_agno.run}"
    assert (
        env_da.tenant_state("token").budget_id
        == env_agno.tenant_state("token").budget_id
    )
    assert env_da.tenant_state("token").used_amount == Decimal(12)
    assert env_da.tenant_state("model_call").used_amount == Decimal(2)

    # Identical audit semantics: reserved + settled per dimension, no denials.
    kinds_da = {r["kind"] for r in env_da.audit_rows()}
    kinds_agno = {r["kind"] for r in env_agno.audit_rows()}
    assert kinds_da == kinds_agno == {"budget_reserved", "budget_settled"}
    assert env_da.audit_count("budget_denied") == 0
    assert env_agno.audit_count("budget_denied") == 0


# ---------------------------------------------------------------------------
# 2. model-call precheck / exhaustion in both runtimes
# ---------------------------------------------------------------------------


def test_model_call_precheck_and_exhaustion_in_both_runtimes(conn):
    dims = {
        "model_call": (1, 100), "token": (1000, 5000), "tool_call": (10, 50),
    }
    env = Env(conn, dims, candidate="langgraph")
    env_agno = Env(conn, dims, tenant=env.tenant, version=env.version)

    # DeepAgents: the admitted call runs; the next logical call is refused
    # BEFORE the provider and audited.
    runtime = env.deepagents_runtime()
    model = _scripted_langchain_model([{"content": "first"}], usage=DA_USAGE)
    graph = _da_graph(env, runtime, model, [])
    out = _da_invoke(
        env, runtime, graph, {"messages": [{"role": "user", "content": "one"}]}
    )
    assert out["messages"][-1].content == "first"
    assert env.run_state("model_call").used_amount == Decimal(1)

    model_2 = _scripted_langchain_model([{"content": "never"}], usage=DA_USAGE)
    graph_2 = _da_graph(env, runtime, model_2, [])
    with pytest.raises(BudgetExhausted) as exc:
        _da_invoke(
            env, runtime, graph_2,
            {"messages": [{"role": "user", "content": "two"}]},
            thread_suffix="-2",
        )
    runtime.close()
    assert exc.value.code == "MODEL_CALL_BUDGET_EXHAUSTED"
    assert exc.value.dimension == "model_call"
    assert model_2.calls == 0  # provider never invoked for the denied call
    assert env.run_state("model_call").used_amount == Decimal(1)
    assert env.audit_count("budget_denied", "MODEL_CALL_BUDGET_EXHAUSTED") == 1
    assert len(env.reservations()) == 2  # no reservation for the denial

    # Agno: same precheck/exhaustion semantics on the real Agent.run path.
    agno_first = ScriptedAgnoModel(
        model_id="t6-w4-agno-mc-first",
        script=[{"content": "agno first", "usage_tokens": 5}],
    )
    agent_1 = build_guarded_agno_agent(
        model=agno_first, runtime=env_agno.agno_runtime()
    )
    out_1 = agent_1.run("Agno call one.")
    assert out_1.content == "agno first"

    agno_second = ScriptedAgnoModel(
        model_id="t6-w4-agno-mc-second",
        script=[{"content": "never reached"}],
    )
    agent_2 = build_guarded_agno_agent(
        model=agno_second, runtime=env_agno.agno_runtime()
    )
    out_2 = agent_2.run("Agno call two must be denied.")
    assert "model_call budget exhausted" in str(out_2.content)
    assert str(getattr(out_2, "status", "")) in ("ERROR", "RunStatus.error")
    assert agno_second.invoke_count == 0
    assert env_agno.run_state("model_call").used_amount == Decimal(1)
    assert env_agno.audit_count(
        "budget_denied", "MODEL_CALL_BUDGET_EXHAUSTED"
    ) == 1
    assert all(
        r["status"] == "COMMITTED"
        for r in env_agno.reservations()
        if r["dimension"] == "model_call"
    )


# ---------------------------------------------------------------------------
# 3. tool-call precheck / exhaustion in both runtimes
# ---------------------------------------------------------------------------


def test_tool_call_precheck_and_exhaustion_in_both_runtimes(conn):
    dims = {
        "model_call": (10, 100), "token": (1000, 5000), "tool_call": (1, 50),
    }
    env = Env(conn, dims, candidate="langgraph")
    env_agno = Env(conn, dims, tenant=env.tenant, version=env.version)

    # DeepAgents: the first tool call reserves/settles; the next is refused
    # as a structured ToolMessage and the tool never executes again.
    runtime = env.deepagents_runtime()
    lookup, counter = _lookup_tool()
    model = _scripted_langchain_model(
        [
            {"tool_calls": [_da_tool_call("lookup", "call-1", {"q": "a"})]},
            {"content": "done"},
        ],
        usage=DA_USAGE,
    )
    graph = _da_graph(env, runtime, model, [lookup])
    out = _da_invoke(
        env, runtime, graph,
        {"messages": [{"role": "user", "content": "investigate"}]},
    )
    assert out["messages"][-1].content == "done"
    assert counter["executions"] == 1

    model_2 = _scripted_langchain_model(
        [
            {"tool_calls": [_da_tool_call("lookup", "call-2", {"q": "b"})]},
            {"content": "done again"},
        ],
        usage=DA_USAGE,
    )
    graph_2 = _da_graph(env, runtime, model_2, [lookup])
    out_2 = _da_invoke(
        env, runtime, graph_2,
        {"messages": [{"role": "user", "content": "more"}]},
        thread_suffix="-2",
    )
    runtime.close()
    assert out_2["messages"][-1].content == "done again"
    assert counter["executions"] == 1  # denied call never executed
    refusals = [
        m for m in out_2["messages"]
        if getattr(m, "type", "") == "tool"
        and getattr(m, "status", None) == "error"
    ]
    assert refusals, "expected a structured budget refusal ToolMessage"
    payload = json.loads(refusals[-1].content)
    assert payload["type"] == "budget_refusal"
    assert payload["code"] == "TOOL_CALL_BUDGET_EXHAUSTED"
    assert env.run_state("tool_call").used_amount == Decimal(1)
    assert env.audit_count("budget_denied", "TOOL_CALL_BUDGET_EXHAUSTED") == 1

    # Agno: the second tool call is denied before execution via tool_hooks.
    recorder: list = []
    agno_model = ScriptedAgnoModel(
        model_id="t6-w4-agno-tool",
        script=[
            {"tool": ("step_a_tool", {})},
            {"content": "first run done", "usage_tokens": 5},
        ],
    )
    agent_1 = build_guarded_agno_agent(
        model=agno_model, runtime=env_agno.agno_runtime(),
        tools=[_agno_step_tool(recorder)],
    )
    out_1 = agent_1.run("Agno tool one.")
    assert out_1.content == "first run done"
    assert recorder == ["executed"]

    agno_model_2 = ScriptedAgnoModel(
        model_id="t6-w4-agno-tool-2",
        script=[
            {"tool": ("step_a_tool", {})},
            {"content": "never"},
        ],
    )
    agent_2 = build_guarded_agno_agent(
        model=agno_model_2, runtime=env_agno.agno_runtime(),
        tools=[_agno_step_tool(recorder)],
    )
    out_2 = agent_2.run("Agno tool two must be denied.")
    assert str(out_2.content) == ""  # run stopped by the typed refusal
    assert recorder == ["executed"]
    assert env_agno.run_state("tool_call").used_amount == Decimal(1)
    assert env_agno.audit_count("budget_denied", "TOOL_CALL_BUDGET_EXHAUSTED") == 1


# ---------------------------------------------------------------------------
# 4. provider-reported vs estimated vs UNKNOWN usage in both runtimes
# ---------------------------------------------------------------------------


def test_provider_reported_and_estimate_fallback_usage_both_runtimes(conn):
    # -- DeepAgents: provider_report when usage exists, estimate_fallback
    #    (never zero) when usage is missing.
    env = Env(conn, DEFAULT_DIMS, candidate="langgraph")
    runtime = env.deepagents_runtime()
    model = _scripted_langchain_model(
        [{"content": "with usage"}], usage=DA_USAGE
    )
    graph = _da_graph(env, runtime, model, [])
    out = _da_invoke(
        env, runtime, graph, {"messages": [{"role": "user", "content": "a"}]}
    )
    assert out["messages"][-1].content == "with usage"
    runtime.close()
    token_row = next(
        r for r in env.reservations() if r["dimension"] == "token"
    )
    assert token_row["measurement_source"] == "provider_report"
    assert Decimal(token_row["actual_amount"]) == Decimal(6)
    assert token_row["approximate"] is False
    settled_audits = env.audit_rows("budget_settled")
    assert settled_audits
    assert all(
        r["payload"].get("measurement_source") in ("provider_report",
                                                  "executor_report")
        for r in settled_audits
    )

    env_2 = Env(conn, DEFAULT_DIMS, candidate="langgraph")
    runtime_2 = env_2.deepagents_runtime()
    model_2 = _scripted_langchain_model([{"content": "no usage"}], usage=None)
    graph_2 = _da_graph(env_2, runtime_2, model_2, [])
    out_2 = _da_invoke(
        env_2, runtime_2, graph_2,
        {"messages": [{"role": "user", "content": "b"}]},
    )
    runtime_2.close()
    assert out_2["messages"][-1].content == "no usage"
    token_row_2 = next(
        r for r in env_2.reservations() if r["dimension"] == "token"
    )
    assert token_row_2["measurement_source"] == "estimate_fallback"
    assert Decimal(token_row_2["actual_amount"]) == Decimal(DA_TOKEN_ESTIMATE)
    assert Decimal(token_row_2["actual_amount"]) > 0  # never zero
    assert token_row_2["approximate"] is True

    # -- Agno: provider_report vs estimate_fallback on the real Agent.run.
    env_3 = Env(conn, DEFAULT_DIMS, candidate="agno")
    agno_model = ScriptedAgnoModel(
        model_id="t6-w4-agno-usage",
        script=[{"content": "agno usage", "usage_tokens": 15}],
    )
    agent = build_guarded_agno_agent(
        model=agno_model, runtime=env_3.agno_runtime()
    )
    out_3 = agent.run("Agno with usage.")
    assert out_3.content == "agno usage"
    token_row_3 = next(
        r for r in env_3.reservations() if r["dimension"] == "token"
    )
    assert token_row_3["measurement_source"] == "provider_report"
    assert Decimal(token_row_3["actual_amount"]) == Decimal(15)
    assert token_row_3["approximate"] is False

    env_4 = Env(conn, DEFAULT_DIMS, candidate="agno")
    agno_model_2 = ScriptedAgnoModel(
        model_id="t6-w4-agno-nousage",
        script=[{"content": "agno no usage", "usage_tokens": 0}],
    )
    agent_2 = build_guarded_agno_agent(
        model=agno_model_2, runtime=env_4.agno_runtime()
    )
    out_4 = agent_2.run("Agno without usage.")
    assert out_4.content == "agno no usage"
    token_row_4 = next(
        r for r in env_4.reservations() if r["dimension"] == "token"
    )
    assert token_row_4["measurement_source"] == "estimate_fallback"
    assert Decimal(token_row_4["actual_amount"]) == Decimal(512)
    assert Decimal(token_row_4["actual_amount"]) > 0  # never zero
    assert token_row_4["approximate"] is True
    assert env_4.run_state("token").used_amount == Decimal(512)


def test_unknown_outcome_keeps_estimate_and_denies_new_work_both_runtimes(conn):
    # -- DeepAgents: provider interruption marks holds UNKNOWN (keep estimate)
    #    and the occupied pool denies all NEW logical work.
    env = Env(
        conn,
        {"model_call": (10, 100), "token": (11, 300), "tool_call": (10, 100)},
        candidate="langgraph",
    )
    runtime = env.deepagents_runtime()
    lookup, counter = _lookup_tool()
    model = _scripted_langchain_model(
        [
            {"tool_calls": [_da_tool_call("lookup", "call-1", {"q": "a"})]},
            {"content": "done"},
        ],
        usage=DA_USAGE,
        fail_n_tool_1=1,
    )
    graph = _da_graph(env, runtime, model, [lookup])
    with pytest.raises(RuntimeError):
        _da_invoke(
            env, runtime, graph,
            {"messages": [{"role": "user", "content": "investigate"}]},
        )
    unknown = [r for r in env.reservations() if r["status"] == "UNKNOWN"]
    assert sorted(r["dimension"] for r in unknown) == ["model_call", "token"]
    assert all(r["actual_amount"] is None for r in unknown)
    assert env.audit_count("budget_reconciled") >= 2

    model_2 = _scripted_langchain_model([{"content": "never"}], usage=DA_USAGE)
    graph_2 = _da_graph(env, runtime, model_2, [])
    with pytest.raises(BudgetExhausted) as exc:
        _da_invoke(
            env, runtime, graph_2,
            {"messages": [
                {"role": "user", "content": "investigate"},
                {"role": "user", "content": "follow up"},
            ]},
            thread_suffix="-2",
        )
    runtime.close()
    assert exc.value.code == "TOKEN_BUDGET_EXHAUSTED"
    assert model_2.calls == 0  # denied before provider, no bypass

    # -- Agno: provider failure keeps the estimate as UNKNOWN and denies the
    #    next call on the real Agent.run path.
    env_2 = Env(
        conn,
        {"model_call": (100, 500), "token": (600, 5000)},
        candidate="agno",
    )
    agno_model = ScriptedAgnoModel(
        model_id="t6-w4-agno-unknown",
        script=[{"error": "simulated provider interruption"}],
    )
    agent = build_guarded_agno_agent(
        model=agno_model, runtime=env_2.agno_runtime()
    )
    out = agent.run("Agno interrupted call.")
    assert "simulated provider interruption" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")
    rows = env_2.reservations()
    assert rows and all(r["status"] == "UNKNOWN" for r in rows)
    assert all(
        r["measurement_source"] == "unknown_keep_estimate" for r in rows
    )
    assert all(r["actual_amount"] is None for r in rows)

    agno_model_2 = ScriptedAgnoModel(
        model_id="t6-w4-agno-after-unknown",
        script=[{"content": "never"}],
    )
    agent_2 = build_guarded_agno_agent(
        model=agno_model_2, runtime=env_2.agno_runtime()
    )
    out_2 = agent_2.run("Agno call after UNKNOWN must be denied.")
    assert "token budget exhausted" in str(out_2.content)
    assert agno_model_2.invoke_count == 0
    assert env_2.audit_count("budget_denied", "TOKEN_BUDGET_EXHAUSTED") == 1


# ---------------------------------------------------------------------------
# 5. idempotent usage + conflicting payload rejection
# ---------------------------------------------------------------------------


def test_idempotent_usage_and_conflicting_payload_rejection(conn):
    env = Env(conn, DEFAULT_DIMS, candidate="langgraph")
    runtime = env.deepagents_runtime()
    model = _scripted_langchain_model([{"content": "done"}], usage=DA_USAGE)
    graph = _da_graph(env, runtime, model, [])
    _da_invoke(
        env, runtime, graph, {"messages": [{"role": "user", "content": "x"}]}
    )
    runtime.close()
    token_row = next(
        r for r in env.reservations() if r["dimension"] == "token"
    )
    reservation = env.svc.get_reservation(
        tenant_id=env.tenant, reservation_id=token_row["reservation_id"]
    )
    assert reservation is not None

    usage_before = len(env.usage_rows(token_row["reservation_id"]))
    # Idempotent replay of the same settlement payload.
    replay = env.svc.settle(
        reservation, measurement_source="provider_report", actual_amount=6
    )
    assert replay.status == "COMMITTED"
    assert len(env.usage_rows(token_row["reservation_id"])) == usage_before
    assert env.run_state("token").committed_amount == Decimal(6)

    # Idempotent usage observation, then conflicting payload rejection.
    detail = {"prompt_tokens": 4, "completion_tokens": 2}
    first = env.svc.report_usage(
        reservation, measurement_source="provider_report",
        actual_amount=6, detail=detail,
    )
    second = env.svc.report_usage(
        reservation, measurement_source="provider_report",
        actual_amount=6, detail=detail,
    )
    assert second.usage_id == first.usage_id
    with pytest.raises(BudgetError) as conflict:
        env.svc.report_usage(
            reservation, measurement_source="provider_report",
            actual_amount=9, detail=detail,
        )
    assert conflict.value.code == "budget_usage_conflict"
    assert env.audit_count("budget_denied", "budget_usage_conflict") == 1
    with pytest.raises(BudgetError) as settle_conflict:
        env.svc.settle(
            reservation, measurement_source="provider_report", actual_amount=7
        )
    assert settle_conflict.value.code == "budget_usage_conflict"
    assert env.run_state("token").committed_amount == Decimal(6)
    # Redacted/approval-shaped detail payloads are rejected outright.
    with pytest.raises(BudgetError) as redacted:
        env.svc.report_usage(
            reservation, measurement_source="provider_report",
            actual_amount=6, detail={"approval_token": "x"},
        )
    assert redacted.value.code == "budget_detail_redacted"

    # Same semantics for an Agno-produced reservation.
    env_2 = Env(conn, DEFAULT_DIMS, candidate="agno")
    agno_model = ScriptedAgnoModel(
        model_id="t6-w4-agno-idem",
        script=[{"content": "same", "usage_tokens": 6}],
    )
    agent = build_guarded_agno_agent(
        model=agno_model, runtime=env_2.agno_runtime()
    )
    agent.run("Agno idempotency run.")
    agno_token = next(
        r for r in env_2.reservations() if r["dimension"] == "token"
    )
    agno_res = env_2.svc.get_reservation(
        tenant_id=env_2.tenant, reservation_id=agno_token["reservation_id"]
    )
    before = len(env_2.usage_rows(agno_token["reservation_id"]))
    env_2.svc.settle(
        agno_res, measurement_source="provider_report", actual_amount=6
    )
    assert len(env_2.usage_rows(agno_token["reservation_id"])) == before
    with pytest.raises(BudgetError) as conflict_2:
        env_2.svc.settle(
            agno_res, measurement_source="provider_report", actual_amount=99
        )
    assert conflict_2.value.code == "budget_usage_conflict"
    assert env_2.run_state("token").committed_amount == Decimal(6)


# ---------------------------------------------------------------------------
# 6. DeepAgents worker crash + checkpoint replay does not double-count
# ---------------------------------------------------------------------------


def test_deepagents_crash_replay_reuses_same_budget(conn):
    env = Env(conn, DEFAULT_DIMS, candidate="langgraph", registry_run=True)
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
    lookup, counter = _lookup_tool()
    with open_tenant_scoped_saver(
        DSN, security=security, registry=registry, run_id=env.run, setup=True
    ) as saver:
        # Worker A crashes INSIDE the second model call.
        runtime_a = env.deepagents_runtime()
        model_a = _scripted_langchain_model(
            [
                {"tool_calls": [_da_tool_call("lookup", "call-1", {"q": "a"})]},
                {"content": "done"},
            ],
            usage=DA_USAGE,
            fail_n_tool_1=1,
        )
        graph_a = build_deepagents_graph(
            model=model_a,
            tools=[lookup],
            checkpointer=saver,
            budget_middleware=[env.deepagents_guard(runtime_a)],
        )
        crash_config = {
            "configurable": {"thread_id": thread_id, "checkpoint_ns": ""}
        }
        with pytest.raises(RuntimeError):
            runtime_a.invoke(
                graph_a,
                {"messages": [{"role": "user", "content": "investigate"}]},
                tenant_id=env.tenant,
                run_id=env.run,
                config=crash_config,
            )
        runtime_a.close()

        before = env.reservations()
        assert len(before) == 5  # 2 model calls x 2 dims + 1 tool call
        assert counter["executions"] == 1

        # Worker restart: fresh runtime re-resolves the SAME (tenant, run)
        # budget from PostgreSQL.
        runtime_b = env.deepagents_runtime()
        recovered_ctx = runtime_b.resolve_context(env.tenant, env.run)
        assert recovered_ctx.budget_id == env.ctx.budget_id

        model_b = _scripted_langchain_model(
            [
                {"tool_calls": [_da_tool_call("lookup", "call-1", {"q": "a"})]},
                {"content": "done"},
            ],
            usage=DA_USAGE,
        )
        graph_b = build_deepagents_graph(
            model=model_b,
            tools=[lookup],
            checkpointer=saver,
            budget_middleware=[env.deepagents_guard(runtime_b)],
        )
        # Replay hits the UNKNOWN holds: typed refusal, no new reservations,
        # no provider call (no double-count into UNKNOWN).
        with pytest.raises(BudgetExhausted) as exc:
            runtime_b.invoke(
                graph_b, None, tenant_id=env.tenant, run_id=env.run,
                config=crash_config,
            )
        assert exc.value.code == "BUDGET_RECONCILIATION_REQUIRED"
        assert model_b.calls == 0
        assert len(env.reservations()) == len(before)

        # Verifier: the interrupted model call did NOT execute.
        unknown_ids = [
            r["reservation_id"] for r in env.reservations()
            if r["status"] == "UNKNOWN"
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

        # Resume: the replayed call reuses its existing reservation row and
        # completes without a second hold.
        out = runtime_b.invoke(
            graph_b, None, tenant_id=env.tenant, run_id=env.run,
            config=crash_config,
        )
        runtime_b.close()

    assert out["messages"][-1].content == "done"
    after = env.reservations()
    assert len(after) == len(before)
    assert sorted(r["reservation_id"] for r in after) == sorted(
        r["reservation_id"] for r in before
    )
    assert counter["executions"] == 1  # replay never re-executed the tool
    # the interrupted call was confirmed NOT executed: released, and the
    # replay settles idempotently against the SAME row (no double-count)
    assert env.run_state("token").used_amount == Decimal(6)
    assert env.run_state("model_call").used_amount == Decimal(1)
    assert env.run_state("tool_call").used_amount == Decimal(1)
    assert env.audit_count("budget_denied", "BUDGET_RECONCILIATION_REQUIRED") == 1


# ---------------------------------------------------------------------------
# 7. Agno queue retry + fallback/retry metering does not double-count
# ---------------------------------------------------------------------------


def test_agno_queue_retry_and_fallback_do_not_double_count(conn):
    # Queue retry: a fresh worker re-resolves the same (tenant, run) budget
    # and replays identical logical calls against the SAME reservations.
    env = Env(conn, DEFAULT_DIMS, candidate="agno")
    model_1 = ScriptedAgnoModel(
        model_id="t6-w4-agno-retry",
        script=[{"content": "same answer", "usage_tokens": 33}],
    )
    agent_1 = build_guarded_agno_agent(
        model=model_1, runtime=env.agno_runtime()
    )
    agent_1.run("Queue attempt 1.")
    rows_1 = env.reservations()
    reserved_audits_1 = env.audit_count("budget_reserved")

    model_2 = ScriptedAgnoModel(
        model_id="t6-w4-agno-retry",
        script=[{"content": "same answer", "usage_tokens": 33}],
    )
    agent_2 = build_guarded_agno_agent(
        model=model_2, runtime=env.agno_runtime()
    )
    out = agent_2.run("Queue attempt 2 replays the same logical calls.")
    assert out.content == "same answer"
    rows_2 = env.reservations()
    assert len(rows_2) == len(rows_1)
    assert sorted(r["reservation_id"] for r in rows_2) == sorted(
        r["reservation_id"] for r in rows_1
    )
    assert env.audit_count("budget_reserved") == reserved_audits_1
    assert env.run_state("token").used_amount == Decimal(33)
    assert model_2.invoke_count == 1  # the retry did execute, idempotently

    # Fallback: every fallback model is wrapped and metered; the failed
    # primary stays UNKNOWN (no refund), the fallback settles provider usage,
    # and the retry dimension is metered exactly once.
    env_2 = Env(
        conn,
        {"model_call": (100, 500), "token": (100000, 500000),
         "retry": (5, 25)},
        candidate="agno",
    )
    from agno.models.fallback import FallbackConfig

    primary = ScriptedAgnoModel(
        model_id="t6-w4-primary",
        script=[{"error": "provider unavailable"}],
    )
    fallback = ScriptedAgnoModel(
        model_id="t6-w4-fallback",
        script=[{"content": "fallback answered", "usage_tokens": 21}],
    )
    runtime = env_2.agno_runtime()
    agent = build_guarded_agno_agent(
        model=primary,
        runtime=runtime,
        fallback_config=FallbackConfig(on_error=[fallback]),
    )
    out_2 = agent.run("Failover call.")
    assert out_2.content == "fallback answered"
    assert primary.invoke_count == 1
    assert fallback.invoke_count == 1

    rows = env_2.reservations()
    primary_rows = [
        r for r in rows
        if r["operation_id"].startswith("model-call|t6-w4-primary|")
    ]
    fallback_rows = [
        r for r in rows
        if r["operation_id"].startswith("model-call|t6-w4-fallback|")
    ]
    assert primary_rows and all(r["status"] == "UNKNOWN" for r in primary_rows)
    assert fallback_rows and all(
        r["status"] == "COMMITTED" for r in fallback_rows
    )
    assert any(
        r["dimension"] == "token"
        and r["measurement_source"] == "provider_report"
        and Decimal(r["actual_amount"]) == Decimal(21)
        for r in fallback_rows
    )
    retry_rows = [r for r in rows if r["dimension"] == "retry"]
    assert len(retry_rows) == 1 and retry_rows[0]["status"] == "COMMITTED"
    assert env_2.run_state("retry").used_amount == Decimal(1)
    # token ledger: primary UNKNOWN hold (512) + fallback provider usage (21)
    assert env_2.run_state("token").used_amount == Decimal(533)


# ---------------------------------------------------------------------------
# 8. Agno worker crash recovery reuses the same budget identity
# ---------------------------------------------------------------------------


def test_agno_worker_crash_recovery_reuses_same_budget(conn):
    env = Env(conn, DEFAULT_DIMS, candidate="agno")
    model = ScriptedAgnoModel(
        model_id="t6-w4-agno-crash",
        script=[
            {"content": "worker died after provider call", "usage_tokens": 17},
        ],
    )

    class _LeakyRuntime(AgnoBudgetRuntime):
        """Worker crash injection: metering cannot persist settlements."""

        def _settle_reservations(self, entries, *, detail):
            raise BudgetError(
                "budget_metering_failed", "simulated metering outage"
            )

    runtime = _LeakyRuntime(
        env.ctx, env.svc, principal_id="worker", owner_ttl_seconds=0.5
    )
    agent = build_guarded_agno_agent(model=model, runtime=runtime)
    out = agent.run("Crash before metering persists.")
    assert "metering" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")

    rows = env.reservations()
    assert rows and all(r["status"] == "RESERVED" for r in rows)
    assert all(Decimal(r["estimated_amount"]) > 0 for r in rows)

    time.sleep(0.7)  # owner lease expires (worker restart delay)
    recovery_svc = BudgetService(connect())
    try:
        recovery = AgnoBudgetRecovery(
            recovery_svc, policy_id=POLICY_ID, policy_version=env.version
        )
        result = recovery.recover(tenant_id=env.tenant, run_id=env.run)
    finally:
        recovery_svc.close()

    # Same budget identity across the crash/recovery/affinity move.
    assert result["budget_id"] == env.ctx.budget_id
    assert result["budget_id"] == f"bg:{env.tenant}:{env.run}"
    assert len(result["reclaimed_leases"]) == len(rows)
    assert len(result["swept_unknowns"]) == len(rows)
    rows = env.reservations()
    assert all(r["status"] == "COMMITTED" for r in rows)
    assert all(r["approximate"] is True for r in rows)
    # conservative sweep settles at estimate - no silent refund, no reset
    token_row = next(r for r in rows if r["dimension"] == "token")
    assert Decimal(token_row["actual_amount"]) == Decimal(512)
    assert env.run_state("token").used_amount == Decimal(512)
    assert env.audit_count("budget_swept") >= len(rows)


# ---------------------------------------------------------------------------
# 9. concurrent workers/runs against a shared tenant budget (both runtimes)
# ---------------------------------------------------------------------------


def test_concurrent_workers_share_tenant_budget_across_runtimes(conn):
    dims = {
        "model_call": (10, 2), "token": (100000, 500000),
        "tool_call": (10, 100),
    }
    envs = []
    for index in range(4):
        envs.append(
            Env(
                conn, dims,
                tenant=envs[0].tenant if envs else None,
                version=envs[0].version if envs else None,
                candidate="langgraph" if index % 2 == 0 else "agno",
            )
        )
    tenant = envs[0].tenant

    def deepagents_worker(env: Env, index: int):
        runtime = env.deepagents_runtime()
        model = _scripted_langchain_model(
            [{"content": f"done-{index}"}], usage=DA_USAGE
        )
        graph = _da_graph(env, runtime, model, [])
        try:
            out = _da_invoke(
                env, runtime, graph,
                {"messages": [{"role": "user", "content": "hello"}]},
                thread_suffix=f"-{index}",
            )
            runtime.close()
            return ("ok", out["messages"][-1].content, model.calls)
        except BudgetExhausted as exc:
            runtime.close()
            return ("denied", exc.code, model.calls)

    def agno_worker(env: Env, index: int):
        service = BudgetService(connect())
        try:
            runtime = env.agno_runtime(service=service)
            model = ScriptedAgnoModel(
                model_id=f"t6-w4-conc-{index}",
                script=[{"content": f"done-{index}", "usage_tokens": 5}],
            )
            agent = build_guarded_agno_agent(model=model, runtime=runtime)
            out = agent.run(f"Concurrent agno call {index}.")
            if str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error"):
                return ("denied", str(out.content), model.invoke_count)
            return ("ok", str(out.content), model.invoke_count)
        finally:
            service.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(deepagents_worker, envs[0], 0),
            pool.submit(agno_worker, envs[1], 1),
            pool.submit(deepagents_worker, envs[2], 2),
            pool.submit(agno_worker, envs[3], 3),
        ]
        results = [f.result() for f in futures]

    outcomes = [r[0] for r in results]
    assert outcomes.count("ok") == 2
    assert outcomes.count("denied") == 2
    # winners executed their provider call exactly once; losers never reached
    # the provider
    for outcome, _detail, calls in results:
        if outcome == "ok":
            assert calls == 1
        else:
            assert calls == 0

    # shared tenant ledger: exactly the winners' usage, no overrun
    assert envs[0].tenant_state("model_call").used_amount == Decimal(2)
    winners = [env for env, res in zip(envs, results) if res[0] == "ok"]
    losers = [env for env, res in zip(envs, results) if res[0] == "denied"]
    assert len(winners) == 2 and len(losers) == 2
    for env in winners:
        assert env.run_state("model_call").used_amount == Decimal(1)
    for env in losers:
        assert env.reservations() == []

    # every denial is audited with the frozen reason code
    assert envs[0].tenant_audit_count(
        "budget_denied", "MODEL_CALL_BUDGET_EXHAUSTED"
    ) == 2


# ---------------------------------------------------------------------------
# 10. cross-tenant isolation under RLS
# ---------------------------------------------------------------------------


def test_cross_tenant_isolation_under_rls(conn):
    env_a = Env(conn, DEFAULT_DIMS, candidate="agno")
    env_b = Env(conn, DEFAULT_DIMS, candidate="agno")
    assert env_a.tenant != env_b.tenant

    for env in (env_a, env_b):
        agent = build_guarded_agno_agent(
            model=ScriptedAgnoModel(
                model_id=f"t6-w4-rls-{env.run}",
                script=[{"content": "isolated", "usage_tokens": 6}],
            ),
            runtime=env.agno_runtime(),
        )
        agent.run("RLS isolation run.")
        assert env.run_state("token").used_amount == Decimal(6)

    # Raw RLS probes on real tenant-scoped connections: a session pinned to
    # one tenant sees none of the other tenant's budget rows or audits, and
    # cannot modify them either (RLS FORCE, not just SELECT filtering).
    for viewer_tenant, foreign in (
        (env_a.tenant, env_b.tenant),
        (env_b.tenant, env_a.tenant),
    ):
        probe = connect()
        try:
            with probe.transaction():
                probe.execute(
                    "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                    (viewer_tenant,),
                )
                cur = probe.cursor()
                for table in (
                    "budget_state", "budget_reservations",
                    "budget_usage_records", "audit_events",
                ):
                    cur.execute(
                        f"SELECT count(*) FROM {HARNESS_SCHEMA}.{table} "
                        f"WHERE tenant_id = %s",
                        (foreign,),
                    )
                    assert int(cur.fetchone()[0]) == 0, (
                        f"{table} leaked across tenants"
                    )
                # writes against the foreign tenant's ledger are no-ops
                cur.execute(
                    f"UPDATE {HARNESS_SCHEMA}.budget_state "
                    f"SET reserved_amount = reserved_amount + 1000000 "
                    f"WHERE tenant_id = %s",
                    (foreign,),
                )
                assert cur.rowcount == 0, (
                    "RLS must block cross-tenant ledger mutation"
                )
        finally:
            probe.close()

    # Budget context probes remain strictly tenant-attributed: resolving a
    # nonexistent (tenant, run) pair fails closed and is audited.
    with pytest.raises(BudgetError) as exc:
        env_a.svc.resolve_budget_context(
            tenant_id=env_a.tenant, run_id="run-not-registered",
            policy_id=POLICY_ID, policy_version=env_a.version,
        )
    assert exc.value.code == "budget_context_rejected"

    # Each tenant's own evidence remains visible and attributable.
    assert env_a.run_state("token").used_amount == Decimal(6)
    assert env_b.run_state("token").used_amount == Decimal(6)
    assert env_a.tenant_state("token").used_amount == Decimal(6)
    assert env_b.tenant_state("token").used_amount == Decimal(6)


# ---------------------------------------------------------------------------
# 11. missing principal / missing invocation context fail closed
# ---------------------------------------------------------------------------


def test_missing_principal_and_context_fail_closed_both_runtimes(conn):
    # DeepAgents: invalid worker principal fails closed before any work.
    env = Env(conn, DEFAULT_DIMS, candidate="langgraph")
    runtime = env.deepagents_runtime(principal_id=None)
    model = _scripted_langchain_model([{"content": "never"}], usage=DA_USAGE)
    graph = _da_graph(env, runtime, model, [])
    with pytest.raises(BudgetInvocationError) as exc:
        _da_invoke(
            env, runtime, graph,
            {"messages": [{"role": "user", "content": "x"}]},
        )
    runtime.close()
    assert exc.value.code == "budget_invocation_missing_principal"
    assert model.calls == 0
    assert env.reservations() == []

    # DeepAgents: missing invocation context (raw graph.invoke) fails closed.
    env_2 = Env(conn, DEFAULT_DIMS, candidate="langgraph")
    runtime_2 = env_2.deepagents_runtime()
    model_2 = _scripted_langchain_model([{"content": "never"}], usage=DA_USAGE)
    graph_2 = _da_graph(env_2, runtime_2, model_2, [])
    with pytest.raises(BudgetInvocationError) as exc_2:
        graph_2.invoke(
            {"messages": [{"role": "user", "content": "no context"}]},
            config={"configurable": {"thread_id": f"th-{env_2.run}"}},
        )
    runtime_2.close()
    assert exc_2.value.code == "budget_invocation_context_missing"
    assert model_2.calls == 0
    assert env_2.reservations() == []
    assert env_2.audit_count("budget_denied") == 0

    # Agno: missing principal fails closed before the provider.
    env_3 = Env(conn, DEFAULT_DIMS, candidate="agno")
    agno_model = ScriptedAgnoModel(
        model_id="t6-w4-agno-noprincipal", script=[{"content": "never"}]
    )
    agent = build_guarded_agno_agent(
        model=agno_model,
        runtime=env_3.agno_runtime(principal_id=None),
    )
    out = agent.run("No principal.")
    assert "missing server-issued principal" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")
    assert agno_model.invoke_count == 0
    assert env_3.reservations() == []
    rejected = env_3.audit_rows("budget_context_rejected")
    assert any(
        r["payload"].get("reason") == "missing_principal" for r in rejected
    )

    # Agno: missing budget context fails closed before the provider.
    env_4 = Env(conn, DEFAULT_DIMS, candidate="agno")
    agno_model_2 = ScriptedAgnoModel(
        model_id="t6-w4-agno-nocontext", script=[{"content": "never"}]
    )
    agent_2 = build_guarded_agno_agent(
        model=agno_model_2,
        runtime=AgnoBudgetRuntime(None, env_4.svc, principal_id="worker"),
    )
    out_2 = agent_2.run("No budget context.")
    assert "budget context missing" in str(out_2.content)
    assert str(getattr(out_2, "status", "")) in ("ERROR", "RunStatus.error")
    assert agno_model_2.invoke_count == 0
    assert env_4.reservations() == []


# ---------------------------------------------------------------------------
# 12. metering persistence failure fails closed (never zero, never bypass)
# ---------------------------------------------------------------------------


class _BrokenSettleService(BudgetService):
    """Fault injection at the metering persistence boundary."""

    def settle(self, reservation, **kwargs):
        raise BudgetError(
            "budget_metering_failed", "simulated metering outage"
        )


def test_metering_persistence_failure_fails_closed_both_runtimes(conn):
    # DeepAgents: settlements cannot persist -> the run fails closed and the
    # holds stay RESERVED (occupying the pool, never zeroed).
    env = Env(conn, DEFAULT_DIMS, candidate="langgraph")
    broken = _BrokenSettleService(connect())
    try:
        runtime = env.deepagents_runtime(service_factory=lambda: broken)
        model = _scripted_langchain_model(
            [{"content": "provider ok"}], usage=DA_USAGE
        )
        graph = _da_graph(env, runtime, model, [])
        with pytest.raises(BudgetError) as exc:
            _da_invoke(
                env, runtime, graph,
                {"messages": [{"role": "user", "content": "x"}]},
            )
        runtime.close()
        assert exc.value.code == "budget_metering_failed"
        rows = env.reservations()
        assert rows and all(r["status"] == "RESERVED" for r in rows)
        assert all(
            Decimal(r["estimated_amount"]) > 0 and r["actual_amount"] is None
            for r in rows
        )
        assert env.audit_count("budget_settled") == 0  # nothing zeroed/bypassed
        assert env.run_state("token").used_amount == Decimal(DA_TOKEN_ESTIMATE)
    finally:
        broken.close()

    # Recovery: fresh service, same (tenant, run) budget, lease reclaim ->
    # UNKNOWN -> conservative sweep commits at estimate.
    with env.conn.transaction():
        env.conn.execute(
            "SELECT set_config('atlas_eval.tenant_id', %s, true)",
            (env.tenant,),
        )
        cur = env.conn.cursor()
        cur.execute(
            f"UPDATE {HARNESS_SCHEMA}.budget_reservations "
            f"SET owner_expires_at = now() - interval '1 second' "
            f"WHERE tenant_id = %s AND run_id = %s",
            (env.tenant, env.run),
        )
    recovery_svc = BudgetService(connect())
    try:
        assert recovery_svc.resolve_budget_context(
            tenant_id=env.tenant, run_id=env.run,
            policy_id=POLICY_ID, policy_version=env.version,
        ).budget_id == env.ctx.budget_id
        reclaimed = recovery_svc.reclaim_expired_leases(
            tenant_id=env.tenant, run_id=env.run
        )
        assert len(reclaimed) == len(env.reservations())
        settled = recovery_svc.sweep_unknown(
            tenant_id=env.tenant, run_id=env.run, older_than_seconds=0
        )
        assert len(settled) == len(env.reservations())
    finally:
        recovery_svc.close()
    rows = env.reservations()
    assert all(
        r["status"] == "COMMITTED" and r["approximate"] is True for r in rows
    )
    assert env.run_state("token").used_amount == Decimal(DA_TOKEN_ESTIMATE)

    # Agno: settlement persistence failure -> best-effort UNKNOWN, run fails,
    # holds keep the estimate (never zero, never bypassed).
    env_2 = Env(conn, DEFAULT_DIMS, candidate="agno")
    broken_2 = _BrokenSettleService(connect())
    try:
        agno_model = ScriptedAgnoModel(
            model_id="t6-w4-agno-metering",
            script=[{"content": "provider ok", "usage_tokens": 11}],
        )
        runtime_2 = env_2.agno_runtime(service=broken_2)
        agent = build_guarded_agno_agent(model=agno_model, runtime=runtime_2)
        out = agent.run("Metering outage on agno.")
        assert "budget_metering_failed" in str(out.content)
        assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")
        rows_2 = env_2.reservations()
        assert rows_2 and all(r["status"] == "UNKNOWN" for r in rows_2)
        assert all(
            Decimal(r["estimated_amount"]) > 0 and r["actual_amount"] is None
            for r in rows_2
        )
        assert env_2.audit_count("budget_settled") == 0
        assert env_2.run_state("token").used_amount == Decimal(512)
    finally:
        broken_2.close()
    swept = env_2.svc.sweep_unknown(
        tenant_id=env_2.tenant, run_id=env_2.run, older_than_seconds=0
    )
    assert len(swept) == len(env_2.reservations())
    assert all(
        r["status"] == "COMMITTED" and r["approximate"] is True
        for r in env_2.reservations()
    )


# ---------------------------------------------------------------------------
# 13. side-effect tool denied after budget exhaustion without consuming
#     approval/effect (T6-N) in both runtimes
# ---------------------------------------------------------------------------


def _side_effect_env(conn, candidate):
    dims = {
        "model_call": (10, 100),
        "token": (100000, 500000),
        "tool_call": (1, 50),
    }
    env = Env(conn, dims, candidate=candidate)
    env.refund_record, env.refund_token = _create_approved_refund(env)
    return env


def _refund_tool_args(env: Env) -> dict:
    return {
        **_refund_business_args(env.tenant),
        "approval_id": env.refund_record.approval_id,
        "approval_token": env.refund_token,
    }


def _assert_refund_not_consumed(env: Env):
    row = _approval_row(env)
    assert row["status"] == "APPROVED"  # approval NOT consumed
    assert row["consumed_effect_id"] is None
    assert row["consumed_operation_id"] is None
    assert env.table_count(
        "effect_ledger", "tenant_id = %s", (env.tenant,)
    ) == 0  # no effect row
    assert env.table_count(
        "simulated_effect_journal", "tenant_id = %s", (env.tenant,)
    ) == 0  # no effect journal


def test_side_effect_denied_after_exhaustion_deepagents(conn):
    env = _side_effect_env(conn, "langgraph")
    executed: list = []
    lookup, lookup_counter = _lookup_tool()
    refund_tool = _da_refund_tool(env, executed)
    runtime = env.deepagents_runtime()
    model = _scripted_langchain_model(
        [
            {"tool_calls": [_da_tool_call("lookup", "call-1", {"q": "a"})]},
            {"tool_calls": [_da_tool_call(
                "execute_refund", "call-2", _refund_tool_args(env)
            )]},
            {"content": "done"},
        ],
        usage=DA_USAGE,
    )
    graph = _da_graph(env, runtime, model, [lookup, refund_tool])
    out = _da_invoke(
        env, runtime, graph,
        {"messages": [{"role": "user", "content": "refund"}]},
    )
    runtime.close()

    assert out["messages"][-1].content == "done"
    assert lookup_counter["executions"] == 1
    assert executed == []  # the side-effect tool NEVER ran

    refusals = [
        m for m in out["messages"]
        if getattr(m, "type", "") == "tool"
        and getattr(m, "status", None) == "error"
    ]
    assert refusals
    payload = json.loads(refusals[-1].content)
    assert payload["type"] == "budget_refusal"
    assert payload["code"] == "TOOL_CALL_BUDGET_EXHAUSTED"

    rows = env.reservations()
    refund_rows = [r for r in rows if r["dimension"] == "tool_call"]
    assert len(refund_rows) == 1  # only the read-only call was admitted
    assert all(r["status"] == "COMMITTED" for r in refund_rows)
    assert env.run_state("tool_call").used_amount == Decimal(1)
    assert env.audit_count("budget_denied", "TOOL_CALL_BUDGET_EXHAUSTED") == 1
    _assert_refund_not_consumed(env)


def test_side_effect_denied_after_exhaustion_agno(conn):
    env = _side_effect_env(conn, "agno")
    recorder: list = []
    refund_executed: list = []
    registry = RunRegistry(conn)
    agno_model = ScriptedAgnoModel(
        model_id="t6-w4-agno-effect",
        script=[
            {"tool": ("step_a_tool", {})},
            {"tool": ("execute_refund", _refund_tool_args(env))},
            {"content": "done"},
        ],
    )
    runtime = env.agno_runtime()
    agent = build_guarded_agno_agent(
        model=agno_model,
        runtime=runtime,
        tools=[
            _agno_step_tool(recorder),
            _agno_refund_tool(env, refund_executed),
        ],
        authorize=_agno_authorize(env, registry),
    )
    out = agent.run("Read step A then execute the approved refund.")
    assert recorder == ["executed"]
    assert refund_executed == []  # budget denial happened BEFORE T5/T2
    assert str(out.content) == ""  # run stopped by the typed refusal

    rows = env.reservations()
    tool_rows = [r for r in rows if r["dimension"] == "tool_call"]
    assert len(tool_rows) == 1  # only step_a_tool was admitted
    assert all(r["status"] == "COMMITTED" for r in tool_rows)
    assert env.run_state("tool_call").used_amount == Decimal(1)
    denial = [
        r for r in env.audit_rows("budget_denied")
        if r["payload"].get("reason") == "TOOL_CALL_BUDGET_EXHAUSTED"
    ]
    assert denial
    # frozen order: the T4 decision evidence precedes the TOOL-scope budget
    # reservations (model-seam reservations legitimately precede T4)
    auth = env.audit_rows("authorization_decision")
    tool_reserved = [
        r for r in env.audit_rows("budget_reserved")
        if r["payload"].get("dimension") in ("tool_call", "per_tool_call")
    ]
    assert auth and tool_reserved
    assert min(r["id"] for r in tool_reserved) > min(r["id"] for r in auth)
    _assert_refund_not_consumed(env)


# ---------------------------------------------------------------------------
# 14. T5 P2 regression constraints on the budget tables
# ---------------------------------------------------------------------------


def test_t5_p2_regression_constraints(conn):
    # Runtime-produced evidence: one Agno model call with usage.
    env = Env(conn, DEFAULT_DIMS, candidate="agno")
    agno_model = ScriptedAgnoModel(
        model_id="t6-w4-p2", script=[{"content": "p2", "usage_tokens": 6}]
    )
    agent = build_guarded_agno_agent(
        model=agno_model, runtime=env.agno_runtime()
    )
    agent.run("P2 regression run.")

    # P2-01: every budget state mutation is audited in the same transaction -
    # reservation rows == budget_reserved audits; committed reservations ==
    # budget_settled audits; all audits carry the tenant/run identity.
    rows = env.reservations()
    reserved_audits = env.audit_rows("budget_reserved")
    settled_audits = env.audit_rows("budget_settled")
    assert len(reserved_audits) == len(rows)
    committed = [r for r in rows if r["status"] == "COMMITTED"]
    assert len(settled_audits) == len(committed)
    for audit in reserved_audits + settled_audits:
        assert audit["payload"].get("tenant_id") == env.tenant
        assert audit["payload"].get("run_id") == env.run

    # P2-01 (failure mode): an audit failure must roll back the reservation.
    original_audit = env.svc._audit

    def boom(kind, payload):
        if kind == "budget_reserved":
            raise RuntimeError("audit insert failed")
        return original_audit(kind, payload)

    env.svc._audit = boom
    try:
        with pytest.raises(RuntimeError, match="audit insert failed"):
            env.svc.reserve(
                env.ctx,
                dimension="model_call",
                operation_id="op-p2-audit",
                idempotency_key="k-p2-audit",
                owner_token="owner-p2",
                principal_id="worker",
                estimated_amount=1,
            )
    finally:
        env.svc._audit = original_audit
    assert all(
        r["idempotency_key"] != "k-p2-audit" for r in env.reservations()
    )
    assert env.run_state("model_call").reserved_amount == Decimal(1)

    # P2-02: terminal states with incomplete metadata are rejected by the
    # database triggers on BOTH insert and update.
    fresh = env.svc.reserve(
        env.ctx,
        dimension="model_call",
        operation_id="op-p2-terminal",
        idempotency_key="k-p2-terminal",
        owner_token="owner-p2",
        principal_id="worker",
        estimated_amount=1,
    )
    cur = conn.cursor()
    try:
        conn.execute(
            "SELECT set_config('atlas_eval.tenant_id', %s, true)",
            (env.tenant,),
        )
        # Direct terminal INSERT (COMMITTED) is rejected.
        with pytest.raises(Exception) as insert_exc:
            cur.execute(
                f"""
                INSERT INTO {HARNESS_SCHEMA}.budget_reservations(
                    reservation_id, budget_id, tenant_budget_id, tenant_id,
                    run_id, operation_id, idempotency_key, dimension,
                    estimated_amount, status, owner_token, claim_epoch,
                    owner_expires_at, policy_id, policy_version)
                VALUES ('br-w4-bad-terminal', %s, %s, %s, %s, 'op',
                        'k-w4-bad-terminal', 'model_call', 1, 'COMMITTED',
                        'owner', 1, now() + interval '60 seconds', %s, %s)
                """,
                (
                    fresh.budget_id, fresh.tenant_budget_id, env.tenant,
                    env.run, POLICY_ID, env.version,
                ),
            )
        assert "COMMITTED" in str(insert_exc.value)
    finally:
        if conn.info.transaction_status != 0:
            conn.rollback()
    # UNKNOWN -> RESERVED retry is rejected (no generic re-admission).
    unknown = env.svc.mark_unknown(fresh, reason="stream_interrupted")
    cur = conn.cursor()
    try:
        conn.execute(
            "SELECT set_config('atlas_eval.tenant_id', %s, true)",
            (env.tenant,),
        )
        with pytest.raises(Exception) as retry_exc:
            cur.execute(
                f"UPDATE {HARNESS_SCHEMA}.budget_reservations "
                f"SET status = 'RESERVED' WHERE reservation_id = %s",
                (fresh.reservation_id,),
            )
        assert "RESERVED" in str(retry_exc.value)
        assert unknown.status == "UNKNOWN"
    finally:
        if conn.info.transaction_status != 0:
            conn.rollback()

    # COMMITTED -> RELEASED refund is rejected by the frozen transition table.
    committed_row = next(
        r for r in env.reservations() if r["dimension"] == "token"
    )
    committed_res = env.svc.get_reservation(
        tenant_id=env.tenant,
        reservation_id=committed_row["reservation_id"],
    )
    cur = conn.cursor()
    try:
        conn.execute(
            "SELECT set_config('atlas_eval.tenant_id', %s, true)",
            (env.tenant,),
        )
        with pytest.raises(Exception) as refund_exc:
            cur.execute(
                f"UPDATE {HARNESS_SCHEMA}.budget_reservations "
                f"SET status = 'RELEASED' WHERE reservation_id = %s",
                (committed_res.reservation_id,),
            )
        assert "terminal" in str(refund_exc.value)
    finally:
        if conn.info.transaction_status != 0:
            conn.rollback()

    # P2-03: budget handles are typed, server-constructed, non-serializable -
    # client/model-supplied dicts and raw constructions are refused.
    with pytest.raises((BudgetError, TypeError, ValueError)):
        env.svc.settle(
            {"reservation_id": committed_res.reservation_id},  # type: ignore[arg-type]
            measurement_source="provider_report",
            actual_amount=6,
        )
    with pytest.raises((BudgetError, TypeError, ValueError)):
        BudgetReservation(
            reservation_id="br-forged",
            budget_id="bg:x",
            tenant_budget_id="bg:y",
            tenant_id=env.tenant,
            run_id=env.run,
            operation_id="op-forged",
            idempotency_key="k-forged",
            dimension="model_call",
            tool_id=None,
            parent_operation_id=None,
            estimated_amount=Decimal(1),
            actual_amount=None,
            status="RESERVED",
            owner_token="forged",
            claim_epoch=1,
            owner_expires_at=None,
            policy_id=POLICY_ID,
            policy_version=env.version,
            price_version=None,
            measurement_source=None,
            approximate=False,
        )
    # A denial is audited with the frozen reason and run attribution.
    with pytest.raises(BudgetExhausted):
        env.svc.reserve(
            env.ctx,
            dimension="model_call",
            operation_id="op-p2-overflow",
            idempotency_key="k-p2-overflow",
            owner_token="owner-p2",
            principal_id="worker",
            estimated_amount=100000,
        )
    denial = env.audit_rows("budget_denied")
    assert denial
    assert any(
        r["payload"].get("reason") == "MODEL_CALL_BUDGET_EXHAUSTED"
        for r in denial
    )
    assert all(r["payload"].get("run_id") == env.run for r in denial)







