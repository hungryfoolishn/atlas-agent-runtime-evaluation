"""T6FP-W3 audit-only tests: real streaming paths (sync + async).

No frozen-suite test drives agent.run(stream=True) / arun(stream=True), so
the BudgetGuardedModel response_stream / aresponse_stream seams have zero
coverage in the shipped suites. These audit tests exercise them with real
Agno 3.3.2 agents and a real PostgreSQL budget store and evidence:

- T6FP-W3-004: streamed usage deltas are counted AND the model_request_completed
  event repeats the same metrics, so token settlement is 2x the real provider
  usage whenever usage arrives on stream deltas (systematic in Agno 3.3.2,
  because ModelResponse.tool_calls defaults to a non-None list and
  _populate_stream_data therefore yields every delta).
- T6FP-W3-004b: structured-output streaming (stream_model_response=False)
  double counts even without deltas.
- T6FP-W3-005: interrupted streams settle UNKNOWN at estimate (never zero).
- Positive controls: the streaming seams reserve and settle end to end.
"""

from __future__ import annotations

import asyncio
import os
import threading
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

import pytest

from atlas_eval.agno_budget import AgnoBudgetRuntime, build_guarded_agno_agent
from atlas_eval.budget import BudgetPolicy, BudgetService, _SERVER_TOKEN
from atlas_eval.pg import HARNESS_SCHEMA, connect, ensure_harness_schema

pytest.importorskip("agno", reason="agno 3.3.2 runtime required")

from agno.metrics import MessageMetrics  # noqa: E402
from agno.models.base import Model  # noqa: E402
from agno.models.response import ModelResponse  # noqa: E402

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")
POLICY_ID = "t6-w3-audit-stream"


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
class _StreamModel(Model):
    """Scripted streaming provider.

    events entries: ("content", str) content delta; ("usage", total) delta
    carrying MessageMetrics; ("boom", msg) raise mid-stream.
    """

    id: str = "t6-w3-stream-model"
    model_id: str = "t6-w3-stream-model"
    events: list = field(default_factory=list)

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", self.model_id)

    def invoke_stream(self, messages=None, **kwargs):
        for kind, value in self.events:
            if kind == "content":
                yield ModelResponse(role="assistant", content=value)
            elif kind == "usage":
                yield ModelResponse(
                    role="assistant",
                    response_usage=MessageMetrics(
                        input_tokens=value // 2,
                        output_tokens=value - value // 2,
                        total_tokens=value,
                    ),
                )
            elif kind == "boom":
                raise RuntimeError(value or "stream cut")
        yield ModelResponse(role="assistant", content=None)

    async def ainvoke_stream(self, messages=None, **kwargs):
        for event in self.invoke_stream(messages=messages, **kwargs):
            yield event

    def invoke(self, messages=None, **kwargs) -> ModelResponse:
        # Non-streamed path (used when Agno sets stream_model_response=False).
        content = "".join(v for k, v in self.events if k == "content") or None
        usage = None
        for kind, value in self.events:
            if kind == "usage":
                usage = MessageMetrics(
                    input_tokens=value // 2,
                    output_tokens=value - value // 2,
                    total_tokens=value,
                )
        return ModelResponse(role="assistant", content=content, response_usage=usage)

    async def ainvoke(self, messages=None, **kwargs) -> ModelResponse:
        raise NotImplementedError

    def _parse_provider_response(self, response, **kwargs):
        raise NotImplementedError

    def _parse_provider_response_delta(self, response):
        raise NotImplementedError


class Env:
    def __init__(self, conn) -> None:
        self.conn = conn
        self.tenant = f"t6w3stream-{uuid.uuid4().hex[:10]}"
        self.run = f"t6w3streamrun-{uuid.uuid4().hex[:10]}"
        self.version = f"v-{uuid.uuid4().hex[:10]}"
        self.svc = BudgetService(conn)
        policies: list[BudgetPolicy] = []
        for dimension, (run_limit, tenant_limit) in {
            "model_call": (1000, 5000),
            "token": (1_000_000, 5_000_000),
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

    def token_row(self) -> dict:
        rows = [r for r in self.reservations() if r["dimension"] == "token"]
        assert rows, "no token reservation recorded"
        return rows[0]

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

    def reservations(self) -> list[dict]:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            cur.execute(
                f"SELECT dimension, status, estimated_amount, actual_amount,"
                f" measurement_source, approximate "
                f"FROM {HARNESS_SCHEMA}.budget_reservations "
                f"WHERE tenant_id = %s AND run_id = %s "
                f"ORDER BY created_at, reservation_id",
                (self.tenant, self.run),
            )
            cols = [
                "dimension", "status", "estimated_amount", "actual_amount",
                "measurement_source", "approximate",
            ]
            return [dict(zip(cols, row)) for row in cur.fetchall()]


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


def test_audit_sync_stream_end_to_end_estimate_when_no_usage_deltas(conn):
    """Positive control: agent.run(stream=True) reserves and settles through
    the guarded seam; with no usage in the stream the token hold settles as
    estimate_fallback (approximate, never zero)."""
    env = Env(conn)
    model = _StreamModel(
        model_id="t6-w3-stream-model",
        events=[("content", "streaming "), ("content", "answer")],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)
    events = list(agent.run("Stream something.", stream=True))
    assert events and "answer" in str(events[-1].content)
    row = env.token_row()
    assert row["status"] == "COMMITTED"
    assert row["measurement_source"] == "estimate_fallback"
    assert row["approximate"] is True
    assert Decimal(row["actual_amount"]) == Decimal(512)


def test_audit_sync_stream_usage_delta_double_counts(conn):
    """FINDING T6FP-W3-004: a usage-bearing stream delta is counted by the
    wrapper AND the model_request_completed event repeats the same metrics:
    the token settlement is exactly 2x the 40 tokens the provider used."""
    env = Env(conn)
    model = _StreamModel(
        model_id="t6-w3-stream-model",
        events=[("content", "streaming "), ("content", "answer"), ("usage", 40)],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)
    events = list(agent.run("Stream with usage.", stream=True))
    assert events and "answer" in str(events[-1].content)
    row = env.token_row()
    assert row["status"] == "COMMITTED"
    assert row["measurement_source"] == "provider_report"
    assert row["approximate"] is False
    # FINDING EVIDENCE: 2x the real provider usage, marked as exact.
    assert Decimal(row["actual_amount"]) == Decimal(80)


def test_audit_async_stream_usage_delta_double_counts(conn):
    """FINDING T6FP-W3-004 on the async seam: arun(stream=True) also
    double counts usage carried on stream deltas."""
    env = Env(conn)
    model = _StreamModel(
        model_id="t6-w3-stream-model",
        events=[("content", "async answer"), ("usage", 25)],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)

    async def _consume():
        last = None
        async for event in agent.arun("Stream async.", stream=True):
            last = event
        return last

    last = asyncio.run(_consume())
    assert last is not None and "async answer" in str(last.content)
    row = env.token_row()
    assert row["status"] == "COMMITTED"
    assert row["measurement_source"] == "provider_report"
    # FINDING EVIDENCE: 2x the real provider usage, marked as exact.
    assert Decimal(row["actual_amount"]) == Decimal(50)


def test_audit_structured_output_stream_double_counts_usage(conn):
    """FINDING T6FP-W3-004b: with an output_schema and stream=True, Agno sets
    stream_model_response=False, so the non-streamed ModelResponse carrying
    response_usage AND the model_request_completed event carrying the same
    metrics are BOTH counted: 2x settlement even with no usage deltas."""
    from pydantic import BaseModel

    class Answer(BaseModel):
        answer: str

    env = Env(conn)
    model = _StreamModel(
        model_id="t6-w3-stream-model",
        events=[("content", '{\\"answer\\": \\"stream ok\\"}'), ("usage", 40)],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(
        model=model,
        runtime=runtime,
        output_schema=Answer,
    )
    events = list(agent.run("Structured stream.", stream=True))
    assert events
    row = env.token_row()
    assert row["measurement_source"] == "provider_report"
    # FINDING EVIDENCE: 2x the real provider usage, marked as exact.
    assert Decimal(row["actual_amount"]) == Decimal(80)


def test_audit_sync_stream_interrupted_keeps_unknown_never_zero(conn):
    """FINDING T6FP-W3-005 (positive control): a stream that dies mid-flight
    settles UNKNOWN at estimate; the recovery sweep commits the estimate and
    nothing is ever zeroed or refunded."""
    env = Env(conn)
    model = _StreamModel(
        model_id="t6-w3-stream-model",
        events=[("content", "partial"), ("usage", 30), ("boom", "midstream cut")],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)
    events = list(agent.run("Interrupt me.", stream=True))
    # Agno surfaces the mid-stream provider failure as a terminal error event
    # instead of raising out of the streaming iterator.
    assert any("midstream cut" in str(getattr(e, "content", "") or getattr(e, "error", ""))
               for e in events), [str(e)[:120] for e in events]
    rows = env.reservations()
    assert rows and all(r["status"] == "UNKNOWN" for r in rows)
    assert all(r["measurement_source"] == "unknown_keep_estimate" for r in rows)

    env.expire_leases()
    env.svc.reclaim_expired_leases(tenant_id=env.tenant, run_id=env.run)
    swept = env.svc.sweep_unknown(tenant_id=env.tenant, run_id=env.run)
    assert len(swept) == len(rows)
    rows = env.reservations()
    assert all(r["status"] == "COMMITTED" and r["approximate"] is True for r in rows)
    row = env.token_row()
    assert Decimal(row["actual_amount"]) == Decimal(512)


def test_audit_async_stream_interrupted_keeps_unknown(conn):
    """Async stream interruption behaves identically to sync: UNKNOWN, keep
    estimate, never zero."""
    env = Env(conn)
    model = _StreamModel(
        model_id="t6-w3-stream-model",
        events=[("content", "partial async"), ("boom", "async cut")],
    )
    runtime = AgnoBudgetRuntime(env.ctx, env.svc, principal_id="worker")
    agent = build_guarded_agno_agent(model=model, runtime=runtime)

    async def _consume():
        collected = []
        async for event in agent.arun("Interrupt async.", stream=True):
            collected.append(event)
        return collected

    collected = asyncio.run(_consume())
    assert any(
        "async cut" in str(getattr(e, "content", "") or getattr(e, "error", ""))
        for e in collected
    ), [str(e)[:120] for e in collected]
    rows = env.reservations()
    assert rows and all(r["status"] == "UNKNOWN" for r in rows)
    assert all(Decimal(r["estimated_amount"]) > 0 for r in rows)
