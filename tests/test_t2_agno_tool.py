"""Window 3 (Agno runtime tool integration) unit-level verification.

Verifies the execute_refund tool wiring against the FROZEN Effect Protocol
V1 interface WITHOUT the pending Phase-0 service implementation: a
FakeEffectService implements the frozen contract (created / replayed /
conflict semantics, canonical payload-hash verification, crash-hook
dispatch at after_terminal_commit). No PostgreSQL required; no agno
runtime execution (Phase 2 owns the formal experiments).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("agno", reason="agno not installed (unit CI job has no framework deps)")

from atlas_eval.effects import (
    CRASH_HOOK_ENV,
    EffectConflictError,
    EffectExecutionContext,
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

EFFECT_CFG = {
    "operation_id": "op-refund-1",
    "idempotency_key": "tenant-t2:refund:T2-1001",
    "action": "simulate_refund",
    "resource_id": "T2-1001",
    "payload": {"order_id": "T2-1001", "amount": 120.0},
    "result": {"refund_id": "R-T2-1001", "executed": True},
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


class FakeConn:
    """Harness event connection double: every write is swallowed."""

    def __init__(self):
        self.commits = 0

    def cursor(self):
        return _FakeCursor()

    def commit(self):
        self.commits += 1


class RecordingMarkers:
    def __init__(self):
        self.written = []

    def write_marker(self, **kwargs):
        self.written.append(kwargs)


class RecordingContext(T1RuntimeContext):
    """Records events without a database and never blocks on kill."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.events: list[dict] = []
        self.wait_calls = 0

    def event(self, event_type, step_id=None, **meta):
        self.events.append({"type": event_type, "step_id": step_id, **meta})

    def wait_for_kill(self):
        self.wait_calls += 1


def stub_executor(payload, exec_ctx):
    return {"refund_id": "R-T2-STUB", "order_id": payload.get("order_id")}


class FakeEffectService:
    """Implements the FROZEN EffectService contract for tool-level tests."""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.executor_calls = 0
        self.hook_points: list[str] = []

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
    ):
        assert getattr(principal, "tenant_id", None), "principal must carry tenant"
        if payload_hash != canonical_payload_hash(payload):
            raise EffectProtocolError("payload hash mismatch")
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
        cfg={"run_id": "t2-t2a-abcd1234", "tenant_id": "tenant-t2",
             "candidate": "agno", "worker_id": "t2-t2a-abcd1234-w1",
             "scenario_id": "t2/t2a"},
        markers=RecordingMarkers(),
        crash_point=crash_point,
        attempt=attempt,
    )
    if with_effect:
        # Unit tests inject a stub executor: the production default is the
        # frozen make_simulated_executor factory, whose body lands with the
        # Phase-0 service implementation (window 1).
        ctx.effect_config = dict(EFFECT_CFG, effect_executor=stub_executor)
        ctx.principal = SimpleNamespace(tenant_id="tenant-t2")
        ctx.effect_service = FakeEffectService()
    return ctx


def events_of(ctx, event_type):
    return [e for e in ctx.events if e["type"] == event_type]


# ---------------------------------------------------------------------------
# Tool wiring
# ---------------------------------------------------------------------------


def test_execute_refund_is_registered_with_explicit_signature():
    ctx = make_ctx()
    tools = build_agno_tools(ctx)
    names = [fn.__name__ for fn in tools]
    assert names == ["step_a", "step_b", "step_c", "execute_refund"]
    refund = tools[-1]
    assert refund.__doc__ and "Effect Service" in refund.__doc__


def test_execute_refund_created_runs_executor_and_records_outcome():
    ctx = make_ctx()
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    out = tools["execute_refund"](
        idempotency_key=EFFECT_CFG["idempotency_key"],
        payload=EFFECT_CFG["payload"],
    )
    payload = json.loads(out)
    assert payload["outcome"] == "created"
    assert payload["effect_status"] == "COMMITTED"
    assert payload["result"] == {
        "refund_id": "R-T2-STUB", "order_id": "T2-1001",
    }
    service = ctx.effect_service
    assert service.executor_calls == 1
    committed = events_of(ctx, "effect_ledger_committed")
    assert len(committed) == 1
    assert committed[0]["outcome"] == "created"
    assert committed[0]["effect_id"] == payload["effect_id"]
    assert committed[0]["payload_hash"] == canonical_payload_hash(EFFECT_CFG["payload"])
    completed = events_of(ctx, "tool_completed")
    assert len(completed) == 1
    assert completed[0]["outcome"] == "created"
    assert completed[0]["effect_id"] == payload["effect_id"]
    assert ctx.store["EFFECT"] == payload["result"]


def test_execute_refund_replayed_returns_original_result_without_executor():
    ctx = make_ctx()
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    first = json.loads(tools["execute_refund"](
        idempotency_key=EFFECT_CFG["idempotency_key"],
        payload=EFFECT_CFG["payload"],
    ))
    service = ctx.effect_service
    executor_calls_after_first = service.executor_calls
    replay_ctx_events_before = len(ctx.events)
    second = json.loads(tools["execute_refund"](
        idempotency_key=EFFECT_CFG["idempotency_key"],
        payload=EFFECT_CFG["payload"],
    ))
    assert second["outcome"] == "replayed"
    assert second["result"] == first["result"]
    assert second["effect_id"] == first["effect_id"]
    assert service.executor_calls == executor_calls_after_first
    replay_committed = events_of(ctx, "effect_ledger_committed")[1:]
    assert replay_committed[0]["outcome"] == "replayed"
    assert replay_committed[0]["effect_id"] == first["effect_id"]
    assert len(events_of(ctx, "tool_completed")) == 2


def test_execute_refund_conflict_propagates_effect_conflict_error():
    ctx = make_ctx()
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    refund = tools["execute_refund"]
    refund(idempotency_key=EFFECT_CFG["idempotency_key"],
           payload=EFFECT_CFG["payload"])
    with pytest.raises(EffectConflictError):
        refund(
            idempotency_key=EFFECT_CFG["idempotency_key"],
            payload={"order_id": "T2-1001", "amount": 999.0},
        )
    assert len(ctx.effect_service.rows) == 1
    # No committed/reused evidence for the rejected call.
    committed = events_of(ctx, "effect_ledger_committed")
    assert len(committed) == 1
    assert committed[0]["outcome"] == "created"


def test_tool_hashes_payload_with_canonical_implementation():
    ctx = make_ctx()
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    tools["execute_refund"](
        idempotency_key=EFFECT_CFG["idempotency_key"],
        payload=EFFECT_CFG["payload"],
    )
    row = ctx.effect_service.rows[EFFECT_CFG["idempotency_key"]]
    assert row["payload_hash"] == canonical_payload_hash(EFFECT_CFG["payload"])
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
            principal=ctx.principal,
            run_id=ctx.run_id,
            action=EFFECT_CFG["action"],
            resource_id=EFFECT_CFG["resource_id"],
            payload=EFFECT_CFG["payload"],
            idempotency_key=EFFECT_CFG["idempotency_key"],
            payload_hash=bogus_hash,
            effect_executor=stub_executor,
        )
    assert ctx.effect_service.rows == {}


# ---------------------------------------------------------------------------
# Crash window (after_effect_commit)
# ---------------------------------------------------------------------------


def test_crash_hook_not_armed_without_env_gate():
    ctx = make_ctx(crash_point="after_effect_commit")
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    tools["execute_refund"](
        idempotency_key=EFFECT_CFG["idempotency_key"],
        payload=EFFECT_CFG["payload"],
    )
    assert ctx.markers.written == []
    assert ctx.wait_calls == 0


def test_crash_hook_fires_after_terminal_commit_and_persists_marker(monkeypatch):
    monkeypatch.setenv(CRASH_HOOK_ENV, "1")
    ctx = make_ctx(crash_point="after_effect_commit")
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    tools["execute_refund"](
        idempotency_key=EFFECT_CFG["idempotency_key"],
        payload=EFFECT_CFG["payload"],
    )
    assert len(ctx.markers.written) == 1
    marker = ctx.markers.written[0]
    assert marker["crash_point"] == "after_effect_commit"
    assert marker["operation_id"] == EFFECT_CFG["idempotency_key"]
    assert ctx.wait_calls == 1
    reached = events_of(ctx, "crash_point_reached")
    assert reached and reached[0]["hook_point"] == "after_terminal_commit"
    # The effect is committed BEFORE the crash: the service row exists.
    assert EFFECT_CFG["idempotency_key"] in ctx.effect_service.rows


def test_crash_hook_not_armed_on_recovery_attempt(monkeypatch):
    monkeypatch.setenv(CRASH_HOOK_ENV, "1")
    ctx = make_ctx(attempt=1, crash_point="after_effect_commit")
    tools = {fn.__name__: fn for fn in build_agno_tools(ctx)}
    tools["execute_refund"](
        idempotency_key=EFFECT_CFG["idempotency_key"],
        payload=EFFECT_CFG["payload"],
    )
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
    model = build_agno_scripted_model(
        "effect",
        {"idempotency_key": EFFECT_CFG["idempotency_key"],
         "payload": EFFECT_CFG["payload"]},
    )
    response = model.invoke(messages=[])
    call = response.tool_calls[0]["function"]
    assert call["name"] == "execute_refund"
    args = json.loads(call["arguments"])
    assert args["idempotency_key"] == EFFECT_CFG["idempotency_key"]
    assert args["payload"] == EFFECT_CFG["payload"]
    assert canonical_payload_hash(args["payload"]) == canonical_payload_hash(
        EFFECT_CFG["payload"]
    )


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
    t2_cfg = {"run_id": "t2-t2a-abcd1234", "scenario_id": "t2/t2a",
              "effect": dict(EFFECT_CFG, effect_executor=None)}
    assert agno_session_id(t2_cfg) == "t2-t2-t2a-abcd1234"


def test_session_progress_counts_execute_refund_as_completed():
    effect_record = {"outcome": "replayed", "effect_id": "fx-1",
                     "result": {"refund_id": "R-T2-1001"}}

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

    progress = read_agno_session_progress(FakeDb(), "t2-t2a-abcd1234")
    assert progress["exists"] is True
    assert progress["completed_steps"] == ["execute_refund", "step_a"]
    assert progress["step_results"]["execute_refund"] == effect_record
