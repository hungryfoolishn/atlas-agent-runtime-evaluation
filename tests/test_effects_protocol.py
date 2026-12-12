"""Effect Protocol V1 test suite (Phase 0/1 implementation).

Covers the frozen test checklist in docs/t2/T2_EFFECT_PROTOCOL_V1.md
section 10 (15 scenarios) plus the canonical hash vectors and the state
machine table. PostgreSQL-dependent tests run against the local harness
instance (ATLAS_EVAL_PG_DSN) and SKIP with an explicit reason when it is
unreachable - a skip is NOT a pass.

Concurrent/fencing/transaction scenarios are decided ONLY on real
PostgreSQL evidence (no SQLite).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import uuid
from decimal import Decimal
from datetime import datetime

import pytest

from atlas_eval.effects import (
    LEGAL_TRANSITIONS,
    CRASH_HOOK_ENV,
    EffectConflictError,
    EffectConcurrencyError,
    EffectExecutionError,
    EffectProtocolError,
    EffectRejectedSignal,
    EffectService,
    EffectStatus,
    EffectUnknownError,
    SimulatedJournalVerifier,
    VerificationOutcome,
    canonical_payload_hash,
    make_simulated_executor,
    validate_transition,
)
from atlas_eval.effect_ledger import EffectLedger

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


pytestmark = pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: Effect Protocol tests need real PostgreSQL",
)


class _Principal:
    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id


# ---------------------------------------------------------------------------
# Frozen canonical hash vectors (section 3.3 of the protocol doc)
# ---------------------------------------------------------------------------

VECTORS = [
    ({"amount": 120.0, "order_id": "A-1001"},
     "8e3de560cde17f9704d516b2feb502ee7e48ba15c3eb11a9431248539f73aa2b"),
    ({"a": 1, "b": 2},
     "43258cff783fe7036d8a43033f830adfc60ec037382473548ac742b888292777"),
    ({"x": 120},
     "d862c38528445aed3cbf5c8d0510714e3153929115759de5cfe6c3264c448f29"),
    ({"x": 120.0},
     "4d6dcdcd6b5a690d9482295eb3ae09f704a13464251d3c06f3886db65b4ed103"),
    ({"x": True},
     "9e4f189bf4079d1b6eb6446879866cd5f39c26880d4fb518f4e01cd1bbfe513e"),
    ({"x": 1},
     "5041bf1f713df204784353e82f6a4a535931cb64f1f4b4a5aeaffcb720918b22"),
    ({"outer": {"z": 1, "y": 2}, "a": [3, 1]},
     "8859d93859f6209358f808a9771ab0d0a57e93ce001839b049536c8b7ce465eb"),
    ({"f": -0.0},
     "cbe63677919c1944999a18b63fdc939e97b906aa1d79f16f90c0c3fd899b0a95"),
    ({"n": None, "b": False, "s": "x"},
     "1da24b05221fd2199bb2868b29be00ca26ba9cd9a4eab94b05812d4bd2e35643"),
]


def test_canonical_frozen_vectors():
    for payload, digest in VECTORS:
        assert canonical_payload_hash(payload) == digest, payload


def test_canonical_key_order_stable_and_type_sensitive():
    assert canonical_payload_hash({"a": 1, "b": 2}) == canonical_payload_hash({"b": 2, "a": 1})
    assert canonical_payload_hash({"x": 120}) != canonical_payload_hash({"x": 120.0})
    assert canonical_payload_hash({"x": True}) != canonical_payload_hash({"x": 1})


def test_canonical_rejection_matrix_no_silent_conversion():
    bad_values = [
        Decimal("1.5"),
        datetime(2026, 12, 11),
        uuid.uuid4(),
        b"bytes",
        {"k": {1, 2}},
        ("a", "b"),
        float("nan"),
        float("inf"),
        float("-inf"),
    ]
    for bad in bad_values:
        with pytest.raises((TypeError, ValueError)):
            canonical_payload_hash({"payload": bad})
    with pytest.raises(TypeError):
        canonical_payload_hash({1: "int-key"})
    with pytest.raises(TypeError):
        canonical_payload_hash(["nan", Decimal("2")])


def test_hash_cross_process_consistency():
    """Scenario 14: canonical hash is identical across processes."""
    payload = {"amount": 120.0, "order_id": "A-1001", "nested": {"b": [1, 2], "a": True}}
    code = (
        "import json,sys;"
        "sys.path.insert(0, r'{src}');"
        "from atlas_eval.effects import canonical_payload_hash;"
        "print(canonical_payload_hash(json.loads(sys.argv[1])))"
    ).format(src=os.path.join(os.path.dirname(__file__), "..", "src"))
    digests = set()
    for _ in range(2):
        out = subprocess.run(
            [sys.executable, "-c", code, json.dumps(payload)],
            capture_output=True, text=True, timeout=60,
        )
        assert out.returncode == 0, out.stderr
        digests.add(out.stdout.strip())
    assert len(digests) == 1
    assert digests.pop() == canonical_payload_hash(payload)


def test_hash_convergence_of_legacy_definitions():
    """All legacy hash entry points delegate to the frozen implementation."""
    from atlas_eval import controller
    from atlas_eval import security
    from atlas_eval.t1_scenario import sha

    payload = {"order_id": "X-1", "amount": 120.0, "flag": True, "nested": {"z": 1, "a": 2}}
    expected = canonical_payload_hash(payload)
    assert security.canonical_payload_hash(payload) == expected
    assert controller._sha256(payload) == expected
    assert sha(payload) == expected


def test_state_machine_frozen_transition_table():
    legal = [
        (None, "PENDING"),
        ("PENDING", "PENDING"),
        ("PENDING", "COMMITTED"),
        ("PENDING", "REJECTED"),
        ("PENDING", "UNKNOWN"),
        ("UNKNOWN", "COMMITTED"),
        ("UNKNOWN", "PENDING"),
        ("UNKNOWN", "UNKNOWN"),
    ]
    illegal = [
        (None, "COMMITTED"), (None, "UNKNOWN"), (None, "REJECTED"),
        ("COMMITTED", "PENDING"), ("COMMITTED", "UNKNOWN"), ("COMMITTED", "COMMITTED"),
        ("REJECTED", "PENDING"), ("REJECTED", "UNKNOWN"), ("REJECTED", "COMMITTED"),
        ("UNKNOWN", "REJECTED"),
    ]
    assert set(legal) == set(LEGAL_TRANSITIONS)
    for pair in legal:
        validate_transition(*pair)
    for pair in illegal:
        with pytest.raises(ValueError):
            validate_transition(*pair)


# ---------------------------------------------------------------------------
# PostgreSQL scenario tests
# ---------------------------------------------------------------------------


def _new_env():
    from atlas_eval.pg import connect, ensure_harness_schema

    conn = connect()
    ensure_harness_schema(conn)
    tenant = f"eff-test-{uuid.uuid4().hex[:10]}"
    service = EffectService(conn)
    ledger = EffectLedger(conn)
    principal = _Principal(tenant)
    return conn, service, ledger, principal, tenant


def _cleanup(conn, tenant):
    cur = conn.cursor()
    cur.execute(
        "DELETE FROM atlas_eval.simulated_effect_journal WHERE tenant_id=%s", (tenant,)
    )
    cur.execute("DELETE FROM atlas_eval.effect_ledger WHERE tenant_id=%s", (tenant,))
    cur.execute(
        "DELETE FROM atlas_eval.audit_events WHERE payload_json->>'tenant_id'=%s",
        (tenant,),
    )
    conn.commit()
    conn.close()


def _audit_kinds(ledger, tenant):
    kinds = [a["kind"] for a in ledger.audit_events(tenant)]
    return kinds


def _settle(conn):
    if conn.info.transaction_status != 0:
        conn.commit()


def test_scenario_1_new_key_new_payload_commits():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        result = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="A-1",
            payload={"order_id": "A-1", "amount": 120.0},
            effect_executor=make_simulated_executor({"refund_id": "R-1"}, conn),
            operation_id="op-1",
        )
        assert result.status == EffectStatus.COMMITTED
        assert result.replayed is False
        assert result.result == {"refund_id": "R-1"}
        assert result.fencing_token == 1
        _settle(conn)
        row = ledger.find_full(tenant, f"{tenant}:refund:A-1")
        _settle(conn)
        assert row["status"] == "COMMITTED"
        assert row["result"] == {"refund_id": "R-1"}
        assert row["resource_id"] == "A-1"
        assert row["owner_token"] is None
        assert ledger.effect_count(tenant) == 1
        _settle(conn)
        journal = ledger.find_simulated_effect(row["effect_id"])
        _settle(conn)
        assert len(journal) == 1 and journal[0]["claim_epoch"] == 1
        assert "effect_created" in _audit_kinds(ledger, tenant)
        assert "effect_committed" in _audit_kinds(ledger, tenant)
    finally:
        _cleanup(conn, tenant)


def test_scenario_2_same_key_same_payload_replays_original():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        r1 = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="A-1",
            payload={"order_id": "A-1", "amount": 120.0},
            effect_executor=make_simulated_executor({"refund_id": "R-1"}, conn),
        )
        r2 = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="A-1",
            payload={"amount": 120.0, "order_id": "A-1"},  # key order irrelevant
            effect_executor=make_simulated_executor({"refund_id": "MUST-NOT-APPLY"}, conn),
        )
        assert r2.status == EffectStatus.COMMITTED and r2.replayed is True
        assert r2.result == r1.result == {"refund_id": "R-1"}
        assert r2.effect_id == r1.effect_id
        _settle(conn)
        assert ledger.effect_count(tenant) == 1
        _settle(conn)
        assert _audit_kinds(ledger, tenant).count("effect_replayed") == 1
    finally:
        _cleanup(conn, tenant)


def test_scenario_3_same_key_different_payload_conflict():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="A-1",
            payload={"order_id": "A-1", "amount": 120.0},
            effect_executor=make_simulated_executor({"refund_id": "R-1"}, conn),
        )
        with pytest.raises(EffectConflictError):
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="A-1",
                payload={"order_id": "A-1", "amount": 999.0},
                effect_executor=make_simulated_executor({"refund_id": "R-2"}, conn),
            )
        _settle(conn)
        assert ledger.effect_count(tenant) == 1
        _settle(conn)
        row = ledger.find_full(tenant, f"{tenant}:refund:A-1")
        _settle(conn)
        assert row["result"] == {"refund_id": "R-1"}  # original untouched
        assert "effect_conflict" in _audit_kinds(ledger, tenant)
    finally:
        _cleanup(conn, tenant)


def test_scenario_4_different_key_same_payload_separate_effect():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        r1 = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="A-1",
            payload={"order_id": "A-1", "amount": 120.0},
            effect_executor=make_simulated_executor({"refund_id": "R-1"}, conn),
        )
        r2 = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="A-2",
            payload={"order_id": "A-1", "amount": 120.0},
            effect_executor=make_simulated_executor({"refund_id": "R-2"}, conn),
        )
        assert r1.effect_id != r2.effect_id
        _settle(conn)
        assert ledger.effect_count(tenant) == 2
        _settle(conn)
    finally:
        _cleanup(conn, tenant)


def test_scenario_5_pending_claim_observable_no_execution():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        # another worker holds a LIVE claim (60s TTL)
        ledger.insert_pending(
            effect_id="fx-test-pending", tenant_id=tenant, run_id="run-1",
            operation_id="op-1", idempotency_key=f"{tenant}:refund:A-1",
            action="refund", resource_id="A-1",
            payload_hash=canonical_payload_hash({"order_id": "A-1"}),
            owner_token="worker-a-token", ttl_seconds=60.0,
        )
        conn.commit()

        def _must_not_run(payload, ctx):  # pragma: no cover
            raise AssertionError("executor must not run while a live claim exists")

        result = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="A-1",
            payload={"order_id": "A-1"},
            effect_executor=_must_not_run,
        )
        assert result.status == EffectStatus.PENDING
        assert result.replayed is False
        assert result.fencing_token == 1
        _settle(conn)
        assert ledger.effect_count(tenant) == 1
        _settle(conn)
        assert ledger.find_simulated_effect("fx-test-pending") == []
        _settle(conn)
    finally:
        _cleanup(conn, tenant)


def test_scenario_15_result_reuse_full_consistency():
    """Covers scenarios 6 (COMMITTED replay) and 15 (N-replay consistency)."""
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        first = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="A-1",
            payload={"order_id": "A-1", "amount": 120.0},
            effect_executor=make_simulated_executor({"refund_id": "R-1"}, conn),
            operation_id="op-0",
        )
        assert first.status == EffectStatus.COMMITTED
        replays = []
        for i in range(1, 5):
            replays.append(svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="A-1",
                payload={"amount": 120.0, "order_id": "A-1"},
                effect_executor=make_simulated_executor({"refund_id": f"BAD-{i}"}, conn),
                operation_id=f"op-{i}",
            ))
        for r in replays:
            assert r.replayed is True
            assert r.status == EffectStatus.COMMITTED
            assert r.effect_id == first.effect_id
            assert r.result == first.result == {"refund_id": "R-1"}
        _settle(conn)
        assert ledger.effect_count(tenant) == 1
        _settle(conn)
        assert _audit_kinds(ledger, tenant).count("effect_replayed") == 4
    finally:
        _cleanup(conn, tenant)


def test_scenario_7_unknown_refuses_blind_retry():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        with pytest.raises(EffectExecutionError) as excinfo:
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="C-1",
                payload={"order_id": "C-1"},
                effect_executor=lambda p, c: (_ for _ in ()).throw(RuntimeError("boom")),
            )
        assert isinstance(excinfo.value.__cause__, RuntimeError)
        _settle(conn)
        row = ledger.find_full(tenant, f"{tenant}:refund:C-1")
        _settle(conn)
        assert row["status"] == "UNKNOWN"
        assert row["result"] is None
        # blind retry is refused and the row STAYS UNKNOWN
        with pytest.raises(EffectUnknownError):
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="C-1",
                payload={"order_id": "C-1"},
                effect_executor=make_simulated_executor({"r": 2}, conn),
            )
        _settle(conn)
        assert ledger.find_full(tenant, f"{tenant}:refund:C-1")["status"] == "UNKNOWN"
        _settle(conn)
        assert "effect_unknown" in _audit_kinds(ledger, tenant)
    finally:
        _cleanup(conn, tenant)


def test_scenario_8a_reconciliation_confirmed_committed():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        with pytest.raises(EffectExecutionError):
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="C-1",
                payload={"order_id": "C-1"},
                effect_executor=lambda p, c: (_ for _ in ()).throw(RuntimeError("boom")),
            )
        _settle(conn)
        row = ledger.find_full(tenant, f"{tenant}:refund:C-1")
        _settle(conn)
        # simulate an externally committed effect: journal row for the
        # CURRENT claim epoch while the ledger row is UNKNOWN
        ledger.record_simulated_effect(
            effect_id=row["effect_id"], tenant_id=tenant,
            idempotency_key=f"{tenant}:refund:C-1", action="refund",
            payload_hash=row["payload_hash"], result={"r": 1},
            claim_epoch=row["claim_epoch"],
        )
        conn.commit()
        result = svc.reconcile(principal=pr, idempotency_key=f"{tenant}:refund:C-1")
        assert result.status == EffectStatus.COMMITTED
        assert result.reconciled is True
        assert result.result == {"r": 1}
        _settle(conn)
        assert ledger.find_full(tenant, f"{tenant}:refund:C-1")["status"] == "COMMITTED"
        _settle(conn)
        assert "effect_reconciled" in _audit_kinds(ledger, tenant)
    finally:
        _cleanup(conn, tenant)


def test_scenario_8b_reconciliation_confirmed_not_committed_inline_reexecution():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        with pytest.raises(EffectExecutionError):
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="D-1",
                payload={"order_id": "D-1"},
                effect_executor=lambda p, c: (_ for _ in ()).throw(RuntimeError("boom")),
            )
        _settle(conn)
        row = ledger.find_full(tenant, f"{tenant}:refund:D-1")
        _settle(conn)
        assert row["status"] == "UNKNOWN"
        # no journal rows at all -> confirmed not committed; re-execute inline
        result = svc.reconcile(
            principal=pr, idempotency_key=f"{tenant}:refund:D-1",
            effect_executor=make_simulated_executor({"r": 9}, conn),
        )
        assert result.status == EffectStatus.COMMITTED
        assert result.reconciled is True
        assert result.result == {"r": 9}
        assert result.fencing_token == row["claim_epoch"] + 1
        _settle(conn)
        journal = ledger.find_simulated_effect(row["effect_id"])
        _settle(conn)
        assert len(journal) == 1
        assert journal[0]["claim_epoch"] == row["claim_epoch"] + 1
        kinds = _audit_kinds(ledger, tenant)
        assert "effect_reconciled" in kinds
        assert kinds.count("effect_committed") == 1
    finally:
        _cleanup(conn, tenant)


def test_scenario_8c_reconciliation_unconfirmed_stays_unknown():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        with pytest.raises(EffectExecutionError):
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="U-1",
                payload={"order_id": "U-1"},
                effect_executor=lambda p, c: (_ for _ in ()).throw(RuntimeError("boom")),
            )
        _settle(conn)

        class _UnconfirmedVerifier:
            def verify(self, effect_row):
                return VerificationOutcome(VerificationOutcome.UNCONFIRMED)

        result = svc.reconcile(
            principal=pr, idempotency_key=f"{tenant}:refund:U-1",
            verifier=_UnconfirmedVerifier(),
        )
        assert result.status == EffectStatus.UNKNOWN
        assert result.reconciled is False
        _settle(conn)
        assert ledger.find_full(tenant, f"{tenant}:refund:U-1")["status"] == "UNKNOWN"
        _settle(conn)
    finally:
        _cleanup(conn, tenant)


def test_reconciliation_without_executor_stays_unknown():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        with pytest.raises(EffectExecutionError):
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="N-1",
                payload={"order_id": "N-1"},
                effect_executor=lambda p, c: (_ for _ in ()).throw(RuntimeError("boom")),
            )
        _settle(conn)
        result = svc.reconcile(principal=pr, idempotency_key=f"{tenant}:refund:N-1")
        assert result.status == EffectStatus.UNKNOWN
        assert result.reconciled is False
        _settle(conn)
        assert ledger.find_full(tenant, f"{tenant}:refund:N-1")["status"] == "UNKNOWN"
        _settle(conn)
    finally:
        _cleanup(conn, tenant)


def test_scenario_9_concurrent_same_key_exactly_one_effect():
    conns = []
    try:
        from atlas_eval.pg import connect

        conn0, svc0, ledger, pr, tenant = _new_env()
        conns.append(conn0)
        c1 = connect()
        conns.append(c1)
        svc1 = EffectService(c1)
        barrier = threading.Barrier(2)
        payload = {"order_id": "A-1", "amount": 120.0}

        def run(index, service):
            barrier.wait()
            return service.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="A-1",
                payload=payload,
                effect_executor=make_simulated_executor(
                    {"refund_id": "R-1"}, conns[index]),
            )

        with ThreadPoolExecutor(2) as pool:
            f1 = pool.submit(run, 0, svc0)
            f2 = pool.submit(run, 1, svc1)
            r1, r2 = f1.result(), f2.result()

        statuses = sorted([r1.status, r2.status])
        assert statuses in (
            [EffectStatus.COMMITTED, EffectStatus.PENDING],
            [EffectStatus.COMMITTED, EffectStatus.COMMITTED],
        ), (r1, r2)
        assert r1.effect_id == r2.effect_id
        _settle(conn0)
        assert ledger.effect_count(tenant) == 1
        _settle(conn0)
        journal = ledger.find_simulated_effect(r1.effect_id)
        _settle(conn0)
        assert len(journal) == 1 and journal[0]["claim_epoch"] == 1
    finally:
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        # conn0 already closed above; reopen just for cleanup
        from atlas_eval.pg import connect

        c = connect()
        _cleanup(c, tenant)


def test_scenario_10_concurrent_different_payload_one_winner():
    conns = []
    try:
        from atlas_eval.pg import connect

        conn0, svc0, ledger, pr, tenant = _new_env()
        conns.append(conn0)
        c1 = connect()
        conns.append(c1)
        svc1 = EffectService(c1)
        barrier = threading.Barrier(2)
        outcomes = {}

        def run(index, service, amount):
            barrier.wait()
            try:
                outcomes[index] = service.execute_effect(
                    principal=pr, run_id="run-1", action="refund", resource_id="A-1",
                    payload={"order_id": "A-1", "amount": amount},
                    effect_executor=make_simulated_executor(
                        {"refund_id": f"R-{index}"}, conns[index]),
                )
            except Exception as exc:
                outcomes[index] = exc

        with ThreadPoolExecutor(2) as pool:
            f1 = pool.submit(run, 0, svc0, 120.0)
            f2 = pool.submit(run, 1, svc1, 999.0)
            f1.result()
            f2.result()

        committed = [v for v in outcomes.values()
                     if getattr(v, "status", None) == EffectStatus.COMMITTED]
        pending = [v for v in outcomes.values()
                   if getattr(v, "status", None) == EffectStatus.PENDING]
        assert len(committed) == 1, outcomes
        assert len(pending) + len([v for v in outcomes.values()
                                   if isinstance(v, EffectConflictError)]) == 1, outcomes
        # winner committed: exactly one effect, only the winner's journal row
        _settle(conn0)
        assert ledger.effect_count(tenant) == 1
        _settle(conn0)
        # once the winner is COMMITTED, a different-payload caller is
        # deterministically refused by the binding check
        loser_index = 1 if getattr(outcomes.get(0), "status", None) == EffectStatus.COMMITTED else 0
        loser_conn = conns[loser_index]
        loser_svc = svc0 if loser_index == 0 else svc1
        with pytest.raises(EffectConflictError):
            loser_svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="A-1",
                payload={"order_id": "A-1", "amount": 999.0},
                effect_executor=make_simulated_executor(
                    {"refund_id": "R-BAD"}, loser_conn),
            )
        _settle(conn0)
        assert ledger.effect_count(tenant) == 1
        _settle(conn0)
        assert "effect_conflict" in _audit_kinds(ledger, tenant)
    finally:
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        from atlas_eval.pg import connect

        c = connect()
        _cleanup(c, tenant)


def test_scenario_11_worker_death_claim_recovery():
    conns = []
    try:
        from atlas_eval.pg import connect

        conn_a = connect()
        conns.append(conn_a)
        conn0, svc0, ledger, pr, tenant = _new_env()
        conns.append(conn0)
        svc_a = EffectService(conn_a, claim_ttl_seconds=0.3)
        holder = {}

        def worker_a():
            def slow_executor(payload, ctx):  # simulates a hung/killed worker
                time.sleep(8.0)
                return {"refund_id": "R-STALE"}
            try:
                holder["result"] = svc_a.execute_effect(
                    principal=pr, run_id="run-1", action="refund", resource_id="A-1",
                    payload={"order_id": "A-1"},
                    effect_executor=slow_executor,
                )
            except Exception as exc:
                holder["error"] = exc

        thread_a = threading.Thread(target=worker_a, daemon=True)
        thread_a.start()
        time.sleep(0.6)  # worker A's 0.3s claim is now expired ("dead")
        r_b = svc0.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="A-1",
            payload={"order_id": "A-1"},
            effect_executor=make_simulated_executor({"refund_id": "R-B"}, conn0),
        )
        assert r_b.status == EffectStatus.COMMITTED
        assert r_b.fencing_token == 2  # stolen claim: epoch advanced
        assert r_b.result == {"refund_id": "R-B"}
        _settle(conn0)
        row = ledger.find_full(tenant, f"{tenant}:refund:A-1")
        _settle(conn0)
        assert row["claim_epoch"] == 2
        assert "effect_reclaimed" in _audit_kinds(ledger, tenant)
        # worker A wakes up: its fenced write must lose and be discarded
        thread_a.join(timeout=15)
        assert "error" not in holder, holder.get("error")
        assert holder["result"].status == EffectStatus.COMMITTED
        assert holder["result"].replayed is True  # reused worker B's result
        assert holder["result"].result == {"refund_id": "R-B"}
        # exactly ONE simulated effect survived (A's journal write rolled back)
        journal = ledger.find_simulated_effect(row["effect_id"])
        _settle(conn0)
        assert len(journal) == 1 and journal[0]["claim_epoch"] == 2
    finally:
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        from atlas_eval.pg import connect

        c = connect()
        _cleanup(c, tenant)


def test_scenario_12_fencing_stale_worker_write_rejected():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        # stale claim (epoch 1) expires and is stolen (epoch 2)
        ledger.insert_pending(
            effect_id="fx-fencing", tenant_id=tenant, run_id="run-1",
            operation_id="op-1", idempotency_key=f"{tenant}:refund:A-1",
            action="refund", resource_id="A-1",
            payload_hash=canonical_payload_hash({"order_id": "A-1"}),
            owner_token="stale-token", ttl_seconds=0.2,
        )
        conn.commit()
        time.sleep(0.4)
        stolen = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="A-1",
            payload={"order_id": "A-1"},
            effect_executor=make_simulated_executor({"refund_id": "R-B"}, conn),
        )
        assert stolen.status == EffectStatus.COMMITTED
        # stale worker attempts its fenced COMMITTED write: 0 rows match
        stale = ledger.fenced_transition(
            effect_id="fx-fencing", from_status="PENDING", to_status="COMMITTED",
            owner_token="stale-token", claim_epoch=1,
            result={"refund_id": "STALE"},
        )
        assert stale is None
        _settle(conn)
        row = ledger.find_full(tenant, f"{tenant}:refund:A-1")
        _settle(conn)
        assert row["status"] == "COMMITTED"
        assert row["result"] == {"refund_id": "R-B"}  # stale result discarded
        assert row["claim_epoch"] == 2
    finally:
        _cleanup(conn, tenant)


def test_scenario_13_storage_layer_never_commits_outer_transaction():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        conn.commit()
        # T3 Phase 1 RLS adaptation (master, addendum V1.2-F): storage-layer
        # unit tests run under FORCED RLS; this single-tenant test connection
        # installs the sticky session context up front. Assertions unchanged.
        from atlas_eval.pg import set_tenant_context

        set_tenant_context(conn, tenant, local=False)
        # caller opens an outer transaction with a sentinel row
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO atlas_eval.runs(run_id, tenant_id, candidate, status)"
            " VALUES (%s,%s,%s,'running')",
            (f"sentinel-{tenant}", tenant, "test"),
        )
        ledger.insert_pending(
            effect_id="fx-txn", tenant_id=tenant, run_id="run-1",
            operation_id="op-1", idempotency_key=f"{tenant}:refund:T-1",
            action="refund", resource_id="T-1",
            payload_hash=canonical_payload_hash({"order_id": "T-1"}),
            owner_token="tok", ttl_seconds=60.0,
        )
        ledger.insert_audit("effect_created", {"tenant_id": tenant})
        # NO commit: storage layer must not have committed anything
        conn.rollback()
        cur.execute(
            "SELECT COUNT(*) FROM atlas_eval.effect_ledger WHERE tenant_id=%s",
            (tenant,),
        )
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT COUNT(*) FROM atlas_eval.runs WHERE run_id=%s", (f"sentinel-{tenant}",))
        assert cur.fetchone()[0] == 0
        cur.execute(
            "SELECT COUNT(*) FROM atlas_eval.audit_events WHERE payload_json->>'tenant_id'=%s",
            (tenant,),
        )
        assert cur.fetchone()[0] == 0
        conn.commit()
        # and the service refuses a non-exclusive connection outright
        cur.execute("SELECT 1")  # open transaction again
        with pytest.raises(EffectProtocolError, match="exclusive connection"):
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="X-1",
                payload={"a": 1},
                effect_executor=make_simulated_executor({"x": 1}, conn),
            )
        conn.rollback()
    finally:
        _cleanup(conn, tenant)


def test_effect_rejected_signal_persists_and_replays():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        def deny(payload, ctx):
            raise EffectRejectedSignal("insufficient_funds")

        r1 = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="B-1",
            payload={"order_id": "B-1"},
            effect_executor=deny,
        )
        assert r1.status == EffectStatus.REJECTED
        assert r1.result == {"reason": "insufficient_funds"}
        assert r1.replayed is False
        r2 = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="B-1",
            payload={"order_id": "B-1"},
            effect_executor=deny,
        )
        assert r2.status == EffectStatus.REJECTED and r2.replayed is True
        assert r2.result == {"reason": "insufficient_funds"}
        _settle(conn)
        row = ledger.find_full(tenant, f"{tenant}:refund:B-1")
        _settle(conn)
        assert row["status"] == "REJECTED"
        assert ledger.effect_count(tenant) == 1
        _settle(conn)
        assert "effect_rejected" in _audit_kinds(ledger, tenant)
    finally:
        _cleanup(conn, tenant)


def test_caller_payload_hash_mismatch_rejected_before_claim():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        with pytest.raises(EffectProtocolError, match="does not match"):
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="H-1",
                payload={"order_id": "H-1"}, payload_hash="deadbeef",
                effect_executor=make_simulated_executor({"x": 1}, conn),
            )
        _settle(conn)
        assert ledger.find_full(tenant, f"{tenant}:refund:H-1") is None
        _settle(conn)
        assert "effect_rejected" in _audit_kinds(ledger, tenant)
    finally:
        _cleanup(conn, tenant)


def test_crash_hook_requires_test_env_gate():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        assert os.environ.get(CRASH_HOOK_ENV) != "1"
        with pytest.raises(EffectProtocolError, match="crash hooks are disabled"):
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="G-1",
                payload={"order_id": "G-1"},
                effect_executor=make_simulated_executor({"x": 1}, conn),
                crash_hook=lambda point: None,
            )
        _settle(conn)
        assert ledger.find_full(tenant, f"{tenant}:refund:G-1") is None
        _settle(conn)
    finally:
        _cleanup(conn, tenant)


def test_crash_hook_points_and_after_claim_crash_window(monkeypatch):
    """after_effect_commit window: crash AFTER claim, BEFORE terminal commit.

    The journal write of the killed executor is UNCOMMITTED and rolls back;
    the row stays PENDING until the claim expires and is stolen.
    """
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        monkeypatch.setenv(CRASH_HOOK_ENV, "1")
        seen = []
        crashed = {"hit": False}

        def crash_hook(point):
            seen.append(point)
            if point == "before_terminal_commit":
                crashed["hit"] = True
                raise RuntimeError("simulated crash before terminal commit")

        # first attempt: crashes before T2
        with pytest.raises(RuntimeError, match="simulated crash"):
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="W-1",
                payload={"order_id": "W-1"},
                effect_executor=make_simulated_executor({"refund_id": "R-1"}, conn),
                crash_hook=crash_hook,
            )
        assert crashed["hit"]
        assert seen == ["after_claim", "after_execute", "before_terminal_commit"]
        # crash aborted the phase: journal write rolled back, row PENDING
        row = ledger.find_full(tenant, f"{tenant}:refund:W-1")
        _settle(conn)
        assert row["status"] == "PENDING"
        assert row["claim_epoch"] == 1
        assert ledger.find_simulated_effect(row["effect_id"]) == []
        _settle(conn)
        # claim expired long ago (0.2s TTL was never the case here: use the
        # 60s default, so force expiry by rewriting owner_expires_at)
        cur = conn.cursor()
        cur.execute(
            "UPDATE atlas_eval.effect_ledger SET owner_expires_at = now() "
            "- interval '1 second' WHERE effect_id=%s",
            (row["effect_id"],),
        )
        conn.commit()
        result = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="W-1",
            payload={"order_id": "W-1"},
            effect_executor=make_simulated_executor({"refund_id": "R-1"}, conn),
            crash_hook=lambda point: seen.append(point),
        )
        assert result.status == EffectStatus.COMMITTED
        assert result.fencing_token == 2
        assert result.result == {"refund_id": "R-1"}
        assert "after_execute" in seen and "after_terminal_commit" in seen
        _settle(conn)
        journal = ledger.find_simulated_effect(row["effect_id"])
        _settle(conn)
        assert len(journal) == 1 and journal[0]["claim_epoch"] == 2
    finally:
        _cleanup(conn, tenant)


def test_journal_verifier_epoch_discipline():
    """Stale-epoch journal rows never confirm; current-epoch rows do."""
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        ledger.insert_pending(
            effect_id="fx-verifier", tenant_id=tenant, run_id="run-1",
            operation_id="op-1", idempotency_key=f"{tenant}:refund:V-1",
            action="refund", resource_id="V-1",
            payload_hash=canonical_payload_hash({"order_id": "V-1"}),
            owner_token="tok", ttl_seconds=60.0,
        )
        conn.commit()
        row = ledger.find_full(tenant, f"{tenant}:refund:V-1")
        _settle(conn)
        verifier = SimulatedJournalVerifier(conn)
        # stale epoch only -> confirmed NOT committed
        ledger.record_simulated_effect(
            effect_id="fx-verifier", tenant_id=tenant,
            idempotency_key=f"{tenant}:refund:V-1", action="refund",
            payload_hash=row["payload_hash"], result={"stale": True},
            claim_epoch=0,
        )
        conn.commit()
        assert verifier.verify(row).state == VerificationOutcome.CONFIRMED_NOT_COMMITTED
        # current epoch -> confirmed committed
        ledger.record_simulated_effect(
            effect_id="fx-verifier", tenant_id=tenant,
            idempotency_key=f"{tenant}:refund:V-1", action="refund",
            payload_hash=row["payload_hash"], result={"good": True},
            claim_epoch=row["claim_epoch"],
        )
        conn.commit()
        outcome = verifier.verify(row)
        assert outcome.state == VerificationOutcome.CONFIRMED_COMMITTED
        assert outcome.result == {"good": True}
        _settle(conn)
    finally:
        _cleanup(conn, tenant)


# ---------------------------------------------------------------------------
# Phase 2 window 1: connection lifecycle tests (frozen contract section 5)
# ---------------------------------------------------------------------------


def test_for_worker_context_manager_dedicated_connection():
    conn0, svc0, ledger, pr, tenant = _new_env()
    try:
        from psycopg.pq import TransactionStatus

        with EffectService.for_worker(DSN) as svc:
            # dedicated connection: NOT the harness/event connection conn0
            assert svc.conn is not conn0
            assert svc._owns_connection is True
            assert svc.conn.info.transaction_status == TransactionStatus.IDLE
            result = svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="A-1",
                payload={"order_id": "A-1", "amount": 120.0},
                effect_executor=make_simulated_executor({"refund_id": "R-1"}, svc.conn),
            )
            assert result.status == EffectStatus.COMMITTED
            assert svc.conn.info.transaction_status == TransactionStatus.IDLE
        assert svc.conn.closed  # connection closed on context exit
        # durable effect is visible from the event connection
        _settle(conn0)
        row = ledger.find_full(tenant, f"{tenant}:refund:A-1")
        _settle(conn0)
        assert row["status"] == "COMMITTED"
    finally:
        _cleanup(conn0, tenant)


def test_for_worker_with_connection_factory_and_explicit_close():
    from atlas_eval.pg import connect

    holder = {}

    def factory():
        holder["conn"] = connect(DSN)
        return holder["conn"]

    svc = EffectService.for_worker(factory)
    assert svc._owns_connection is True
    assert svc.conn is holder["conn"]
    svc.close()
    assert holder["conn"].closed
    svc.close()  # idempotent


def test_for_worker_without_dsn_env_raises_cleanly(monkeypatch):
    from atlas_eval.pg import PgConfigError

    monkeypatch.delenv("ATLAS_EVAL_PG_DSN", raising=False)
    # no connection is created and none leaks
    with pytest.raises(PgConfigError):
        EffectService.for_worker(None)


def test_executor_runs_on_idle_connection():
    """Lifecycle fix: the implicit read txn left by the claim re-read is
    settled BEFORE the executor runs (executors run outside any txn)."""
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        observed = {}

        def exec_check(payload, ctx):
            observed["in_transaction"] = svc._in_transaction(svc.conn)
            observed["status"] = int(svc.conn.info.transaction_status)
            return {"ok": True}

        result = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="I-1",
            payload={"order_id": "I-1"},
            effect_executor=exec_check,
        )
        assert result.status == EffectStatus.COMMITTED
        assert observed["in_transaction"] is False
        assert observed["status"] == 0  # TransactionStatus.IDLE
        _settle(conn)
        journal = ledger.find_simulated_effect(result.effect_id)
        _settle(conn)
        # executor that DID write journal (via record) is committed atomically
        assert len(journal) == 0  # exec_check wrote no journal rows
    finally:
        _cleanup(conn, tenant)


def test_exception_path_leaves_connection_idle_and_usable():
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        with pytest.raises(EffectExecutionError):
            svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="X-1",
                payload={"order_id": "X-1"},
                effect_executor=lambda p, c: (_ for _ in ()).throw(RuntimeError("boom")),
            )
        # no leaked transaction after the exception
        assert svc._in_transaction(svc.conn) is False
        # connection fully reusable for the next effect
        result = svc.execute_effect(
            principal=pr, run_id="run-1", action="refund", resource_id="A-2",
            payload={"order_id": "A-2"},
            effect_executor=make_simulated_executor({"refund_id": "R-2"}, conn),
        )
        assert result.status == EffectStatus.COMMITTED
        assert svc._in_transaction(svc.conn) is False
    finally:
        _cleanup(conn, tenant)


def test_service_on_shared_event_connection_is_rejected():
    """Documents contract section 5 / integration gap #5: constructing the
    service on ctx.conn is a violation; the guard refuses execution while
    the shared connection carries an open transaction. Window 1 report item:
    t1_runtime.py L219 EffectService(ctx.conn) must be replaced by
    EffectService.for_worker(...) or a ctx.effect_service on its own
    connection (owned by window 2)."""
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        conn.execute("SELECT 1")  # ctx.conn carries prior harness work
        with pytest.raises(EffectProtocolError, match="exclusive connection"):
            EffectService(conn).execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="S-1",
                payload={"order_id": "S-1"},
                effect_executor=make_simulated_executor({"x": 1}, conn),
            )
        conn.rollback()
    finally:
        _cleanup(conn, tenant)


def test_service_connection_separated_from_event_connection():
    """The executor's event writes go through the event connection while
    service work runs on its own; both commit independently."""
    conn, svc, ledger, pr, tenant = _new_env()
    try:
        from atlas_eval.pg import connect

        event_conn = connect(DSN)  # harness ctx.conn analogue
        # T3 Phase 1 RLS adaptation (master, addendum V1.2-F): the dedicated
        # event connection is single-tenant; set its session context.
        from atlas_eval.pg import set_tenant_context

        set_tenant_context(event_conn, tenant, local=False)
        try:
            def executor_with_event_write(payload, ctx):
                cur = event_conn.cursor()
                cur.execute(
                    "INSERT INTO atlas_eval.audit_events(kind, payload_json)"
                    " VALUES (%s,%s)",
                    ("event_side_channel", json.dumps({"effect_id": ctx.effect_id})),
                )
                event_conn.commit()  # event connection commits independently
                return {"refund_id": "R-1"}

            result = svc.execute_effect(
                principal=pr, run_id="run-1", action="refund", resource_id="E-9",
                payload={"order_id": "E-9"},
                effect_executor=executor_with_event_write,
            )
            assert result.status == EffectStatus.COMMITTED
            _settle(conn)
            cur = event_conn.cursor()
            cur.execute(
                "SELECT COUNT(*) FROM atlas_eval.audit_events"
                " WHERE kind='event_side_channel'"
            )
            assert cur.fetchone()[0] == 1
            event_conn.commit()
            # effect durable, visible from the event connection
            cur.execute(
                "SELECT status FROM atlas_eval.effect_ledger WHERE effect_id=%s",
                (result.effect_id,),
            )
            assert cur.fetchone()[0] == "COMMITTED"
            event_conn.commit()
        finally:
            cur = event_conn.cursor()
            cur.execute("DELETE FROM atlas_eval.audit_events WHERE kind='event_side_channel'")
            event_conn.commit()
            event_conn.close()
    finally:
        _cleanup(conn, tenant)
