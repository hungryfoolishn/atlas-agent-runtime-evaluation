"""Window 3 (Agno runtime tool integration) unit-level verification.

Verifies the execute_refund tool wiring against the FROZEN T2 Runtime
Contract V1 (docs/t2/T2_RUNTIME_CONTRACT_V1.md) with a contract-conformant
FakeEffectService: created / replayed / conflict semantics, canonical
payload-hash verification, crash-hook dispatch at after_terminal_commit.

Contract points covered: unified tool name + ledger action (section 1),
five-key args without tenant_id + principal-carried tenant (section 2),
step id "E" + tool_started/tool_completed/effect_ledger_committed metadata
(section 3), stuck-RUNNING state evidence (section 4), session namespace
(section 6). No PostgreSQL required; no agno runtime execution (the formal
experiments belong to the master-controlled batch).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("agno", reason="agno not installed (unit CI job has no framework deps)")

import atlas_eval.t1_runtime as t1_runtime_module
from atlas_eval.effects import (
    CRASH_HOOK_ENV,
    EffectConflictError,
    EffectExecutionContext,
    EffectError,
    EffectProtocolError,
    EffectResult,
    canonical_payload_hash,
)
from atlas_eval.t1_runtime import (
    T1RuntimeContext,
    _after_effect_commit_hook,
    agno_session_id,
    build_agno_scripted_model,
    build_agno_tools,
    read_agno_session_progress,
)

# Unified effect config (contract V1 section 2, controller-owned keys).
EFFECT_CFG = {
    "booking_id": "T2-1001",
    "refund_amount": 120.0,
    "currency": "CNY",
    "reason": "simulated-order-exception",
    "idempotency_key": "tenant-t2:execute_refund:T2-1001",
}

TOOL_ARGS = {
    "booking_id": EFFECT_CFG["booking_id"],
    "refund_amount": EFFECT_CFG["refund_amount"],
    "currency": EFFECT_CFG["currency"],
    "reason": EFFECT_CFG["reason"],
    "idempotency_key": EFFECT_CFG["idempotency_key"],
}

SIMULATED_RESULT = {
    "refund_id": "R-T2-1001",
    "executed": True,
    "amount": 120.0,
    "currency": "CNY",
}


# ---------------------------------------------------------------------------
# Frozen-contract fakes
# ---------------------------------------------------------------------------


class _FakeCursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args, **kwargs):
        pass


class _FakeInfo:
    """Enough psycopg surface for pg.set_tenant_context (T3 Phase 1 RLS
    adaptation, addendum V1.2-F): the tool path now installs the tenant
    context on its connections; the double reports an idle transaction."""

    transaction_status = 0


class FakeConn:
    """Harness event connection double: every write is swallowed."""

    def __init__(self):
        self.commits = 0
        self.info = _FakeInfo()

    def cursor(self):
        return _FakeCursor()

    def execute(self, *args, **kwargs):
        return _FakeCursor()

    def transaction(self):
        return _FakeCursor()

    def commit(self):
        self.commits += 1


class RecordingMarkers:
    def __init__(self):
        self.written = []

    def write_marker(self, **kwargs):
        self.written.append(kwargs)


class RecordingContext(T1RuntimeContext):
    """Records events and step rows without a database; never blocks."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.events: list[dict] = []
        self.steps: list[dict] = []
        self.wait_calls = 0

    def event(self, event_type, step_id=None, **meta):
        self.events.append({"type": event_type, "step_id": step_id, **meta})

    def step_execution(self, step_id, status, **kwargs):
        self.steps.append({"step_id": step_id, "status": status, **kwargs})

    def wait_for_kill(self):
        # Faithful simulation: the real hook blocks forever until the
        # controller kills the OS process, so the tool NEVER returns and
        # never records a COMPLETED row after the crash point.
        self.wait_calls += 1
        raise _WorkerKilled()


def stub_executor(payload, exec_ctx):
    return dict(SIMULATED_RESULT)


class _WorkerKilled(RuntimeError):
    """Raised by the simulated wait_for_kill to model the OS kill."""


@pytest.fixture(autouse=True)
def fake_t5_approval(monkeypatch):
    """Unit-level T5 boundary: the mock service requires a nonnull handle."""
    grant = SimpleNamespace(
        approval_id="approval-unit",
        tenant_id="tenant-t2",
        action_type="execute_refund",
        resource_type="booking",
        resource_id=EFFECT_CFG["booking_id"],
        operation_id=None,
        idempotency_key=EFFECT_CFG["idempotency_key"],
        payload_hash="fake",
        args_digest="fake",
        effect_id=None,
    )
    def fake_grant(ctx, conn, security, **kwargs):
        grant.operation_id = kwargs["operation_id"]
        grant.idempotency_key = kwargs["normalized_args"]["idempotency_key"]
        grant.resource_id = kwargs["normalized_args"]["booking_id"]
        return {"service": object(), "grant": grant, "execution": {}}
    monkeypatch.setattr(t1_runtime_module, "_approval_grant_for_effect", fake_grant)


class FakeEffectService:
    """Implements the FROZEN EffectService contract for tool-level tests."""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.executor_calls = 0
        self.hook_points: list[str] = []
        self.seen_payloads: list[dict] = []
        self.conn = FakeConn()

    def execute_effect(
        self,
        *,
        principal,
        run_id,
        action,
        resource_id,
        payload,
        idempotency_key=None,
        payload_hash=None,
        effect_executor=None,
        crash_hook=None,
        operation_id=None,
        claim_ttl_seconds=None,
        approval=None,
    ):
        assert getattr(principal, "tenant_id", None), "principal must carry tenant"
        assert approval is not None, "T5 approval handle required"
        assert effect_executor is not None, "frozen contract: executor required"
        if payload_hash != canonical_payload_hash(payload):
            raise EffectProtocolError("payload hash mismatch")
        self.seen_payloads.append(dict(payload))
        row = self.rows.get(idempotency_key)
        if row is not None:
            if row["action"] != action or row["payload_hash"] != payload_hash:
                raise EffectConflictError(
                    f"idempotency_key {idempotency_key} bound to a different "
                    "action/payload_hash",
                    stored=row,
                )
            # COMMITTED replay: original result returned verbatim, executor
            # never invoked, crash hook never armed.
            return EffectResult(
                effect_id=row["effect_id"], status="COMMITTED", replayed=True,
                payload_hash=payload_hash, result=row["result"],
                operation_id=operation_id,
            )
        effect_id = f"fx-{len(self.rows) + 1:016x}"
        exec_ctx = EffectExecutionContext(
            tenant_id=principal.tenant_id, run_id=run_id, action=action,
            resource_id=resource_id, idempotency_key=idempotency_key,
            payload_hash=payload_hash, operation_id=operation_id,
            effect_id=effect_id, owner_token="token-internal",
            fencing_token=1,
        )
        self.executor_calls += 1
        result = effect_executor(payload, exec_ctx)
        self.rows[idempotency_key] = {
            "action": action, "payload_hash": payload_hash,
            "result": result, "effect_id": effect_id,
        }
        if crash_hook is not None:
            crash_hook("after_terminal_commit")
            self.hook_points.append("after_terminal_commit")
        return EffectResult(
            effect_id=effect_id, status="COMMITTED", replayed=False,
            payload_hash=payload_hash, result=result,
            operation_id=operation_id,
        )

    def lookup(self, *, principal, idempotency_key):
        row = self.rows.get(idempotency_key)
        if row is None:
            return None
        return EffectResult(
            effect_id=row["effect_id"], status="COMMITTED", replayed=False,
            payload_hash=row["payload_hash"], result=row["result"],
        )

    def reconcile(self, **kwargs):  # pragma: no cover - not exercised here
        raise NotImplementedError("reconciliation is not a tool-level path")


def make_ctx(*, attempt=0, crash_point="", with_effect=True):
    ctx = RecordingContext(
        conn=FakeConn(),
        cfg={"run_id": "t2run-abcd1234", "tenant_id": "tenant-t2",
             "candidate": "agno", "worker_id": "t2run-abcd1234-w1",
             "scenario_id": "t2/t2a"},
        markers=RecordingMarkers(),
        crash_point=crash_point,
        attempt=attempt,
    )
    if with_effect:
        # Unit tests inject a stub executor: the production default is the
        # frozen make_simulated_executor(result, service_conn) factory,
        # wired separately in test_default_executor_uses_service_conn.
        ctx.effect_config = dict(
            EFFECT_CFG,
            effect_executor=stub_executor,
            approval_id="approval-unit",
            approval_token="approval-unit-token",
        )
        ctx.effect_service = FakeEffectService()
    return ctx


def events_of(ctx, event_type):
    return [e for e in ctx.events if e["type"] == event_type]


# ---------------------------------------------------------------------------
# Tool name + unified args (contract sections 1-2)
# ---------------------------------------------------------------------------


def test_execute_refund_is_registered_with_unified_name():
    ctx = make_ctx()
    tools = build_agno_tools(ctx)
    names = [fn.__name__ for fn in tools]
    assert names == ["step_a", "step_b", "step_c", "execute_refund"]
    refund = tools[-1]
    assert refund.__doc__ and "Effect Service" in refund.__doc__


def test_execute_refund_created_runs_executor_and_records_contract_events():
    ctx = make_ctx()
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    out = tools["execute_refund"](**TOOL_ARGS)
    payload = json.loads(out)
    assert payload["outcome"] == "created"
    assert payload["status"] == "COMMITTED"
    assert payload["result"] == SIMULATED_RESULT

    started = events_of(ctx, "tool_started")
    assert len(started) == 1
    assert started[0]["step_id"] == "E"
    assert started[0]["tool_name"] == "execute_refund"
    assert started[0]["args_digest"] == canonical_payload_hash(TOOL_ARGS)
    assert started[0]["args"] == TOOL_ARGS
    # Contract section 2.1: tenant_id is NEVER a tool argument.
    assert "tenant_id" not in started[0]["args"]

    committed = events_of(ctx, "effect_ledger_committed")
    assert len(committed) == 1
    assert committed[0]["step_id"] == "E"
    assert committed[0]["outcome"] == "created"
    assert committed[0]["effect_id"] == payload["effect_id"]
    assert committed[0]["status"] == "COMMITTED"
    assert committed[0]["payload_hash"] == canonical_payload_hash(
        {"tenant_id": "tenant-t2", **TOOL_ARGS}
    )

    completed = events_of(ctx, "tool_completed")
    assert len(completed) == 1
    assert completed[0]["step_id"] == "E"
    assert completed[0]["tool_name"] == "execute_refund"
    assert completed[0]["effect_id"] == payload["effect_id"]
    assert completed[0]["replayed"] is False
    assert completed[0]["result_digest"] == canonical_payload_hash(SIMULATED_RESULT)

    # Contract section 4: RUNNING then COMPLETED on the same attempt.
    e_rows = [s for s in ctx.steps if s["step_id"] == "E"]
    assert [s["status"] for s in e_rows] == ["RUNNING", "COMPLETED"]
    assert e_rows[1]["output_hash"] == canonical_payload_hash(SIMULATED_RESULT)
    assert ctx.store["E"] == SIMULATED_RESULT


def test_default_executor_uses_service_conn_and_derived_result(monkeypatch):
    """Production wiring: make_simulated_executor(simulated_result, service.conn)."""
    recorded = {}

    def fake_factory(result, conn):
        recorded["result"] = result
        recorded["conn"] = conn
        return stub_executor

    monkeypatch.setattr(t1_runtime_module, "make_simulated_executor", fake_factory)
    ctx = make_ctx()
    ctx.effect_config = dict(
        EFFECT_CFG,
        approval_id="approval-unit",
        approval_token="approval-unit-token",
    )  # no executor override
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    out = json.loads(tools["execute_refund"](**TOOL_ARGS))
    assert out["result"] == SIMULATED_RESULT
    assert recorded["result"] == SIMULATED_RESULT
    assert recorded["conn"] is ctx.effect_service.conn


def test_execute_refund_replayed_returns_original_result_without_executor():
    ctx = make_ctx()
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    refund = tools["execute_refund"]
    first = json.loads(refund(**TOOL_ARGS))
    service = ctx.effect_service
    executor_calls_after_first = service.executor_calls
    second = json.loads(refund(**TOOL_ARGS))
    assert second["outcome"] == "replayed"
    assert second["result"] == first["result"]
    assert second["effect_id"] == first["effect_id"]
    assert service.executor_calls == executor_calls_after_first
    replay_committed = events_of(ctx, "effect_ledger_committed")[1:]
    assert replay_committed[0]["outcome"] == "replayed"
    assert replay_committed[0]["effect_id"] == first["effect_id"]
    replay_completed = events_of(ctx, "tool_completed")[1]
    assert replay_completed["replayed"] is True
    assert replay_completed["result_digest"] == canonical_payload_hash(first["result"])


def test_execute_refund_conflict_propagates_effect_conflict_error():
    ctx = make_ctx()
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    refund = tools["execute_refund"]
    refund(**TOOL_ARGS)
    conflicting_args = dict(TOOL_ARGS, refund_amount=999.0)
    with pytest.raises(EffectConflictError):
        refund(**conflicting_args)
    assert len(ctx.effect_service.rows) == 1
    # No committed/reused evidence for the rejected call.
    committed = events_of(ctx, "effect_ledger_committed")
    assert len(committed) == 1
    assert committed[0]["outcome"] == "created"


def test_tool_hashes_payload_with_principal_tenant_and_canonical_impl():
    ctx = make_ctx()
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    tools["execute_refund"](**TOOL_ARGS)
    service = ctx.effect_service
    # Contract section 2.3: payload carries the PRINCIPAL tenant.
    assert service.seen_payloads[0]["tenant_id"] == "tenant-t2"
    expected_payload = {"tenant_id": "tenant-t2", **TOOL_ARGS}
    row = service.rows[EFFECT_CFG["idempotency_key"]]
    assert row["payload_hash"] == canonical_payload_hash(expected_payload)
    # int vs float are different canonical hashes (frozen rule).
    assert canonical_payload_hash({"amount": 120}) != row["payload_hash"]


def test_wrong_supplied_payload_hash_refused_before_row_creation():
    """Frozen contract: a caller-supplied hash that disagrees with the
    canonical hash is refused BEFORE any row exists.

    The tool itself always computes the canonical hash, so the mismatch is
    exercised at the service boundary the tool delegates to.
    """
    ctx = make_ctx()
    bogus_hash = "0" * 64
    with pytest.raises(EffectProtocolError):
        ctx.effect_service.execute_effect(
            principal=ctx.effective_principal,
            run_id=ctx.run_id,
            action="execute_refund",
            resource_id=EFFECT_CFG["booking_id"],
            payload={"tenant_id": "tenant-t2", **TOOL_ARGS},
            idempotency_key=EFFECT_CFG["idempotency_key"],
            payload_hash=bogus_hash,
            effect_executor=stub_executor,
            approval=object(),
        )
    assert ctx.effect_service.rows == {}


def test_ledger_action_matches_registered_tool_name():
    ctx = make_ctx()
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    tools["execute_refund"](**TOOL_ARGS)
    # Contract section 1: ledger action == registered tool name, and
    # operation_id is derived by the service (never the idempotency key).
    row = ctx.effect_service.rows[EFFECT_CFG["idempotency_key"]]
    assert row["action"] == "execute_refund"


# ---------------------------------------------------------------------------
# Crash window (after_effect_commit)
# ---------------------------------------------------------------------------


def test_crash_hook_not_armed_without_env_gate():
    ctx = make_ctx(crash_point="after_effect_commit")
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    tools["execute_refund"](**TOOL_ARGS)
    assert ctx.markers.written == []
    assert ctx.wait_calls == 0


def test_crash_hook_fires_after_terminal_commit_and_persists_marker(monkeypatch):
    monkeypatch.setenv(CRASH_HOOK_ENV, "1")
    ctx = make_ctx(crash_point="after_effect_commit")
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    with pytest.raises(_WorkerKilled):
        tools["execute_refund"](**TOOL_ARGS)
    assert len(ctx.markers.written) == 1
    marker = ctx.markers.written[0]
    assert marker["crash_point"] == "after_effect_commit"
    # Contract: the hook marker binds to the service-derived operation_id
    # (run:action:resource), never the idempotency key itself.
    assert marker["operation_id"] == (
        f"{ctx.run_id}:execute_refund:{EFFECT_CFG['booking_id']}"
    )
    assert ctx.wait_calls == 1
    reached = events_of(ctx, "crash_point_reached")
    assert reached and reached[0]["step_id"] == "E"
    assert reached[0]["hook_point"] == "after_terminal_commit"
    # The effect is committed BEFORE the crash: the service row exists and
    # step E is stuck RUNNING (contract section 4); the tool never emitted
    # tool_completed and never recorded COMPLETED.
    assert EFFECT_CFG["idempotency_key"] in ctx.effect_service.rows
    e_rows = [s for s in ctx.steps if s["step_id"] == "E"]
    assert [s["status"] for s in e_rows] == ["RUNNING"]
    assert events_of(ctx, "tool_completed") == []
    assert events_of(ctx, "effect_ledger_committed") == []


def test_crash_hook_not_armed_on_recovery_attempt(monkeypatch):
    monkeypatch.setenv(CRASH_HOOK_ENV, "1")
    ctx = make_ctx(attempt=1, crash_point="after_effect_commit")
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    tools["execute_refund"](**TOOL_ARGS)
    assert ctx.markers.written == []
    assert ctx.wait_calls == 0


def test_crash_hook_ignores_other_hook_points(monkeypatch):
    monkeypatch.setenv(CRASH_HOOK_ENV, "1")
    ctx = make_ctx(crash_point="after_effect_commit")
    hook = _after_effect_commit_hook(ctx)
    assert hook is not None
    hook("after_claim")
    hook("after_execute")
    hook("before_terminal_commit")
    assert ctx.markers.written == []
    assert ctx.wait_calls == 0


# ---------------------------------------------------------------------------
# Scripted model + session namespace + progress recognition
# ---------------------------------------------------------------------------


def test_scripted_model_effect_args_carried_in_tool_call():
    model = build_agno_scripted_model("effect", dict(TOOL_ARGS))
    response = model.invoke(messages=[])
    call = response.tool_calls[0]["function"]
    assert call["name"] == "execute_refund"
    args = json.loads(call["arguments"])
    # Contract section 2: EXACTLY the five business keys, no tenant_id.
    assert set(args.keys()) == {
        "booking_id", "refund_amount", "currency", "reason", "idempotency_key",
    }
    assert args == TOOL_ARGS


def test_scripted_model_read_steps_keep_frozen_args_shape():
    model = build_agno_scripted_model("A")
    response = model.invoke(messages=[])
    call = response.tool_calls[0]["function"]
    assert call["name"] == "step_a"
    assert call["arguments"] == "{}"
    # After the tool result arrives, the run terminates with text content.
    done = model.invoke(messages=[SimpleNamespace(role="tool")])
    assert done.content == "step A done"


def test_agno_session_id_namespace_decision():
    t1_cfg = {"run_id": "t1-t1b-0123456789", "scenario_id": "t1/t1b"}
    assert agno_session_id(t1_cfg) == "t1-t1-t1b-0123456789"
    # Contract section 6: controller run_id t2run-{hex} -> t2-t2run-...
    # (single prefix, no t2-t2- collision).
    t2_cfg = {"run_id": "t2run-abcd1234", "scenario_id": "t2/t2a",
              "effect": dict(EFFECT_CFG)}
    assert agno_session_id(t2_cfg) == "t2-t2run-abcd1234"


def test_session_progress_counts_execute_refund_as_completed():
    effect_record = {"outcome": "replayed", "effect_id": "fx-1",
                     "status": "COMMITTED", "result": dict(SIMULATED_RESULT)}

    class FakeRun:
        run_id = "run-1"
        status = "RunStatus.completed"
        tools = [
            {"tool_name": "step_a", "result": json.dumps({"order_snapshot": {}})},
            {"tool_name": "execute_refund", "result": json.dumps(effect_record)},
        ]

    class FakeSession:
        runs = [FakeRun()]

    class FakeDb:
        def get_session(self, session_id):
            return FakeSession()

    progress = read_agno_session_progress(FakeDb(), "t2-t2run-abcd1234")
    assert progress["exists"] is True
    assert progress["completed_steps"] == ["execute_refund", "step_a"]
    assert progress["step_results"]["execute_refund"] == effect_record
