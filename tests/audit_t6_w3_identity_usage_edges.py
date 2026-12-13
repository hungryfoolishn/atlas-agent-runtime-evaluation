"""T6FP-W3 audit-only tests: invocation identity + usage-mapping edges.

Independent auditor evidence for W3. These tests are NOT part of the frozen
test matrix; they demonstrate specific audit findings with real Agno 3.3.2
agents and real PostgreSQL. Each test maps to a finding ID in
docs/t6/formal-preflight/W3_AGNO_AND_METERING_INDEPENDENT_AUDIT.md.
"""

from __future__ import annotations

import os
import threading
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import pytest

from atlas_eval.agno_budget import AgnoBudgetRuntime, build_guarded_agno_agent
from atlas_eval.budget import BudgetPolicy, BudgetService, _SERVER_TOKEN
from atlas_eval.pg import HARNESS_SCHEMA, connect, ensure_harness_schema

pytest.importorskip("agno", reason="agno 3.3.2 runtime required")

from agno.metrics import MessageMetrics  # noqa: E402
from agno.models.base import Model  # noqa: E402
from agno.models.response import ModelResponse  # noqa: E402

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")
POLICY_ID = "t6-w3-audit"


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


@dataclass
class _UsageModel(Model):
    """Scripted model whose usage payload is fully controlled per call."""

    id: str = "t6-w3-audit-model"
    model_id: str = "t6-w3-audit-model"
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
            n = self._shared.get("count", 0)
            self._shared["count"] = n + 1
        entry = self.script[min(n, len(self.script) - 1)]
        return ModelResponse(
            role="assistant",
            content=entry.get("content", "done"),
            response_usage=entry.get("metrics"),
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
    def __init__(self, conn) -> None:
        self.conn = conn
        self.tenant = f"t6w3audit-{uuid.uuid4().hex[:10]}"
        self.run = f"t6w3auditrun-{uuid.uuid4().hex[:10]}"
        self.version = f"v-{uuid.uuid4().hex[:10]}"
        self.svc = BudgetService(conn)
        policies: list[BudgetPolicy] = []
        for dimension, (run_limit, tenant_limit) in {
            "model_call": (1000, 5000),
            "token": (1_000_000, 5_000_000),
            "retry": (10, 50),
        }.items():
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
                        estimate_value=Decimal(512),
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
                f"SELECT reservation_id, dimension, status, estimated_amount,"
                f" actual_amount, measurement_source, approximate "
                f"FROM {HARNESS_SCHEMA}.budget_reservations "
                f"WHERE tenant_id = %s AND run_id = %s "
                f"ORDER BY created_at, reservation_id",
                (self.tenant, self.run),
            )
            cols = [
                "reservation_id", "dimension", "status", "estimated_amount",
                "actual_amount", "measurement_source", "approximate",
            ]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def expire_leases(self) -> None:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            self.conn.execute(
                f"UPDATE {HARNESS_SCHEMA}.budget_reservations "
                f"SET owner_expires_at = now() - interval '1 second' "
                f"WHERE tenant_id = %s AND run_id = %s",
                (self.tenant, self.run),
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


def _tokens(*, total: Any = None, inp: Any = None, out: Any = None):
    return MessageMetrics(input_tokens=inp, output_tokens=out, total_tokens=total)


# ---------------------------------------------------------------------------
# T6FP-W3-001: same-count distinct invocation identity conflation
# ---------------------------------------------------------------------------


def test_audit_same_count_identical_usage_silent_replay_undercounts(conn):
    """Two DISTINCT provider calls with the same message count and identical
    usage share one reservation: the second real call is never metered."""
    env = Env(conn)
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    model_1 = _UsageModel(
        model_id="t6-w3-audit-model",
        script=[{"content": "answer", "metrics": _tokens(total=33, inp=20, out=13)}],
    )
    agent_1 = build_guarded_agno_agent(model=model_1, runtime=runtime)
    agent_1.run("Turn 1.")

    rows_1 = env.reservations()
    assert len([r for r in rows_1 if r["dimension"] == "token"]) == 1

    # A genuinely distinct second invocation (same run, same model, same
    # message count): the provider call runs for real.
    runtime_2 = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    model_2 = _UsageModel(
        model_id="t6-w3-audit-model",
        script=[{"content": "answer", "metrics": _tokens(total=33, inp=20, out=13)}],
    )
    agent_2 = build_guarded_agno_agent(model=model_2, runtime=runtime_2)
    agent_2.run("Turn 2 (distinct provider call, same message count).")
    assert model_2.invoke_count == 1  # second provider call really executed

    rows_2 = env.reservations()
    token_rows = [r for r in rows_2 if r["dimension"] == "token"]
    # FINDING: still exactly one token reservation; the second call's usage
    # is silently replayed, never metered, and carries no approximate marker.
    assert len(token_rows) == 1
    assert Decimal(token_rows[0]["actual_amount"]) == Decimal(33)
    assert token_rows[0]["approximate"] is False


def test_audit_same_count_different_usage_fails_closed_with_conflict(conn):
    """Distinct calls with the same message count but different usage collide:
    the second real provider call completes, then settlement raises
    budget_usage_conflict (fail-closed run failure caused by identity)."""
    env = Env(conn)
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    model_1 = _UsageModel(
        model_id="t6-w3-audit-model",
        script=[{"content": "answer", "metrics": _tokens(total=33, inp=20, out=13)}],
    )
    agent_1 = build_guarded_agno_agent(model=model_1, runtime=runtime)
    agent_1.run("Turn 1.")

    runtime_2 = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    model_2 = _UsageModel(
        model_id="t6-w3-audit-model",
        script=[{"content": "answer", "metrics": _tokens(total=77, inp=50, out=27)}],
    )
    agent_2 = build_guarded_agno_agent(model=model_2, runtime=runtime_2)
    out = agent_2.run("Turn 2 (distinct provider call, different usage).")
    assert model_2.invoke_count == 1  # provider call happened before failure
    assert "budget_usage_conflict" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")
    # The second call's usage (77) is lost: the conflation keeps the first
    # measurement and fails the run.
    token_rows = [r for r in env.reservations() if r["dimension"] == "token"]
    assert len(token_rows) == 1
    assert Decimal(token_rows[0]["actual_amount"]) == Decimal(33)


# ---------------------------------------------------------------------------
# T6FP-W3-002: malformed usage raises after a successful provider call
# ---------------------------------------------------------------------------


def test_audit_malformed_usage_string_fails_after_provider_call(conn):
    """A non-numeric usage total raises inside the seam AFTER the provider
    call succeeded: Agno metrics accumulation raises first, the wrapper
    failure path keeps UNKNOWN at estimate (never zero), and the recovery
    sweep settles it conservatively."""
    env = Env(conn)
    model = _UsageModel(
        model_id="t6-w3-audit-model",
        script=[{"content": "ok", "metrics": _tokens(total="not-a-number", inp=5, out=5)}],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)
    out = agent.run("Malformed usage payload.")
    # Agno's own metrics accumulation raises on the malformed payload after
    # the provider call succeeded; the wrapper's failure path keeps UNKNOWN.
    assert "unsupported operand" in str(out.content)
    assert str(getattr(out, "status", "")) in ("ERROR", "RunStatus.error")
    assert model.invoke_count == 1  # the provider call really happened
    rows = env.reservations()
    assert rows and all(r["status"] == "UNKNOWN" for r in rows)
    assert all(r["actual_amount"] is None for r in rows)
    assert all(r["measurement_source"] == "unknown_keep_estimate" for r in rows)

    # Recovery backstop keeps the estimate (never zero): UNKNOWN holds are
    # swept directly (lease reclaim only applies to RESERVED holds).
    env.expire_leases()
    recovered = env.svc.reclaim_expired_leases(tenant_id=env.tenant, run_id=env.run)
    assert len(recovered) == 0
    swept = env.svc.sweep_unknown(tenant_id=env.tenant, run_id=env.run)
    assert len(swept) == len(rows)
    rows = env.reservations()
    assert all(r["status"] == "COMMITTED" and r["approximate"] is True for r in rows)


# ---------------------------------------------------------------------------
# T6FP-W3-003: partial usage is settled as exact provider_report
# ---------------------------------------------------------------------------


def test_audit_partial_usage_settled_exact_not_approximate(conn):
    """A provider metrics object that reports only input_tokens (output
    missing/zero) is settled as PROVIDER_REPORTED with approximate=False,
    so a partial measurement is indistinguishable from a complete one."""
    env = Env(conn)
    model = _UsageModel(
        model_id="t6-w3-audit-model",
        script=[{"content": "ok", "metrics": _tokens(inp=10, out=0, total=0)}],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)
    out = agent.run("Partial usage payload.")
    assert out.content == "ok"
    token_row = next(r for r in env.reservations() if r["dimension"] == "token")
    assert token_row["measurement_source"] == "provider_report"
    assert Decimal(token_row["actual_amount"]) == Decimal(10)
    # FINDING: approximate is False although the measurement was partial.
    assert token_row["approximate"] is False
