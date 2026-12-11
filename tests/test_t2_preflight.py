"""T2 Preflight protocol tests.

Verify the idempotency protocol table against the live EffectLedger
implementation (simulated business effect only). Requires the local
PostgreSQL test instance; otherwise SKIPPED with an explicit reason.

Verified here: the four protocol rows, payload-hash stability, and the
unique constraint. NOT verified here: real runtime execution (T2 Runtime
Integration), real provider semantics, formal 40-run experiments.
"""

import os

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


pytestmark = pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: environment-dependent T2 preflight test",
)


def test_payload_hash_key_order_stable_and_type_sensitive():
    from atlas_eval.t1_scenario import sha

    assert sha({"a": 1, "b": 2}) == sha({"b": 2, "a": 1})
    assert sha({"x": 120.0}) != sha({"x": 120})


def test_unique_constraint_exists_in_database():
    from atlas_eval.pg import HARNESS_SCHEMA, connect

    conn = connect()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM pg_indexes WHERE schemaname=%s AND "
            "tablename='effect_ledger' AND indexdef LIKE %s",
            (HARNESS_SCHEMA, "%UNIQUE%idempotency_key%"),
        )
        assert cur.fetchone()[0] >= 1
    conn.close()


def test_protocol_four_rows_and_unknown_outcome_safety():
    from atlas_eval.effect_ledger import EffectLedger, PayloadConflict
    from atlas_eval.pg import HARNESS_SCHEMA, connect

    conn = connect()
    ledger = EffectLedger(conn)
    tenant = "tenant-t2-preflight-test"
    key = f"{tenant}:refund:P-1"
    base = dict(
        tenant_id=tenant, run_id="t2-preflight-test", action="simulate_refund",
        idempotency_key=key,
    )
    try:
        # row 1: new key + new payload -> created
        outcome, eff = ledger.commit(
            operation_id="op-1", payload_hash="h1",
            result={"refund_id": "R-P-1"}, **base,
        )
        assert outcome == "created"
        # row 2: same key + same payload -> replayed with original result
        outcome, eff2 = ledger.commit(
            operation_id="op-2", payload_hash="h1",
            result={"refund_id": "R-P-1"}, **base,
        )
        assert outcome == "replayed" and eff2["result"] == eff["result"]
        # row 3: same key + different payload -> rejected, no second effect
        with pytest.raises(PayloadConflict):
            ledger.commit(
                operation_id="op-3", payload_hash="h2",
                result={"refund_id": "R-P-2"}, **base,
            )
        assert len(ledger.effects(tenant)) == 1
        # row 4: unknown/pending outcome -> refuses blind retry
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {HARNESS_SCHEMA}.effect_ledger SET status='PENDING' "
                f"WHERE tenant_id=%s AND idempotency_key=%s",
                (tenant, key),
            )
        conn.commit()
        with pytest.raises(RuntimeError, match="reconciliation"):
            ledger.commit(
                operation_id="op-4", payload_hash="h1",
                result={"refund_id": "R-P-1"}, **base,
            )
        # row 5: different key + same payload -> separate effect
        outcome, _ = ledger.commit(
            tenant_id=tenant, run_id="t2-preflight-test", action="simulate_refund",
            operation_id="op-5", idempotency_key=f"{tenant}:refund:P-2",
            payload_hash="h1", result={"refund_id": "R-P-3"},
        )
        assert outcome == "created"
        assert len(ledger.effects(tenant)) == 2
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM atlas_eval.effect_ledger WHERE tenant_id=%s", (tenant,))
            cur.execute("DELETE FROM atlas_eval.audit_events WHERE payload_json->>'tenant_id'=%s", (tenant,))
        conn.commit()
        conn.close()
