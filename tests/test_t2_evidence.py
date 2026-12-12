"""T2 evidence tool tests (Window 4).

Pure tests always run. PG tests verify against the REAL committed
single-formal run evidence (reports/t2/single_formal/...) and the live test
database; they require ATLAS_EVAL_PG_DSN and SKIP otherwise.
"""

import json
import os
from pathlib import Path

import pytest

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")

# Real committed formal-run evidence (merged from the master gate report).
FORMAL_EVIDENCE = {
    "deepagents_langgraph": Path(
        "reports/t2/single_formal/runtime_integration/deepagents_langgraph/t2b"
    ),
    "agno": Path("reports/t2/single_formal/runtime_integration/agno/t2b"),
}


def _formal_run_dirs(*, db_backed: bool = False):
    """Committed single-formal evidence dirs; with db_backed=True only those
    whose run_id still exists in the live test database (older runs may have
    been cleaned from the shared DB -- their on-disk evidence remains
    verifiable via the SHA256 manifest)."""
    out = {}
    run_ids = set()
    if db_backed and _pg_available():
        from atlas_eval.pg import HARNESS_SCHEMA, connect

        conn = connect()
        with conn.cursor() as cur:
            cur.execute(f"SELECT run_id FROM {HARNESS_SCHEMA}.runs WHERE run_id LIKE 't2run-%'")
            run_ids = {r[0] for r in cur.fetchall()}
        conn.close()
    for cand, base in FORMAL_EVIDENCE.items():
        if base.is_dir():
            for run_dir in base.iterdir():
                if not (run_dir / "result.json").is_file():
                    continue
                run_id = json.loads(
                    (run_dir / "result.json").read_text(encoding="utf-8")
                )["run_id"]
                if db_backed and run_id not in run_ids:
                    continue
                out[cand] = run_dir
    return out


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
# Manifest: generate / verify / tamper detection
# ---------------------------------------------------------------------------


def test_evidence_manifest_roundtrip(tmp_path):
    from atlas_eval.t2_evidence import generate_evidence_manifest, verify_evidence_manifest

    (tmp_path / "sub").mkdir()
    (tmp_path / "a.json").write_text('{"k": 1}', encoding="utf-8")
    (tmp_path / "sub" / "b.log").write_text("line1\nline2\n", encoding="utf-8")
    manifest = generate_evidence_manifest(tmp_path)
    assert manifest["file_count"] == 2
    assert manifest["algorithm"] == "sha256"
    assert manifest["files"]["a.json"]["sha256"] == manifest["files"]["a.json"]["sha256"]
    assert manifest["total_bytes"] > 0

    result = verify_evidence_manifest(tmp_path, manifest)
    assert result["pass"] is True
    assert result["verified_count"] == 2
    assert result["missing"] == [] and result["hash_mismatches"] == []
    assert result["unexpected_files"] == []


def test_evidence_manifest_detects_tampering(tmp_path):
    from atlas_eval.t2_evidence import generate_evidence_manifest, verify_evidence_manifest

    (tmp_path / "a.json").write_text('{"k": 1}', encoding="utf-8")
    manifest = generate_evidence_manifest(tmp_path)
    # Tamper: content changed.
    (tmp_path / "a.json").write_text('{"k": 2}', encoding="utf-8")
    result = verify_evidence_manifest(tmp_path, manifest)
    assert result["pass"] is False
    assert len(result["hash_mismatches"]) == 1
    # Tamper: file deleted.
    (tmp_path / "a.json").unlink()
    result = verify_evidence_manifest(tmp_path, manifest)
    assert result["pass"] is False and result["missing"] == ["a.json"]
    # Tamper: unexpected extra file.
    (tmp_path / "injected.txt").write_text("x", encoding="utf-8")
    result = verify_evidence_manifest(tmp_path, manifest)
    assert result["pass"] is False
    assert result["unexpected_files"] == ["injected.txt"]


def test_evidence_manifest_written_to_explicit_path(tmp_path):
    from atlas_eval.t2_evidence import generate_evidence_manifest, verify_evidence_manifest

    evidence = tmp_path / "run"
    evidence.mkdir()
    (evidence / "result.json").write_text("{}", encoding="utf-8")
    manifest_path = tmp_path / "elsewhere" / "evidence_manifest.json"
    manifest = generate_evidence_manifest(evidence, manifest_path=manifest_path)
    assert manifest_path.is_file()
    loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert verify_evidence_manifest(evidence, loaded)["pass"] is True


def test_evidence_manifest_missing_dir(tmp_path):
    import pytest as _pytest

    from atlas_eval.t2_evidence import generate_evidence_manifest

    with _pytest.raises(FileNotFoundError):
        generate_evidence_manifest(tmp_path / "nope")


# ---------------------------------------------------------------------------
# Failure classifier
# ---------------------------------------------------------------------------


def test_classify_failure_categories():
    from atlas_eval.t2_evidence import classify_failure

    ok = {k: True for k in (
        "marker_observed", "kill_verified", "effect_result_absent_before_recovery",
        "effect_count_is_one", "simulated_effects_is_one", "payload_hash_binding",
        "result_digest_binding", "tool_args_consistent",
        "effect_action_is_execute_refund", "run_completed",
        "recovery_count_is_one", "tool_completion_replay",
        "effect_result_present_after_recovery",
    )}
    assert classify_failure(ok)["category"] == "UNKNOWN"  # nothing failed

    # Marker observed + kill verified, but the effect leaked into state early.
    miss = dict(ok, effect_result_absent_before_recovery=False)
    assert classify_failure(miss)["category"] == "CRASH_WINDOW_MISS"

    # Two effect rows.
    dup = dict(ok, effect_count_is_one=False)
    assert classify_failure(dup)["category"] == "DUPLICATE_EFFECT"
    dup2 = dict(ok, simulated_effects_is_one=False)
    assert classify_failure(dup2)["category"] == "DUPLICATE_EFFECT"

    # Hash binding bypassed.
    bind = dict(ok, payload_hash_binding=False)
    assert classify_failure(bind)["category"] == "PAYLOAD_BINDING_BYPASS"
    bind2 = dict(ok, result_digest_binding=False)
    assert classify_failure(bind2)["category"] == "PAYLOAD_BINDING_BYPASS"
    bind3 = dict(ok, tool_args_consistent=False)
    assert classify_failure(bind3)["category"] == "PAYLOAD_BINDING_BYPASS"

    # Recovery never completed.
    rec = dict(ok, run_completed=False)
    assert classify_failure(rec)["category"] == "RECOVERY_FAILURE"
    rec2 = dict(ok, tool_completion_replay=False)
    assert classify_failure(rec2)["category"] == "RECOVERY_FAILURE"

    # Recovery ran but the framework state lost the result.
    state = dict(ok, effect_result_present_after_recovery=False)
    assert classify_failure(state)["category"] == "STATE_PERSISTENCE_FAILURE"

    # Worker never reached the window (no marker, no kill).
    invalid = {k: False for k in ok}
    assert classify_failure(invalid)["category"] == "EXPERIMENT_INVALID"

    # Infra failure via worker logs.
    infra = dict(ok, run_completed=False, marker_observed=False, kill_verified=False)
    assert classify_failure(
        infra, worker_logs=["psycopg OperationalError: could not connect"]
    )["category"] == "INFRASTRUCTURE_FAILURE"

    # Authorization failure via logs (takes precedence over infra).
    auth = dict(ok, run_completed=False)
    assert classify_failure(
        auth, worker_logs=["PermissionError: tenant_scope_denied"]
    )["category"] == "AUTHORIZATION_FAILURE"


def test_classify_failure_reports_failed_assertions():
    from atlas_eval.t2_evidence import classify_failure

    out = classify_failure({"payload_hash_binding": False, "run_completed": False})
    assert out["failed_assertions"] == ["payload_hash_binding", "run_completed"]
    assert out["category"] in out["categories"]


# ---------------------------------------------------------------------------
# Real committed evidence + live DB (PG required)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not _pg_available() or not _formal_run_dirs(),
    reason="requires ATLAS_EVAL_PG_DSN and the committed single-formal evidence",
)
@pytest.mark.parametrize("candidate", ["deepagents_langgraph", "agno"])
def test_manifest_verifies_committed_formal_evidence(candidate):
    from atlas_eval.t2_evidence import generate_evidence_manifest, verify_evidence_manifest

    run_dir = _formal_run_dirs()[candidate]
    manifest = generate_evidence_manifest(run_dir)
    assert manifest["file_count"] >= 10
    result = verify_evidence_manifest(run_dir, manifest)
    assert result["pass"] is True, result


@pytest.mark.skipif(
    not _pg_available() or not _formal_run_dirs(db_backed=True),
    reason="requires ATLAS_EVAL_PG_DSN and a DB-backed committed single-formal run",
)
@pytest.mark.parametrize("candidate", ["deepagents_langgraph", "agno"])
def test_db_consistency_for_real_formal_runs(candidate):
    from atlas_eval.t2_evidence import verify_db_consistency

    dirs = _formal_run_dirs(db_backed=True)
    if candidate not in dirs:
        pytest.skip(f"{candidate}: no DB-backed committed single-formal run in the live test DB")
    run_dir = dirs[candidate]
    run_id = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))["run_id"]
    out = verify_db_consistency(run_id)
    assert out["pass"] is True, [
        c for c in out["checks"] if not c["pass"]
    ]


@pytest.mark.skipif(
    not _pg_available() or not _formal_run_dirs(db_backed=True),
    reason="requires ATLAS_EVAL_PG_DSN and a DB-backed committed single-formal run",
)
@pytest.mark.parametrize("candidate", ["deepagents_langgraph", "agno"])
def test_audit_checklist_passes_for_real_formal_runs(candidate):
    from atlas_eval.t2_evidence import audit_checklist

    dirs = _formal_run_dirs(db_backed=True)
    if candidate not in dirs:
        pytest.skip(f"{candidate}: no DB-backed committed single-formal run in the live test DB")
    run_dir = dirs[candidate]
    run_id = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))["run_id"]
    out = audit_checklist(run_id, evidence_dir=run_dir)
    assert out["pass"] is True, [
        i for i in out["items"] if not i["pass"]
    ]
    assert len(out["items"]) == 12


@pytest.mark.skipif(not _pg_available(), reason="requires ATLAS_EVAL_PG_DSN")
def test_db_consistency_flags_unknown_run():
    from atlas_eval.t2_evidence import verify_db_consistency

    out = verify_db_consistency("t2run-does-not-exist")
    assert out["pass"] is False
    assert any(c["check"] == "run_row_exists" and not c["pass"] for c in out["checks"])
