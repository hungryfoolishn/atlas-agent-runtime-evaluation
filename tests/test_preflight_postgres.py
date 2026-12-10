"""M2 preflight checks as pytest tests.

These require a local PostgreSQL test instance (ATLAS_EVAL_PG_DSN). Without
it they SKIP with an explicit environment reason - a skip is not a pass, and
CI (no database) is expected to skip them while the local preflight run
produces real evidence.
"""

import json
import os
import subprocess
import sys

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
    reason="ATLAS_EVAL_PG_DSN not reachable: environment-dependent preflight check (run locally with a PostgreSQL test instance)",
)


def test_pg_connect_parent_and_worker():
    from atlas_eval.preflight import check_pg_parent_connect, check_pg_worker_connect
    from pathlib import Path

    p = check_pg_parent_connect(Path("reports/m2/preflight"))
    assert p.status == "PASS", p.detail
    w = check_pg_worker_connect(Path("reports/m2/preflight"))
    assert w.status == "PASS", w.detail


def test_langgraph_postgres_cross_process():
    from atlas_eval.preflight import check_langgraph_postgres_cross_process
    from pathlib import Path

    r = check_langgraph_postgres_cross_process(Path("reports/m2/preflight"))
    assert r.status == "PASS", r.detail


def test_agno_postgres_session_persistence():
    from atlas_eval.preflight import check_agno_postgres_session_persistence
    from pathlib import Path

    r = check_agno_postgres_session_persistence(Path("reports/m2/preflight"))
    assert r.status == "PASS", r.detail


def test_agno_durable_queue_worker_loss_max_attempts_1():
    from atlas_eval.preflight import check_agno_durable_queue
    from pathlib import Path

    r = check_agno_durable_queue(Path("reports/m2/preflight"))
    assert r.status == "PASS", r.detail


def test_effect_ledger_concurrent_idempotency():
    from atlas_eval.preflight import check_effect_ledger_concurrency
    from pathlib import Path

    r = check_effect_ledger_concurrency(Path("reports/m2/preflight"))
    assert r.status == "PASS", r.detail


def test_effect_ledger_payload_conflict_rejected():
    from atlas_eval.preflight import check_effect_ledger_payload_conflict
    from pathlib import Path

    r = check_effect_ledger_payload_conflict(Path("reports/m2/preflight"))
    assert r.status == "PASS", r.detail


def test_t1_real_kill_restart_both_candidates():
    from atlas_eval.preflight import _t1
    from pathlib import Path

    for candidate in ("deepagents_langgraph", "agno"):
        r = _t1(Path("reports/m2/preflight"), candidate)
        assert r.status == "PASS", r.detail


def test_t2_after_effect_commit_window_both_candidates():
    from atlas_eval.preflight import _t2
    from pathlib import Path

    for candidate in ("deepagents_langgraph", "agno"):
        r = _t2(Path("reports/m2/preflight"), candidate)
        assert r.status == "PASS", r.detail
