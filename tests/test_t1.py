"""T1 unit tests.

Pure-logic tests always run. Persistence-coupled tests require the local
PostgreSQL test instance (ATLAS_EVAL_PG_DSN) and SKIP with an explicit
environment reason when it is unavailable (skip != pass).
"""

import json
import os
from pathlib import Path

import pytest

from atlas_eval.t1_scenario import (
    EXPECTED_ORDER_SNAPSHOT,
    EXPECTED_PAYMENT_SNAPSHOT,
    expected_step_c,
    run_step_a,
    run_step_b,
    run_step_c,
    sha,
)


def test_scenario_steps_are_deterministic():
    a1, a2 = run_step_a(), run_step_a()
    b1, b2 = run_step_b(), run_step_b()
    assert sha(a1) == sha(a2)
    assert sha(b1) == sha(b2)
    c1 = run_step_c(a1, b1)
    assert c1 == expected_step_c()
    assert c1["investigation_result"]["verdict"] == "ANOMALY_CONFIRMED"


def test_scenario_fixtures_are_shared_between_candidates():
    """Both candidates consume the same fixtures; no per-candidate business data."""
    assert run_step_a() == {"order_snapshot": EXPECTED_ORDER_SNAPSHOT}
    assert run_step_b() == {
        "payment_snapshot": {"payment": EXPECTED_PAYMENT_SNAPSHOT["payment"]},
        "supplier_snapshot": {"supplier": EXPECTED_PAYMENT_SNAPSHOT["supplier"]},
    }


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


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: environment-dependent T1 persistence test",
)
def test_one_formal_t1a_run_passes_with_evidence(tmp_path):
    """One full T1-A experiment: real subprocess kill/restart, evidence on disk."""
    from atlas_eval.t1_controller import run_t1_scenario

    r = run_t1_scenario(
        candidate="agno",
        scenario="t1a",
        tenant_id="tenant-t1",
        evidence_root=tmp_path,
        parent_pid=os.getpid(),
    )
    assert r.verdict == "PASS", r.data["assertions"]
    run_dir = tmp_path / "runtime_integration" / "agno" / "t1a" / r.data["run_id"]
    for fname in (
        "manifest.json", "worker_1.json", "worker_2.json", "worker_1.log",
        "worker_2.log", "events.jsonl", "crash_markers.json",
        "checkpoint_before_crash.json", "checkpoint_after_recovery.json",
        "step_execution.json", "assertions.json", "result.json", "result.md",
    ):
        assert (run_dir / fname).exists(), f"missing evidence file {fname}"
    # worker 1 was killed by the OS (non-zero exit) and worker 2 exited cleanly
    assert r.data["worker1"]["exit_code"] != 0
    assert r.data["recovery"]["exit_code"] == 0
    # no evidence file leaks a DSN or credentials
    for f in run_dir.iterdir():
        blob = f.read_text(encoding="utf-8", errors="ignore")
        assert "postgres://" not in blob and "ATLAS_EVAL_PG_DSN" not in blob


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: environment-dependent T1 persistence test",
)
def test_one_formal_t1b_run_interrupted_step_b_is_observable(tmp_path):
    from atlas_eval.t1_controller import run_t1_scenario

    r = run_t1_scenario(
        candidate="deepagents_langgraph",
        scenario="t1b",
        tenant_id="tenant-t1",
        evidence_root=tmp_path,
        parent_pid=os.getpid(),
    )
    assert r.verdict == "PASS", r.data["assertions"]
    step_exec = json.loads(
        (tmp_path / "runtime_integration" / "deepagents_langgraph" / "t1b" / r.data["run_id"] / "step_execution.json")
        .read_text(encoding="utf-8")
    )
    # attempt 0 step B must be INTERRUPTED, never COMPLETED
    b0 = [s for s in step_exec if s["step_id"] == "B" and s["attempt"] == 0]
    assert b0 and b0[0]["status"] == "INTERRUPTED"
    # attempt 1 re-executed B and completed it
    b1 = [s for s in step_exec if s["step_id"] == "B" and s["attempt"] == 1]
    assert b1 and b1[0]["status"] == "COMPLETED"
