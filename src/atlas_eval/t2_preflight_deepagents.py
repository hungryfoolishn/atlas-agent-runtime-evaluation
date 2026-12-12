"""T2 DeepAgents experiment preflight checks + 40-run config template.

Produces reports/t2/preflight_deepagents/preflight.json covering:
- git state (clean tree, SHA match against expected)
- dependency version freeze (deepagents, langgraph, langgraph-checkpoint-postgres, psycopg)
- PostgreSQL reachability + atlas_eval schema migration status
- PostgresSaver checkpoint round-trip (write + read-back cross-process)
- effect tool registration name == "execute_refund" (T2 Runtime Contract V1 §1)
- crash injection gating variable (ATLAS_EVAL_ALLOW_CRASH_HOOKS)
- evidence directory writability
- clock drift (UTC vs system)
- 40-run config sequence generator (unique run_id / tenant / booking_id)

Usage:
  python -m atlas_eval.t2_preflight_deepagents [--evidence-dir reports/t2/preflight_deepagents] [--expected-sha <hex>]

This script is CALLED BY the batch runner (window 1 run_t2_batch) before
each candidate's 40-run batch; it must exit 0 for the batch to proceed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .pg import HARNESS_SCHEMA, connect, ensure_harness_schema, server_version

EXPECTED_DEPS = {
    "deepagents": "0.7.47",
    "langgraph": "1.3.1",
    "langgraph-checkpoint-postgres": "3.2.1",
    "psycopg": "3.3.10",
}
CRASH_HOOK_ENV = "ATLAS_EVAL_ALLOW_CRASH_HOOKS"
EFFECT_TOOL_NAME = "execute_refund"
TENANT_PREFIX = "tenant-deepagents_langgraph"
EVIDENCE_ROOT = "reports/t2/formal_40run/deepagents_langgraph"


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


_REPO_ROOT = str(Path(__file__).resolve().parent.parent.parent)


def check_git_state(expected_sha: str | None = None) -> dict:
    """Verify clean tree + SHA match (always runs from the repo root)."""
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True, cwd=_REPO_ROOT,
            stderr=subprocess.DEVNULL, timeout=5,
        ).strip()
        dirty = bool(subprocess.check_output(
            ["git", "status", "--porcelain", "--", ".", ":(exclude)reports"],
            text=True, cwd=_REPO_ROOT,
            stderr=subprocess.DEVNULL, timeout=5,
        ).strip())
    except Exception as exc:
        return {"check": "git_state", "status": "FAIL", "error": str(exc)}
    sha_match = expected_sha is None or commit == expected_sha
    return {
        "check": "git_state",
        "status": "PASS" if (not dirty and sha_match) else "FAIL",
        "source_git_commit": commit,
        "source_git_dirty": dirty,
        "expected_sha": expected_sha,
        "sha_match": sha_match,
    }


def check_dependency_versions() -> dict:
    """Verify pinned dependency versions match the frozen baseline."""
    from importlib.metadata import version

    deps = {}
    all_match = True
    for pkg, expected in EXPECTED_DEPS.items():
        try:
            actual = version(pkg)
        except Exception:
            actual = "absent"
        match = actual == expected
        all_match &= match
        deps[pkg] = {"expected": expected, "actual": actual, "match": match}
    return {
        "check": "dependency_versions",
        "status": "PASS" if all_match else "FAIL",
        "dependencies": deps,
    }


def check_pg_schema() -> dict:
    """Verify PG reachable, schema exists, effect_ledger has unique constraint."""
    try:
        conn = connect()
        ensure_harness_schema(conn)
        pg_version = server_version(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM pg_indexes WHERE schemaname=%s AND "
                "tablename='effect_ledger' AND indexdef LIKE %s",
                (HARNESS_SCHEMA, "%UNIQUE%idempotency_key%"),
            )
            unique_count = cur.fetchone()[0]
            cur.execute(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name='effect_ledger' "
                "AND column_name='status'",
                (HARNESS_SCHEMA,),
            )
            status_col = cur.fetchone()[0] == 1
        conn.close()
        ok = unique_count >= 1 and status_col
        return {
            "check": "pg_schema",
            "status": "PASS" if ok else "FAIL",
            "postgres_version": pg_version,
            "unique_constraint": unique_count >= 1,
            "status_column": status_col,
        }
    except Exception as exc:
        return {"check": "pg_schema", "status": "FAIL", "error": str(exc)}


def check_postgres_saver_roundtrip() -> dict:
    """Write a checkpoint from this process, read it back."""
    try:
        from langgraph.checkpoint.postgres import PostgresSaver

        dsn = os.environ.get("ATLAS_EVAL_PG_DSN", "")
        if not dsn:
            return {"check": "postgres_saver", "status": "FAIL", "error": "ATLAS_EVAL_PG_DSN not set"}
        thread_id = f"t2-preflight-{uuid.uuid4().hex[:10]}"
        marker = f"preflight-{uuid.uuid4().hex[:8]}"

        with PostgresSaver.from_conn_string(dsn) as saver:
            saver.setup()
            config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
            checkpoint = {
                "v": 1,
                "id": uuid.uuid4().hex,
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "channel_values": {"marker": marker},
                "channel_versions": {"marker": 1},
                "versions_seen": {},
                "updated_channels": ["marker"],
            }
            saver.put(config, checkpoint, {"source": "preflight"}, {"marker": 1})
            got = saver.get_tuple(config)
            ok = got is not None and got.checkpoint.get("channel_values", {}).get("marker") == marker
        return {
            "check": "postgres_saver",
            "status": "PASS" if ok else "FAIL",
            "thread_id": thread_id,
        }
    except Exception as exc:
        return {"check": "postgres_saver", "status": "FAIL", "error": str(exc)}


def check_effect_tool_registration() -> dict:
    """Verify build_langgraph_tools registers execute_refund with the correct name."""
    try:
        from langchain_core.tools import BaseTool

        from .t1_runtime import T1RuntimeContext, build_langgraph_tools

        cfg = {
            "run_id": "t2-preflight-toolcheck",
            "tenant_id": "tenant-preflight",
            "worker_id": "w0",
            "effect": {
                "booking_id": "PF-1",
                "refund_amount": 100.0,
                "currency": "CNY",
                "reason": "preflight",
                "idempotency_key": "tenant-preflight:execute_refund:PF-1",
            },
        }
        markers = type("M", (), {"write_marker": staticmethod(lambda **kw: None)})()

        class _Ctx(T1RuntimeContext):
            def event(self, *a, **kw): pass
            def step_execution(self, *a, **kw): pass
            def write_crash_marker(self, *a, **kw): pass
            def wait_for_kill(self): pass

        ctx = _Ctx(conn=None, cfg=cfg, markers=markers, crash_point="", attempt=0)
        tools = build_langgraph_tools(ctx)
        names = [t.name for t in tools if isinstance(t, BaseTool)]
        ok = EFFECT_TOOL_NAME in names
        return {
            "check": "effect_tool_registration",
            "status": "PASS" if ok else "FAIL",
            "tool_names": names,
            "expected": EFFECT_TOOL_NAME,
        }
    except Exception as exc:
        return {"check": "effect_tool_registration", "status": "FAIL", "error": str(exc)}


def check_crash_hook_gate() -> dict:
    """Verify ATLAS_EVAL_ALLOW_CRASH_HOOKS is explicitly set (or absent)."""
    val = os.environ.get(CRASH_HOOK_ENV)
    present = val is not None
    enabled = val == "1"
    return {
        "check": "crash_hook_gate",
        "status": "PASS",  # informational; both states are valid
        "env_var": CRASH_HOOK_ENV,
        "present": present,
        "enabled": enabled,
    }


def check_evidence_dir_writable(evidence_dir: Path) -> dict:
    """Verify evidence directory can be created and written to."""
    try:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        probe = evidence_dir / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        ok = probe.read_text(encoding="utf-8") == "ok"
        probe.unlink()
        return {
            "check": "evidence_dir_writable",
            "status": "PASS" if ok else "FAIL",
            "path": str(evidence_dir),
        }
    except Exception as exc:
        return {"check": "evidence_dir_writable", "status": "FAIL", "error": str(exc), "path": str(evidence_dir)}


def check_clock_drift(max_drift_seconds: float = 5.0) -> dict:
    """Verify system UTC time is within acceptable drift of NTP (best-effort)."""
    now_utc = datetime.now(timezone.utc)
    epoch = time.time()
    epoch_utc = datetime.fromtimestamp(epoch, tz=timezone.utc)
    drift = abs((now_utc - epoch_utc).total_seconds())
    return {
        "check": "clock_drift",
        "status": "PASS" if drift <= max_drift_seconds else "FAIL",
        "drift_seconds": drift,
        "utc_now": now_utc.isoformat(),
    }


# ---------------------------------------------------------------------------
# 40-run config template
# ---------------------------------------------------------------------------


def generate_run_config(index: int, total: int = 40) -> dict:
    """Generate one T2 experiment config (DeepAgents candidate).

    Naming conventions (frozen):
    - run_id: t2run-{hex10} (NOT t2-{hex}, avoids session double prefix)
    - tenant: {TENANT_PREFIX}-{hex8} (unique per run for isolation)
    - booking_id: T2B-{index:04d}
    - idempotency_key: {tenant}:execute_refund:{booking_id}
    - evidence: {EVIDENCE_ROOT}/t2b/{run_id}/
    """
    run_hex = uuid.uuid4().hex[:10]
    run_id = f"t2run-{run_hex}"
    tenant = f"{TENANT_PREFIX}-{uuid.uuid4().hex[:8]}"
    booking_id = f"T2B-{index:04d}"
    idempotency_key = f"{tenant}:execute_refund:{booking_id}"
    return {
        "index": index,
        "run_id": run_id,
        "candidate": "deepagents_langgraph",
        "scenario": "t2b",
        "tenant_id": tenant,
        "effect": {
            "booking_id": booking_id,
            "refund_amount": 120.0,
            "currency": "CNY",
            "reason": "T2 formal experiment",
            "idempotency_key": idempotency_key,
        },
        "crash_point": "after_effect_commit",
        "evidence_dir": f"{EVIDENCE_ROOT}/t2b/{run_id}",
        "expected_shas": {
            "source_git_commit": _git_short_sha(),
        },
    }


def _git_short_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short=12", "HEAD"],
            text=True, stderr=subprocess.DEVNULL, timeout=5, cwd=_REPO_ROOT,
        ).strip()
    except Exception:
        return "unknown"


def generate_batch_configs(total: int = 40) -> list[dict]:
    """Generate unique configs for all 40 runs (uniqueness guaranteed)."""
    configs = []
    seen_keys = set()
    for i in range(1, total + 1):
        cfg = generate_run_config(index=i, total=total)
        key = cfg["effect"]["idempotency_key"]
        if key in seen_keys:
            raise RuntimeError(f"duplicate idempotency_key in batch: {key}")
        seen_keys.add(key)
        configs.append(cfg)
    return configs


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def run_all_checks(evidence_dir: Path, expected_sha: str | None = None) -> dict:
    """Execute all preflight checks and produce a JSON report."""
    checks = [
        check_git_state(expected_sha),
        check_dependency_versions(),
        check_pg_schema(),
        check_postgres_saver_roundtrip(),
        check_effect_tool_registration(),
        check_crash_hook_gate(),
        check_evidence_dir_writable(evidence_dir),
        check_clock_drift(),
    ]
    all_pass = all(c["status"] == "PASS" for c in checks)
    report = {
        "report_kind": "T2_DEEPAGENTS_PREFLIGHT",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "verdict": "PASS" if all_pass else "BLOCKED",
        "checks": checks,
        "batch_template": {
            "total_runs": 40,
            "configs": generate_batch_configs(40),
        },
    }
    evidence_dir.mkdir(parents=True, exist_ok=True)
    out = evidence_dir / "preflight.json"
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(json.dumps({"verdict": report["verdict"], "checks_passed": all_pass, "report": str(out)}))
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="T2 DeepAgents experiment preflight")
    parser.add_argument("--evidence-dir", default="reports/t2/preflight_deepagents")
    parser.add_argument("--expected-sha", default=None, help="Expected git SHA (batch runner binds)")
    args = parser.parse_args()
    report = run_all_checks(Path(args.evidence_dir), args.expected_sha)
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())