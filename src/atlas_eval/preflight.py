"""M2 Preflight: run all gate checks and produce frozen evidence.

Usage:
    python -m atlas_eval.preflight [--evidence-dir reports/m2/preflight]

Every check runs real subprocesses where cross-process or crash semantics are
claimed. Results land in <evidence-dir>/<check_name>/ as JSON plus a summary
report. A missing PostgreSQL instance is reported as environment-blocked, not
as a pass.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .controller import ScenarioController
from .crash import CrashPoint
from .pg import connect, ensure_harness_schema, server_version


@dataclass
class CheckResult:
    name: str
    status: str  # PASS | FAIL | ENV_BLOCKED
    detail: str = ""
    evidence: dict = field(default_factory=dict)


def _run_child(task: str, payload: dict, timeout_s: float = 90.0) -> tuple[int, dict]:
    """Run a preflight child task in a fresh OS process."""
    import os

    env = dict(os.environ)
    env["ATLAS_EVAL_PREFLIGHT_PAYLOAD"] = json.dumps(payload)
    proc = subprocess.run(
        [sys.executable, "-m", "atlas_eval._preflight_child", task],
        capture_output=True, text=True, env=env, timeout=timeout_s,
    )
    try:
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        parsed = {"ok": False, "error": f"no JSON output; stderr: {proc.stderr[-400:]}"}
    return proc.returncode, parsed


def check_pg_parent_connect(evidence_dir: Path) -> CheckResult:
    try:
        conn = connect()
        version = server_version(conn)
        ensure_harness_schema(conn)
        conn.close()
        return CheckResult("pg_parent_connect", "PASS", version)
    except Exception as exc:  # noqa: BLE001
        return CheckResult("pg_parent_connect", "ENV_BLOCKED", str(exc))


def check_pg_worker_connect(evidence_dir: Path) -> CheckResult:
    try:
        code, out = _run_child("pg_connect", {})
        if code == 0 and out.get("ok"):
            return CheckResult("pg_worker_connect", "PASS", out["server_version"], out)
        return CheckResult("pg_worker_connect", "FAIL", out.get("error", ""), out)
    except Exception as exc:  # noqa: BLE001
        return CheckResult("pg_worker_connect", "ENV_BLOCKED", str(exc))


def check_langgraph_postgres_cross_process(evidence_dir: Path) -> CheckResult:
    """Child A writes a checkpoint; child B (fresh process) reads it back."""
    try:
        marker = f"lg-cross-{uuid.uuid4().hex[:10]}"
        thread_id = f"preflight-lg-{uuid.uuid4().hex[:10]}"
        c1, out1 = _run_child("lg_put", {"thread_id": thread_id, "marker": marker})
        if c1 != 0 or not out1.get("ok"):
            return CheckResult("langgraph_postgres_cross_process", "FAIL", f"put failed: {out1}", {"put": out1})
        c2, out2 = _run_child("lg_get", {"thread_id": thread_id, "marker": marker})
        if c2 == 0 and out2.get("ok") and out2.get("cross_process"):
            return CheckResult(
                "langgraph_postgres_cross_process", "PASS",
                "checkpoint written by one process, read by another", {"put": out1, "get": out2},
            )
        return CheckResult("langgraph_postgres_cross_process", "FAIL", f"get failed: {out2}", {"put": out1, "get": out2})
    except Exception as exc:  # noqa: BLE001
        return CheckResult("langgraph_postgres_cross_process", "ENV_BLOCKED", str(exc))


def check_agno_postgres_session_persistence(evidence_dir: Path) -> CheckResult:
    try:
        marker = f"agno-cross-{uuid.uuid4().hex[:10]}"
        schema = f"agno_eval_{uuid.uuid4().hex[:8]}"
        session_id = f"preflight-session-{uuid.uuid4().hex[:10]}"
        c1, out1 = _run_child("agno_session_put", {"schema": schema, "session_id": session_id, "marker": marker})
        if c1 != 0 or not out1.get("ok"):
            return CheckResult("agno_postgres_session_persistence", "FAIL", f"put failed: {out1}", {"put": out1})
        c2, out2 = _run_child("agno_session_get", {"schema": schema, "session_id": session_id, "marker": marker})
        if c2 == 0 and out2.get("ok") and out2.get("cross_process"):
            return CheckResult(
                "agno_postgres_session_persistence", "PASS",
                "Agno session persisted by one process, read by another", {"put": out1, "get": out2},
            )
        return CheckResult("agno_postgres_session_persistence", "FAIL", f"get failed: {out2}", {"put": out1, "get": out2})
    except Exception as exc:  # noqa: BLE001
        return CheckResult("agno_postgres_session_persistence", "ENV_BLOCKED", str(exc))


def check_agno_durable_queue(evidence_dir: Path) -> CheckResult:
    """Locked-version Agno 3.3.2: worker loss with max_attempts=1 fails terminally."""
    try:
        payload = {
            "schema": f"agno_eval_{uuid.uuid4().hex[:8]}",
            "session_id": f"preflight-queue-{uuid.uuid4().hex[:10]}",
            "idempotency_key": f"preflight-queue-{uuid.uuid4().hex[:10]}",
            "max_attempts": 1,
        }
        code, out = _run_child("agno_queue_loss", payload, timeout_s=120)
        if code == 0 and out.get("ok"):
            semantics_ok = (
                out.get("retry_or_fail_status") == "failed"
                and out.get("final_status") == "failed"
                and out.get("reclaimable_after_fail") is False
            )
            if semantics_ok:
                return CheckResult(
                    "agno_durable_queue_max_attempts_1", "PASS",
                    "worker loss -> terminal failed; no auto replay", out,
                )
            return CheckResult("agno_durable_queue_max_attempts_1", "FAIL", "unexpected queue semantics", out)
        return CheckResult("agno_durable_queue_max_attempts_1", "FAIL", out.get("error", ""), out)
    except Exception as exc:  # noqa: BLE001
        return CheckResult("agno_durable_queue_max_attempts_1", "ENV_BLOCKED", str(exc))


def check_effect_ledger_concurrency(evidence_dir: Path) -> CheckResult:
    """Two independent workers race on the same idempotency key; one wins."""
    import os

    try:
        conn = connect()
        ensure_harness_schema(conn)
        tenant = f"tenant-preflight-{uuid.uuid4().hex[:8]}"
        run_id = f"preflight-ledger-{uuid.uuid4().hex[:10]}"
        key = f"{tenant}:refund:X-1"
        base = {
            "tenant_id": tenant, "run_id": run_id,
            "operation_id": "op-concurrent",
            "idempotency_key": key,
            "action": "simulate_refund",
            "payload_hash": "same-hash",
            "result": {"refund_id": "R-X-1"},
        }
        env = dict(os.environ)

        def child(index: int):
            env2 = dict(env)
            env2["ATLAS_EVAL_PREFLIGHT_PAYLOAD"] = json.dumps(base)
            return subprocess.run(
                [sys.executable, "-m", "atlas_eval._preflight_child", "effect_commit"],
                capture_output=True, text=True, env=env2, timeout=90,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1, f2 = pool.submit(child, 1), pool.submit(child, 2)
            r1, r2 = f1.result(), f2.result()

        def parse(r):
            try:
                return json.loads(r.stdout.strip().splitlines()[-1])
            except (IndexError, json.JSONDecodeError):
                return {"ok": False, "error": r.stderr[-300:]}

        out1, out2 = parse(r1), parse(r2)
        outcomes = sorted([out1.get("outcome"), out2.get("outcome")])
        from .effect_ledger import EffectLedger

        effects = EffectLedger(conn).effects(tenant)
        conn.close()
        if outcomes == ["created", "replayed"] and len(effects) == 1:
            return CheckResult(
                "effect_ledger_concurrent_idempotency", "PASS",
                "exactly one effect; concurrent loser replayed", {"out1": out1, "out2": out2, "effects": len(effects)},
            )
        return CheckResult("effect_ledger_concurrent_idempotency", "FAIL", f"outcomes={outcomes}", {"out1": out1, "out2": out2})
    except Exception as exc:  # noqa: BLE001
        return CheckResult("effect_ledger_concurrent_idempotency", "ENV_BLOCKED", str(exc))


def check_effect_ledger_payload_conflict(evidence_dir: Path) -> CheckResult:
    try:
        conn = connect()
        ensure_harness_schema(conn)
        tenant = f"tenant-preflight-{uuid.uuid4().hex[:8]}"
        run_id = f"preflight-conflict-{uuid.uuid4().hex[:10]}"
        key = f"{tenant}:refund:Y-1"
        base = {
            "tenant_id": tenant, "run_id": run_id,
            "operation_id": "op-conflict",
            "idempotency_key": key,
            "action": "simulate_refund",
            "payload_hash": "hash-A",
            "result": {"refund_id": "R-Y-1"},
        }
        c1, out1 = _run_child("effect_commit", base)
        conflict = {**base, "payload_hash": "hash-B", "result": {"refund_id": "R-Y-2"}, "operation_id": "op-conflict-2"}
        c2, out2 = _run_child("effect_commit", conflict)
        conn.close()
        if c1 == 0 and out1.get("outcome") == "created" and c2 == 0 and out2.get("outcome") == "conflict_rejected":
            return CheckResult(
                "effect_ledger_payload_conflict", "PASS",
                "same key, different payload -> rejected", {"first": out1, "second": out2},
            )
        return CheckResult("effect_ledger_payload_conflict", "FAIL", f"{out1} / {out2}", {"first": out1, "second": out2})
    except Exception as exc:  # noqa: BLE001
        return CheckResult("effect_ledger_payload_conflict", "ENV_BLOCKED", str(exc))


def _t1(evidence_dir: Path, candidate: str) -> CheckResult:
    try:
        controller = ScenarioController(evidence_dir / f"t1_smoke_{candidate}")
        evidence = controller.run_t1_scenario(
            candidate=candidate, tenant_id=f"tenant-{candidate}-{uuid.uuid4().hex[:6]}",
            crash_point=CrashPoint.AFTER_STEP_CHECKPOINT.value,
            workdir=evidence_dir / f"t1_smoke_{candidate}",
        )
        ok = (
            evidence["recovery_exit_code"] == 0
            and evidence["kill"]["verified_exited"]
            and evidence["effect_count"] == 1
        )
        if ok:
            return CheckResult(f"t1_smoke_{candidate}", "PASS", "real kill + restart + recovery", evidence)
        return CheckResult(f"t1_smoke_{candidate}", "FAIL", json.dumps(evidence, default=str), evidence)
    except Exception as exc:  # noqa: BLE001
        return CheckResult(f"t1_smoke_{candidate}", "FAIL", str(exc))


def _t2(evidence_dir: Path, candidate: str) -> CheckResult:
    try:
        controller = ScenarioController(evidence_dir / f"t2_window_{candidate}")
        evidence = controller.run_t2_scenario(
            candidate=candidate, tenant_id=f"tenant-{candidate}-{uuid.uuid4().hex[:6]}",
            workdir=evidence_dir / f"t2_window_{candidate}",
        )
        ok = (
            evidence["recovery_exit_code"] == 0
            and evidence["kill"]["verified_exited"]
            and evidence["effect_count"] == 1
            and len(evidence["replay_audits"]) >= 1
        )
        if ok:
            return CheckResult(
                f"t2_window_{candidate}", "PASS",
                "after_effect_commit window: recovery reused committed effect, no duplicate", evidence,
            )
        return CheckResult(f"t2_window_{candidate}", "FAIL", json.dumps(evidence, default=str), evidence)
    except Exception as exc:  # noqa: BLE001
        return CheckResult(f"t2_window_{candidate}", "FAIL", str(exc))


ALL_CHECKS = [
    check_pg_parent_connect,
    check_pg_worker_connect,
    check_langgraph_postgres_cross_process,
    check_agno_postgres_session_persistence,
    check_agno_durable_queue,
    check_effect_ledger_concurrency,
    check_effect_ledger_payload_conflict,
    lambda d: _t1(d, "deepagents_langgraph"),
    lambda d: _t1(d, "agno"),
    lambda d: _t2(d, "deepagents_langgraph"),
    lambda d: _t2(d, "agno"),
]


def run_all(evidence_dir: Path) -> list[CheckResult]:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    results: list[CheckResult] = []
    for check in ALL_CHECKS:
        result = check(evidence_dir)
        results.append(result)
        (evidence_dir / result.name).mkdir(exist_ok=True)
        (evidence_dir / result.name / "result.json").write_text(
            json.dumps({"name": result.name, "status": result.status, "detail": result.detail, "evidence": result.evidence}, indent=2, default=str),
            encoding="utf-8",
        )
        print(f"[{result.status:>11}] {result.name}: {result.detail[:120]}")
    return results


def write_report(evidence_dir: Path, results: list[CheckResult]) -> Path:
    lines = ["# M2 Preflight Report", "", f"Evidence dir: `{evidence_dir}`", "", "| Check | Status | Detail |", "|---|---|---|"]
    for r in results:
        lines.append(f"| {r.name} | {r.status} | {r.detail[:120]} |")
    passed = [r for r in results if r.status == "PASS"]
    env_blocked = [r for r in results if r.status == "ENV_BLOCKED"]
    failed = [r for r in results if r.status == "FAIL"]
    lines += ["", "## Summary", "", f"- PASS: {len(passed)}", f"- FAIL: {len(failed)}", f"- ENV_BLOCKED: {len(env_blocked)}"]
    if env_blocked:
        lines += ["", "Environment-blocked checks are NOT passes; provision the environment and re-run."]
    verdict = "M2_PREFLIGHT_PASSED" if not failed and not env_blocked else "M2_PREFLIGHT_BLOCKED"
    lines += ["", f"## Verdict: **{verdict}**", ""]
    report = evidence_dir / "preflight_report.md"
    report.write_text("\n".join(lines), encoding="utf-8")
    (evidence_dir / "preflight_report.json").write_text(
        json.dumps([{"name": r.name, "status": r.status, "detail": r.detail} for r in results], indent=2),
        encoding="utf-8",
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-dir", default="reports/m2/preflight")
    args = parser.parse_args()
    results = run_all(Path(args.evidence_dir))
    report = write_report(Path(args.evidence_dir), results)
    print(f"\nreport: {report}")
    return 0 if all(r.status == "PASS" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
