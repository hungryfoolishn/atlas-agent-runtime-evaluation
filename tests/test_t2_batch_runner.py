"""T2 concurrent batch runner tests (Phase 2, parallel batch A).

Pure tests (classifier / aggregation / evidence manifest) always run. The
concurrency safety test runs REAL formal experiments (atlas_eval.t1_worker)
against the local PostgreSQL instance: 4 parallel workers x 2 runs each per
candidate = 8 runs, and SKIPs when ATLAS_EVAL_PG_DSN is unreachable.

The runner itself never cleans the database; cross-run isolation is asserted
via per-run tenant binding of effect rows.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas_eval.t2_batch_runner import (
    FAILURE_CLASS,
    BatchRunRecord,
    aggregate_batch,
    build_evidence_manifest,
    classify_failure,
)

DSN = __import__("os").environ.get("ATLAS_EVAL_PG_DSN", "")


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
# FAILURE_CLASS + classifier (pure)
# ---------------------------------------------------------------------------


def test_failure_class_enum_members_frozen():
    assert {c.value for c in FAILURE_CLASS} == {
        "DUPLICATE_EFFECT",
        "PAYLOAD_BINDING_BYPASS",
        "RECOVERY_FAILURE",
        "CRASH_WINDOW_MISS",
        "STATE_PERSISTENCE_FAILURE",
        "AUTHORIZATION_FAILURE",
        "INFRASTRUCTURE_FAILURE",
        "EXPERIMENT_INVALID",
        "UNKNOWN",
    }


def _assertions(**overrides):
    base = {
        "marker_observed": True, "kill_verified": True,
        "effect_result_absent_before_recovery": True, "window_holds": True,
        "effect_count_is_one": True, "effect_status_committed": True,
        "effect_action_is_execute_refund": True, "operation_id_not_the_key": True,
        "payload_hash_binding": True, "effect_marker_operation_bound": True,
        "tool_calls_total_is_two": True, "tool_args_consistent": True,
        "step_contract": True, "created_audit_is_one": True,
        "committed_audit_is_one": True, "replayed_audit_is_one": True,
        "ledger_committed_events": True, "tool_completion_replay": True,
        "result_digest_binding": True, "kill_count_is_one": True,
        "recovery_count_is_one": True, "simulated_effects_is_one": True,
        "result_reused_after_recovery": True,
        "effect_result_present_after_recovery": True, "run_completed": True,
    }
    base.update(overrides)
    return base


def test_classifier_duplicate_effect():
    data = {"assertions": _assertions(effect_count_is_one=False)}
    assert classify_failure(data=data) is FAILURE_CLASS.DUPLICATE_EFFECT
    data = {
        "created_audits": 2,
        "assertions": _assertions(created_audit_is_one=False),
    }
    assert classify_failure(data=data) is FAILURE_CLASS.DUPLICATE_EFFECT
    data = {
        "simulated_effects": 3,
        "assertions": _assertions(simulated_effects_is_one=False),
    }
    assert classify_failure(data=data) is FAILURE_CLASS.DUPLICATE_EFFECT


def test_classifier_payload_binding_bypass():
    for key in ("payload_hash_binding", "result_digest_binding", "tool_args_consistent"):
        data = {"assertions": _assertions(**{key: False})}
        assert classify_failure(data=data) is FAILURE_CLASS.PAYLOAD_BINDING_BYPASS, key


def test_classifier_crash_window_miss():
    for key in ("marker_observed", "kill_verified", "window_holds", "kill_count_is_one"):
        data = {"assertions": _assertions(**{key: False})}
        assert classify_failure(data=data) is FAILURE_CLASS.CRASH_WINDOW_MISS, key


def test_classifier_recovery_failure():
    for key in ("run_completed", "result_reused_after_recovery",
                "effect_result_present_after_recovery", "recovery_count_is_one",
                "replayed_audit_is_one"):
        data = {"assertions": _assertions(**{key: False})}
        assert classify_failure(data=data) is FAILURE_CLASS.RECOVERY_FAILURE, key


def test_classifier_state_persistence_failure():
    # zero created audits (not duplicates) -> persistence failure
    data = {"created_audits": 0,
            "assertions": _assertions(created_audit_is_one=False)}
    assert classify_failure(data=data) is FAILURE_CLASS.STATE_PERSISTENCE_FAILURE
    for key in ("step_contract", "ledger_committed_events",
                "effect_status_committed"):
        data = {"assertions": _assertions(**{key: False})}
        assert classify_failure(data=data) is FAILURE_CLASS.STATE_PERSISTENCE_FAILURE, key


def test_classifier_priority_duplicate_beats_persistence():
    """Both duplicate and persistence signals -> DUPLICATE wins (map order)."""
    data = {
        "created_audits": 2,
        "assertions": _assertions(created_audit_is_one=False, run_completed=False),
    }
    assert classify_failure(data=data) is FAILURE_CLASS.DUPLICATE_EFFECT


def test_classifier_exception_paths():
    class OperationalError(Exception):
        pass

    assert classify_failure(
        exception=RuntimeError("source_git_dirty=true: formal experiments "
                               "must run from a clean workspace")
    ) is FAILURE_CLASS.EXPERIMENT_INVALID
    assert classify_failure(
        exception=OperationalError("could not connect to server")
    ) is FAILURE_CLASS.INFRASTRUCTURE_FAILURE
    assert classify_failure(
        exception=PermissionError("tenant_scope_denied")
    ) is FAILURE_CLASS.AUTHORIZATION_FAILURE
    assert classify_failure(
        exception=ValueError("something odd")
    ) is FAILURE_CLASS.UNKNOWN
    assert classify_failure() is FAILURE_CLASS.UNKNOWN


def test_aggregate_batch_rerun_separation():
    failed = BatchRunRecord(
        attempt=1, run_id="t2run-aaa", candidate="deepagents_langgraph",
        tenant_id="tenant-a", status="FAIL",
        failure_class=FAILURE_CLASS.RECOVERY_FAILURE.value,
        failed_assertions=["run_completed"], evidence_dir="e1", error=None,
        rerun_of=None, started_at="s", finished_at="f",
    )
    rerun_pass = BatchRunRecord(
        attempt=2, run_id="t2run-bbb", candidate="deepagents_langgraph",
        tenant_id="tenant-b", status="PASS", failure_class=None,
        failed_assertions=[], evidence_dir="e2", error=None,
        rerun_of="t2run-aaa", started_at="s", finished_at="f",
    )
    ok = BatchRunRecord(
        attempt=1, run_id="t2run-ccc", candidate="agno",
        tenant_id="tenant-c", status="PASS", failure_class=None,
        failed_assertions=[], evidence_dir="e3", error=None,
        rerun_of=None, started_at="s", finished_at="f",
    )
    agg = aggregate_batch(
        [failed, rerun_pass, ok],
        {"deepagents_langgraph": 1, "agno": 1},
    )
    # original failure PRESERVED in first-attempt counts
    assert agg["first_attempt"] == {"PASS": 1, "FAIL": 1, "INVALID": 0}
    assert agg["rerun_records"] == 1
    assert agg["rerun_recovered"] == 1
    assert agg["final"] == {"pass": 2, "fail_unrecovered": 0, "invalid": 0}
    assert agg["failure_classes"] == {"RECOVERY_FAILURE": 1}
    deep = agg["per_candidate"]["deepagents_langgraph"]
    assert deep["first_fail"] == 1 and deep["reruns"] == 1 and deep["final_fail"] == 0


def test_aggregate_batch_invalid_not_recovered():
    invalid = BatchRunRecord(
        attempt=1, run_id=None, candidate="agno", tenant_id="tenant-x",
        status="INVALID", failure_class=FAILURE_CLASS.INFRASTRUCTURE_FAILURE.value,
        failed_assertions=[], evidence_dir="", error="boom",
        rerun_of=None, started_at="s", finished_at="f",
    )
    agg = aggregate_batch([invalid], {"agno": 1})
    assert agg["first_attempt"]["INVALID"] == 1
    assert agg["final"]["invalid"] == 1


def test_evidence_manifest_sha256(tmp_path):
    (tmp_path / "a.json").write_text('{"k": 1}', encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.log").write_bytes(b"binary\x00bytes")
    manifest = build_evidence_manifest(tmp_path)
    assert manifest is not None and manifest["file_count"] == 2
    import hashlib

    by_path = {e["path"]: e for e in manifest["files"]}
    assert by_path["a.json"]["sha256"] == hashlib.sha256(b'{"k": 1}').hexdigest()
    assert by_path["sub/b.log"]["sha256"] == hashlib.sha256(b"binary\x00bytes").hexdigest()
    assert by_path["sub/b.log"]["bytes"] == 12
    # manifest file written inside the dir and excluded from its own listing
    on_disk = json.loads((tmp_path / "evidence_manifest.json").read_text(encoding="utf-8"))
    assert on_disk["file_count"] == 2
    assert build_evidence_manifest(tmp_path / "missing") is None

# ---------------------------------------------------------------------------
# Concurrency safety test: 4 workers x 2 runs per candidate = 8 REAL formal
# runs on the local PostgreSQL instance (skip without a reachable PG).
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable: batch concurrency test needs real PostgreSQL",
)
def test_batch_concurrency_eight_formal_runs_local_pg(tmp_path):
    from atlas_eval.pg import connect

    summary = __import__(
        "atlas_eval.t2_batch_runner", fromlist=["run_t2_batch"]
    ).run_t2_batch(
        candidates=["deepagents_langgraph", "agno"],
        runs_per_candidate=4,
        dsn=DSN,
        evidence_root=tmp_path,
        workers=4,
    )

    records = summary["records"]
    agg = summary["aggregate"]
    # 8 first attempts, 4 workers x 2 runs per candidate
    first = [r for r in records if r["rerun_of"] is None]
    assert len(first) == 8
    assert agg["first_attempt"]["PASS"] == 8, (
        "formal batch must pass fully; failures below:\n"
        + "\n".join(
            f"{r['run_id']} {r['status']} {r['failure_class']} "
            f"{r['failed_assertions']} {r['error'] or ''}"
            for r in first if r["status"] != "PASS"
        )
    )
    # unique run_ids and unique tenants (no shared identity across runs)
    run_ids = [r["run_id"] for r in first]
    assert len(set(run_ids)) == 8
    assert all(rid.startswith("t2run-") for rid in run_ids)
    tenants = [r["tenant_id"] for r in first]
    assert len(set(tenants)) == 8
    # per-candidate accounting
    assert agg["per_candidate"]["deepagents_langgraph"]["requested"] == 4
    assert agg["per_candidate"]["agno"]["requested"] == 4
    assert agg["per_candidate"]["deepagents_langgraph"]["first_pass"] == 4
    assert agg["per_candidate"]["agno"]["first_pass"] == 4
    # evidence dirs + SHA256 manifests exist for every run
    for r in first:
        run_dir = Path(r["evidence_dir"])
        assert run_dir.is_dir(), r["evidence_dir"]
        manifest_path = run_dir / "evidence_manifest.json"
        assert manifest_path.is_file()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["file_count"] >= 1
    # batch summary artifacts
    batch_root = Path(summary["evidence_root"])
    assert (batch_root / "batch_manifest.json").is_file()
    assert (batch_root / "batch_summary.md").is_file()

    # cross-run isolation: each effect row belongs to its own run's tenant
    conn = connect()
    try:
        with conn.cursor() as cur:
            for r in first:
                cur.execute(
                    "SELECT COUNT(*) FROM atlas_eval.effect_ledger"
                    " WHERE run_id=%s AND tenant_id=%s",
                    (r["run_id"], r["tenant_id"]),
                )
                assert cur.fetchone()[0] == 1, (r["run_id"], r["tenant_id"])
            # exactly one effect per run overall (no cross-tenant bleed)
            cur.execute(
                "SELECT COUNT(*) FROM atlas_eval.effect_ledger WHERE run_id=ANY(%s)",
                (run_ids,),
            )
            assert cur.fetchone()[0] == 8
    finally:
        conn.rollback()
        conn.close()
