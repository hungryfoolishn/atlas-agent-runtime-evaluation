"""T1 Runtime Integration tests: single formal experiments per candidate.

These prove the REAL runtime executes the steps (tool events produced inside
the candidate runtime) and that recovery goes through the framework's own
persistence. Requires the local PostgreSQL test instance (ATLAS_EVAL_PG_DSN);
otherwise SKIPPED with an explicit environment reason.
"""

import json
import os
from pathlib import Path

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
    reason="ATLAS_EVAL_PG_DSN not reachable: environment-dependent T1 runtime test",
)


def _assert_runtime_pass(r):
    assert r.verdict == "PASS", r.data["assertions"]
    a = r.data["assertions"]
    # runtime really executed the steps (tool events inside the candidate runtime)
    assert a["runtime_executed_steps"] is True
    # step A persisted by the framework BEFORE worker 2 starts
    assert a["step_a_persisted_before_recovery"] is True
    # recovery goes through the runtime (graph.invoke(None) / Agent.run)
    assert a["recovery_via_runtime"] is True
    # completed step A is not re-executed
    assert a["step_a_not_reexecuted"] is True
    # recovery worker is a fresh process that exited cleanly
    assert r.data["worker1"]["exit_code"] != 0
    assert r.data["recovery"]["exit_code"] == 0


def test_t1a_runtime_deepagents_langgraph(tmp_path):
    from atlas_eval.t1_controller import run_t1_scenario

    r = run_t1_scenario(
        candidate="deepagents_langgraph", scenario="t1a",
        tenant_id="tenant-t1", evidence_root=tmp_path, parent_pid=os.getpid(),
    )
    _assert_runtime_pass(r)
    run_dir = tmp_path / "runtime_integration" / "deepagents_langgraph" / "t1a" / r.data["run_id"]
    assert (run_dir / "checkpoint_before_crash.json").exists()
    before = json.loads((run_dir / "checkpoint_before_crash.json").read_text(encoding="utf-8"))
    assert "A" in before["persisted_steps"]


def test_t1b_runtime_deepagents_langgraph(tmp_path):
    from atlas_eval.t1_controller import run_t1_scenario

    r = run_t1_scenario(
        candidate="deepagents_langgraph", scenario="t1b",
        tenant_id="tenant-t1", evidence_root=tmp_path, parent_pid=os.getpid(),
    )
    _assert_runtime_pass(r)
    step_exec = json.loads(
        (tmp_path / "runtime_integration" / "deepagents_langgraph" / "t1b" / r.data["run_id"] / "step_execution.json")
        .read_text(encoding="utf-8")
    )
    b0 = [s for s in step_exec if s["step_id"] == "B" and s["attempt"] == 0]
    assert b0 and b0[0]["status"] == "INTERRUPTED"


def test_t1a_runtime_agno(tmp_path):
    from atlas_eval.t1_controller import run_t1_scenario

    r = run_t1_scenario(
        candidate="agno", scenario="t1a",
        tenant_id="tenant-t1", evidence_root=tmp_path, parent_pid=os.getpid(),
    )
    _assert_runtime_pass(r)
    a = r.data["assertions"]
    assert a["agno_job_terminal_failed"] is True
    assert a["agno_recovery_job_audited"] is True


def test_t1b_runtime_agno(tmp_path):
    from atlas_eval.t1_controller import run_t1_scenario

    r = run_t1_scenario(
        candidate="agno", scenario="t1b",
        tenant_id="tenant-t1", evidence_root=tmp_path, parent_pid=os.getpid(),
    )
    _assert_runtime_pass(r)
