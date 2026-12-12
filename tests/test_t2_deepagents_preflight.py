"""T2 DeepAgents preflight script tests.

Tests the preflight checks individually and the batch config generator.
PG-dependent tests skip without ATLAS_EVAL_PG_DSN; non-PG tests always run.
"""

import json
import os
import uuid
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


# ---------------------------------------------------------------------------
# Non-PG tests
# ---------------------------------------------------------------------------


class TestGitState:
    def test_clean_tree_passes(self):
        from atlas_eval.t2_preflight_deepagents import check_git_state

        result = check_git_state()
        assert result["status"] == "PASS"
        assert result["source_git_dirty"] is False
        assert len(result["source_git_commit"]) == 40

    def test_sha_match(self):
        from atlas_eval.t2_preflight_deepagents import check_git_state

        actual = subprocess_check_sha()
        result = check_git_state(expected_sha=actual)
        assert result["sha_match"] is True
        assert result["status"] == "PASS"

    def test_sha_mismatch(self):
        from atlas_eval.t2_preflight_deepagents import check_git_state

        result = check_git_state(expected_sha="0000000000000000000000000000000000000000")
        assert result["sha_match"] is False
        assert result["status"] == "FAIL"


def subprocess_check_sha() -> str:
    import subprocess

    return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()


class TestDependencyVersions:
    def test_versions_present(self):
        from atlas_eval.t2_preflight_deepagents import check_dependency_versions

        result = check_dependency_versions()
        assert result["status"] in ("PASS", "FAIL")  # depends on installed versions
        assert "deepagents" in result["dependencies"]
        assert "langgraph" in result["dependencies"]


class TestCrashHookGate:
    def test_gate_absent_is_informational_pass(self):
        from atlas_eval.t2_preflight_deepagents import check_crash_hook_gate

        env = {k: v for k, v in os.environ.items() if k != "ATLAS_EVAL_ALLOW_CRASH_HOOKS"}
        with patch_dict(env):
            result = check_crash_hook_gate()
            assert result["status"] == "PASS"
            assert result["present"] is False

    def test_gate_enabled(self):
        from atlas_eval.t2_preflight_deepagents import check_crash_hook_gate

        with patch_dict({"ATLAS_EVAL_ALLOW_CRASH_HOOKS": "1"}):
            result = check_crash_hook_gate()
            assert result["enabled"] is True


def patch_dict(new, clear=False):
    from unittest.mock import patch

    return patch.dict(os.environ, new, clear=clear)


class TestEvidenceDir:
    def test_writable(self, tmp_path):
        from atlas_eval.t2_preflight_deepagents import check_evidence_dir_writable

        result = check_evidence_dir_writable(tmp_path / "evidence")
        assert result["status"] == "PASS"

    def test_unwritable(self, tmp_path):
        from atlas_eval.t2_preflight_deepagents import check_evidence_dir_writable

        # Platform-independent unwritable target: an existing FILE used as a
        # directory (mkdir raises FileExistsError on every OS).
        not_a_dir = tmp_path / "not_a_dir"
        not_a_dir.write_text("x", encoding="utf-8")
        result = check_evidence_dir_writable(not_a_dir)
        assert result["status"] == "FAIL"


class TestClockDrift:
    def test_drift_within_bounds(self):
        from atlas_eval.t2_preflight_deepagents import check_clock_drift

        result = check_clock_drift()
        assert result["status"] == "PASS"
        assert result["drift_seconds"] < 5.0


class TestBatchConfigGenerator:
    def test_40_configs_unique(self):
        from atlas_eval.t2_preflight_deepagents import generate_batch_configs

        configs = generate_batch_configs(40)
        assert len(configs) == 40
        keys = [c["effect"]["idempotency_key"] for c in configs]
        assert len(set(keys)) == 40  # all unique
        run_ids = [c["run_id"] for c in configs]
        assert len(set(run_ids)) == 40
        tenants = [c["tenant_id"] for c in configs]
        assert len(set(tenants)) == 40

    def test_config_structure(self):
        from atlas_eval.t2_preflight_deepagents import generate_batch_configs

        configs = generate_batch_configs(1)
        cfg = configs[0]
        assert cfg["candidate"] == "deepagents_langgraph"
        assert cfg["scenario"] == "t2b"
        assert cfg["crash_point"] == "after_effect_commit"
        assert cfg["run_id"].startswith("t2run-")
        assert cfg["tenant_id"].startswith("tenant-deepagents_langgraph-")
        effect = cfg["effect"]
        assert set(effect.keys()) == {
            "booking_id", "refund_amount", "currency", "reason", "idempotency_key",
        }
        assert effect["idempotency_key"] == (
            f"{cfg['tenant_id']}:execute_refund:{effect['booking_id']}"
        )

    def test_config_template_json_serializable(self):
        from atlas_eval.t2_preflight_deepagents import generate_batch_configs

        configs = generate_batch_configs(40)
        serialized = json.dumps(configs, indent=2)
        parsed = json.loads(serialized)
        assert len(parsed) == 40


# ---------------------------------------------------------------------------
# PG-dependent tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable",
)
class TestPgSchema:
    def test_schema_and_constraint(self):
        from atlas_eval.t2_preflight_deepagents import check_pg_schema

        result = check_pg_schema()
        assert result["status"] == "PASS"
        assert result["unique_constraint"] is True
        assert result["status_column"] is True


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable",
)
class TestPostgresSaver:
    def test_roundtrip(self):
        from atlas_eval.t2_preflight_deepagents import check_postgres_saver_roundtrip

        result = check_postgres_saver_roundtrip()
        assert result["status"] == "PASS"
        assert "thread_id" in result


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable",
)
class TestEffectToolRegistration:
    def test_execute_refund_registered(self):
        from atlas_eval.t2_preflight_deepagents import check_effect_tool_registration

        result = check_effect_tool_registration()
        assert result["status"] == "PASS", result
        assert "execute_refund" in result["tool_names"]
        assert "execute_refund_tool" not in result["tool_names"]


@pytest.mark.skipif(
    not _pg_available(),
    reason="ATLAS_EVAL_PG_DSN not reachable",
)
class TestFullPreflight:
    def test_run_all_checks(self, tmp_path):
        from atlas_eval.t2_preflight_deepagents import run_all_checks

        report = run_all_checks(tmp_path / "preflight_out")
        assert report["verdict"] in ("PASS", "BLOCKED")
        assert len(report["checks"]) == 8
        assert len(report["batch_template"]["configs"]) == 40
        out_file = tmp_path / "preflight_out" / "preflight.json"
        assert out_file.exists()
        data = json.loads(out_file.read_text(encoding="utf-8"))
        assert data["verdict"] == report["verdict"]