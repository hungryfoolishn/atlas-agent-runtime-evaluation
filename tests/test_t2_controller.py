"""T2 Window-4 controller tests.

Pure-logic tests always run. Persistence-coupled tests require the local
PostgreSQL test instance (ATLAS_EVAL_PG_DSN) and SKIP with an explicit reason
otherwise (a skip is not a pass).

The end-to-end window test uses the TEST-ONLY contract stub
(``atlas_eval._t2_stub_worker``) to validate the controller against
T2_WORKER_CONTRACT_V1 with real PostgreSQL, real checkpoints, real OS kill.
The full runtime-tool experiment requires Window 2 wiring and runs via
``atlas_eval.t1_worker`` (formal experiments MUST NOT use the stub).
"""

import json
import os
import threading

import pytest

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        from atlas_eval.pg import connect

        conn = connect()
        conn.close()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Pure assertion helpers
# ---------------------------------------------------------------------------


def test_window_verdict_requires_all_three_conditions():
    from atlas_eval.t2_controller import evaluate_window_evidence

    assert evaluate_window_evidence({
        "marker_observed": True, "kill_verified": True,
        "effect_result_absent_before_recovery": True,
    })["window_holds"] is True
    # Marker alone is NOT enough (frozen rule).
    assert evaluate_window_evidence({
        "marker_observed": True, "kill_verified": True,
        "effect_result_absent_before_recovery": False,
    })["window_holds"] is False
    assert evaluate_window_evidence({
        "marker_observed": True, "kill_verified": False,
        "effect_result_absent_before_recovery": True,
    })["window_holds"] is False
    assert evaluate_window_evidence({
        "marker_observed": False, "kill_verified": True,
        "effect_result_absent_before_recovery": True,
    })["window_holds"] is False


def _tool_started_event(attempt: int, digest: str) -> dict:
    return {
        "event_type": "tool_started", "step_id": "E", "attempt": attempt,
        "metadata": {
            "tool_name": "execute_refund",
            "tool_call_id": "call-execute-refund",
            "args": {"booking_id": "T2-3001", "refund_amount": 150.0},
            "args_digest": digest,
        },
    }


def test_tool_args_consistency_helper():
    from atlas_eval.t2_controller import assert_tool_args_consistency

    ok = assert_tool_args_consistency(
        [_tool_started_event(0, "d1"), _tool_started_event(1, "d1")],
        expected_digest="d1",
    )
    assert ok["pass"] is True and ok["tool_calls_total_is_two"] is True
    # digest mismatch between workers -> fail
    bad = assert_tool_args_consistency(
        [_tool_started_event(0, "d1"), _tool_started_event(1, "d2")]
    )
    assert bad["pass"] is False
    # args drift with same digest is impossible, but a controller-computed
    # mismatch must fail the check
    bad2 = assert_tool_args_consistency(
        [_tool_started_event(0, "d1"), _tool_started_event(1, "d1")],
        expected_digest="other",
    )
    assert bad2["pass"] is False
    # only one tool call (e.g. worker 2 never started) -> fail
    one = assert_tool_args_consistency([_tool_started_event(0, "d1")])
    assert one["pass"] is False


def test_step_status_contract_helper():
    from atlas_eval.t2_controller import assert_step_status_contract

    ok = assert_step_status_contract([
        {"step_id": "E", "attempt": 0, "status": "RUNNING"},
        {"step_id": "E", "attempt": 1, "status": "COMPLETED"},
    ])
    assert ok["pass"] is True
    # killed worker must NEVER leave attempt 0 COMPLETED
    bad = assert_step_status_contract([
        {"step_id": "E", "attempt": 0, "status": "COMPLETED"},
        {"step_id": "E", "attempt": 1, "status": "COMPLETED"},
    ])
    assert bad["pass"] is False
    missing = assert_step_status_contract([
        {"step_id": "E", "attempt": 1, "status": "COMPLETED"},
    ])
    assert missing["pass"] is False


def test_d_group_assertion_helpers():
    from atlas_eval.t2_controller import (
        assert_conflict_single_effect,
        assert_concurrent_unique_effect,
        assert_separate_effects_different_keys,
        assert_unknown_refuses_blind_retry,
    )

    row = {"idempotency_key": "t:refund:B1", "effect_id": "fx-1"}
    conflict = assert_conflict_single_effect(
        effect_rows=[row],
        audits=[{"kind": "effect_created"}, {"kind": "effect_conflict"}],
    )
    assert conflict["pass"] is True
    no_audit = assert_conflict_single_effect(
        effect_rows=[row], audits=[{"kind": "effect_created"}],
    )
    assert no_audit["pass"] is False

    sep = assert_separate_effects_different_keys(
        effect_rows=[
            {"idempotency_key": "t:refund:B1"}, {"idempotency_key": "t:refund:B2"},
        ],
        audits=[{"kind": "effect_created"}, {"kind": "effect_created"}],
        expected_keys=["t:refund:B1", "t:refund:B2"],
    )
    assert sep["pass"] is True
    sep_bad = assert_separate_effects_different_keys(
        effect_rows=[{"idempotency_key": "t:refund:B1"}],
        audits=[{"kind": "effect_created"}],
        expected_keys=["t:refund:B1", "t:refund:B2"],
    )
    assert sep_bad["pass"] is False

    unk = assert_unknown_refuses_blind_retry(
        row_status="UNKNOWN", created_audits_delta=0, marker_count=0,
        error_matches_reconciliation=True,
    )
    assert unk["pass"] is True
    unk_bad = assert_unknown_refuses_blind_retry(
        row_status="UNKNOWN", created_audits_delta=1, marker_count=0,
        error_matches_reconciliation=True,
    )
    assert unk_bad["pass"] is False

    conc = assert_concurrent_unique_effect(
        effect_rows=[row],
        audits=[{"kind": "effect_created"}],
        worker_outcomes=["created", "replayed"],
    )
    assert conc["pass"] is True
    conc_bad = assert_concurrent_unique_effect(
        effect_rows=[row, {"idempotency_key": "t:refund:B1"}],
        audits=[{"kind": "effect_created"}, {"kind": "effect_created"}],
        worker_outcomes=["created", "created"],
    )
    assert conc_bad["pass"] is False


def test_args_digest_is_canonical_and_stable():
    from atlas_eval.effects.canonical import canonical_payload_hash

    args = {"booking_id": "T2-3001", "refund_amount": 150.0, "idempotency_key": "k"}
    args_reordered = {"idempotency_key": "k", "booking_id": "T2-3001",
                      "refund_amount": 150.0}
    assert canonical_payload_hash(args) == canonical_payload_hash(args_reordered)
    assert canonical_payload_hash(args) != canonical_payload_hash(
        {**args, "refund_amount": 150}
    )


# ---------------------------------------------------------------------------
# PostgreSQL-backed tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: environment-dependent T2 controller test",
)
def test_concurrent_same_key_single_effect():
    """D4 against the real DB: two connections race on one idempotency key."""
    from atlas_eval.effect_ledger import EffectLedger
    from atlas_eval.pg import connect
    from atlas_eval.t2_controller import assert_concurrent_unique_effect

    tenant = "tenant-t2w4-concurrent"
    key = f"{tenant}:refund:C1"
    base = dict(
        run_id="t2w4-concurrent", action="refund", payload_hash="h1",
        result={"refund_id": "R-C1"},
    )
    # Idempotent cleanup: earlier runs of this test leave durable rows behind.
    conn = connect()
    # T3 Phase 1 RLS adaptation (master, addendum V1.2-F): the cleanup
    # connection is single-tenant; set its session context so the DELETE hits.
    from atlas_eval.pg import set_tenant_context

    set_tenant_context(conn, tenant, local=False)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM atlas_eval.effect_ledger WHERE tenant_id=%s", (tenant,))
        cur.execute(
            "DELETE FROM atlas_eval.audit_events WHERE payload_json->>'tenant_id'=%s",
            (tenant,),
        )
    conn.commit()
    conn.close()

    def commit_via(conn, outcomes):
        try:
            outcome, _ = EffectLedger(conn).commit(
                tenant_id=tenant, operation_id="op-c", idempotency_key=key, **base
            )
            # Storage layer never commits (protocol §7.1): caller commits.
            conn.commit()
            outcomes.append(outcome)
        finally:
            conn.close()

    c1, c2 = connect(), connect()
    outcomes: list[str] = []
    barrier = threading.Barrier(2)
    threads = []
    for c in (c1, c2):
        def run(conn=c):
            barrier.wait()
            commit_via(conn, outcomes)
        t = threading.Thread(target=run)
        threads.append(t)
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    conn = connect()
    # T3 Phase 1 RLS adaptation (master, addendum V1.2-F): final verification
    # read on a fresh bare connection installs its session context first.
    from atlas_eval.pg import set_tenant_context

    set_tenant_context(conn, tenant, local=False)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM atlas_eval.effect_ledger WHERE idempotency_key=%s",
                (key,),
            )
            rows = cur.fetchone()[0]
    finally:
        conn.close()
    audits = [{"kind": "effect_created"}]
    check = assert_concurrent_unique_effect(
        effect_rows=[{"idempotency_key": key}] * rows,
        audits=audits,
        worker_outcomes=outcomes,
    )
    assert rows == 1
    assert sorted(outcomes) == ["created", "replayed"]
    assert check["pass"] is True


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: environment-dependent T2 controller test",
)
def test_unknown_row_refuses_blind_retry():
    """D3 against the real DB: PENDING row refuses retry, no new effect."""
    from atlas_eval.effect_ledger import EffectLedger
    from atlas_eval.pg import HARNESS_SCHEMA, connect
    from atlas_eval.t2_controller import assert_unknown_refuses_blind_retry

    tenant = "tenant-t2w4-unknown"
    key = f"{tenant}:refund:U1"
    conn = connect()
    created_audits = 0
    error_text = ""
    try:
        EffectLedger(conn).commit(
            tenant_id=tenant, run_id="t2w4-unknown", operation_id="op-u",
            idempotency_key=key, action="refund", payload_hash="h1",
            result={"refund_id": "R-U1"},
        )
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {HARNESS_SCHEMA}.effect_ledger SET status='UNKNOWN' "
                f"WHERE tenant_id=%s AND idempotency_key=%s",
                (tenant, key),
            )
            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.audit_events "
                f"WHERE kind='effect_created' AND payload_json->>'tenant_id'=%s",
                (tenant,),
            )
            created_audits = cur.fetchone()[0]
        conn.commit()
        try:
            EffectLedger(conn).commit(
                tenant_id=tenant, run_id="t2w4-unknown", operation_id="op-u2",
                idempotency_key=key, action="refund", payload_hash="h1",
                result={"refund_id": "R-U1"},
            )
        except RuntimeError as exc:
            error_text = str(exc)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT status FROM {HARNESS_SCHEMA}.effect_ledger "
                f"WHERE tenant_id=%s AND idempotency_key=%s",
                (tenant, key),
            )
            status = cur.fetchone()[0]
            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.audit_events "
                f"WHERE kind='effect_created' AND payload_json->>'tenant_id'=%s",
                (tenant,),
            )
            created_audits_after = cur.fetchone()[0]
            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.crash_markers "
                f"WHERE run_id='t2w4-unknown'",
            )
            marker_count = cur.fetchone()[0]
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM atlas_eval.effect_ledger WHERE tenant_id=%s", (tenant,))
            cur.execute(
                "DELETE FROM atlas_eval.audit_events WHERE payload_json->>'tenant_id'=%s",
                (tenant,),
            )
        conn.commit()
        conn.close()

    check = assert_unknown_refuses_blind_retry(
        row_status=status,
        created_audits_delta=created_audits_after - created_audits,
        marker_count=marker_count,
        error_matches_reconciliation="reconciliation" in error_text,
    )
    assert check["pass"] is True


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: environment-dependent T2 controller test",
)
def _cleanup_tenant_rows(tenant: str) -> None:
    """Contract §8.7: idempotent cleanup so reruns never see stale rows from
    an earlier failed attempt (effect_ledger / audits / events / step rows /
    markers / runs)."""
    from atlas_eval.pg import HARNESS_SCHEMA, connect

    conn = connect()
    with conn.cursor() as cur:
        cur.execute(
            f"DELETE FROM {HARNESS_SCHEMA}.crash_markers WHERE run_id IN "
            f"(SELECT run_id FROM {HARNESS_SCHEMA}.runs WHERE tenant_id=%s)",
            (tenant,),
        )
        cur.execute(
            f"DELETE FROM {HARNESS_SCHEMA}.t1_events WHERE tenant_id=%s", (tenant,),
        )
        cur.execute(
            f"DELETE FROM {HARNESS_SCHEMA}.t1_step_execution WHERE run_id IN "
            f"(SELECT run_id FROM {HARNESS_SCHEMA}.runs WHERE tenant_id=%s)",
            (tenant,),
        )
        cur.execute(
            f"DELETE FROM {HARNESS_SCHEMA}.effect_ledger WHERE tenant_id=%s",
            (tenant,),
        )
        cur.execute(
            f"DELETE FROM {HARNESS_SCHEMA}.simulated_effect_journal "
            f"WHERE idempotency_key LIKE %s",
            (f"{tenant}:%",),
        )
        cur.execute(
            f"DELETE FROM {HARNESS_SCHEMA}.audit_events "
            f"WHERE payload_json->>'tenant_id'=%s", (tenant,),
        )
        cur.execute(f"DELETE FROM {HARNESS_SCHEMA}.runs WHERE tenant_id=%s", (tenant,))
    conn.commit()
    conn.close()


def _assert_window_pass(r, run_dir):
    """Shared assertions for a PASS window run (contract §3/§4)."""
    import json

    assert r.verdict == "PASS", r.data["assertions"]
    a = r.data["assertions"]
    # Frozen window gate: all three conditions independently verified.
    assert a["marker_observed"] is True
    assert a["kill_verified"] is True
    assert a["effect_result_absent_before_recovery"] is True
    assert a["window_holds"] is True
    # Contract §4 counters.
    assert a["effect_count_is_one"] is True
    assert a["effect_status_committed"] is True
    assert a["effect_action_is_execute_refund"] is True
    assert a["operation_id_not_the_key"] is True
    assert a["payload_hash_binding"] is True
    assert a["effect_marker_operation_bound"] is True
    assert a["tool_calls_total_is_two"] is True
    assert a["tool_args_consistent"] is True
    assert a["step_contract"] is True
    assert a["ledger_committed_events"] is True
    assert a["tool_completion_replay"] is True
    assert a["result_digest_binding"] is True
    assert a["kill_count_is_one"] is True
    assert a["recovery_count_is_one"] is True
    assert a["simulated_effects_is_one"] is True
    assert a["effect_result_present_after_recovery"] is True
    assert a["run_completed"] is True
    # Evidence files.
    for fname in (
        "manifest.json", "config.json", "worker_1.json", "worker_2.json",
        "events.jsonl", "crash_markers.json", "framework_state_before_crash.json",
        "framework_state_after_recovery.json", "step_execution.json",
        "effect_evidence.json", "assertions.json", "result.json", "result.md",
    ):
        assert (run_dir / fname).exists(), f"missing evidence file {fname}"
    before = json.loads(
        (run_dir / "framework_state_before_crash.json").read_text(encoding="utf-8")
    )
    assert before["effect_result"] is None
    after = json.loads(
        (run_dir / "framework_state_after_recovery.json").read_text(encoding="utf-8")
    )
    assert after["effect_result"] is not None
    # No DSN or credential leaks in evidence.
    for f in run_dir.iterdir():
        blob = f.read_text(encoding="utf-8", errors="ignore")
        assert "postgres://" not in blob and "ATLAS_EVAL_PG_DSN" not in blob


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: environment-dependent T2 controller test",
)
def test_t2_window_single_run_langgraph_contract_stub(tmp_path):
    """End-to-end controller verification against the frozen worker contract.

    Uses the TEST-ONLY stub worker (real PostgreSQL checkpoints, real
    EffectService, real OS kill). Idempotent cleanup makes reruns stable
    (contract §8.7). The formal experiment runs via atlas_eval.t1_worker.
    """
    import uuid

    from atlas_eval.t2_controller import run_t2_window_scenario

    tenant = f"tenant-t2w4-stub-{uuid.uuid4().hex[:8]}"
    _cleanup_tenant_rows(tenant)
    r = run_t2_window_scenario(
        candidate="deepagents_langgraph",
        scenario="t2b",
        tenant_id=tenant,
        evidence_root=tmp_path,
        parent_pid=os.getpid(),
        worker_module="atlas_eval._t2_stub_worker",
    )
    run_dir = (
        tmp_path / "runtime_integration" / "deepagents_langgraph" / "t2b" / r.data["run_id"]
    )
    _assert_window_pass(r, run_dir)


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: environment-dependent T2 controller test",
)
def test_t2_window_rerun_stability_contract_stub(tmp_path):
    """Second sequential run on a FRESH tenant/run_id: proves the controller
    and evidence chain are stable across repeated executions (task item 3/5).
    """
    import uuid

    from atlas_eval.t2_controller import run_t2_window_scenario

    tenant = f"tenant-t2w4-rerun-{uuid.uuid4().hex[:8]}"
    _cleanup_tenant_rows(tenant)
    r = run_t2_window_scenario(
        candidate="deepagents_langgraph",
        scenario="t2b",
        tenant_id=tenant,
        evidence_root=tmp_path,
        parent_pid=os.getpid(),
        worker_module="atlas_eval._t2_stub_worker",
    )
    run_dir = (
        tmp_path / "runtime_integration" / "deepagents_langgraph" / "t2b" / r.data["run_id"]
    )
    _assert_window_pass(r, run_dir)


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: environment-dependent T2 controller test",
)
def test_t2_formal_entry_contract_gates(tmp_path):
    """Formal entry (run_t2_formal_scenario): profile=formal, contract
    T2_RUNTIME_CONTRACT_V1, strict terminal-status gate, and the frozen
    cfg["effect"] shape (contract §8.1/§2).

    The REAL t1_worker wiring (Windows 2/3) is still in flight; the entry
    plumbing, config shape and §4 assertion set are verified here through the
    TEST-ONLY stub, which now drives the REAL EffectService protocol.
    """
    import json
    import uuid

    from atlas_eval.t2_controller import run_t2_formal_scenario

    tenant = f"tenant-t2w4-formal-{uuid.uuid4().hex[:8]}"
    _cleanup_tenant_rows(tenant)
    r = run_t2_formal_scenario(
        candidate="deepagents_langgraph",
        scenario="t2b",
        tenant_id=tenant,
        evidence_root=tmp_path,
        parent_pid=os.getpid(),
        worker_module="atlas_eval._t2_stub_worker",  # plumbing check only
    )
    assert r.data["profile"] == "formal"
    assert r.data["worker_contract"] == "T2_RUNTIME_CONTRACT_V1"
    assert r.data["worker_module"] == "atlas_eval._t2_stub_worker"
    assert r.data["kill_count"] == 1 and r.data["recovery_count"] == 1
    # Contract §8.1/§2: cfg["effect"] frozen shape.
    run_dir = (
        tmp_path / "runtime_integration" / "deepagents_langgraph" / "t2b" / r.data["run_id"]
    )
    cfg = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    # T5 boundary: the approval_id is non-secret; the one-time token is
    # process-local and must never be serialized into persisted config.
    assert set(cfg["effect"]) == {
        "booking_id", "refund_amount", "currency", "reason",
        "idempotency_key", "operation_id", "approval_id",
    }
    assert "approval_token" not in (run_dir / "config.json").read_text(encoding="utf-8")
    assert cfg["run_id"].startswith("t2run-")  # contract §6
    _assert_window_pass(r, run_dir)
