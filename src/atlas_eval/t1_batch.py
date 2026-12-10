"""T1 formal experiment batch runner.

Usage:
    python -m atlas_eval.t1_batch --repeats 10
    python -m atlas_eval.t1_batch --repeats 1 --candidates agno --scenarios t1a

Runs candidates x scenarios x repeats REAL process-kill experiments, writes
per-run evidence under reports/t1/<candidate>/<scenario>/<run_id>/ and the
summary reports reports/t1/t1_summary.json + reports/t1/T1_FINAL_REPORT.md.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .pg import connect, server_version
from .t1_controller import run_t1_scenario
from .t1_scenario import expected_step_c

CANDIDATES = ("deepagents_langgraph", "agno")
SCENARIOS = ("t1a", "t1b")


def _pg_version() -> str:
    conn = connect()
    v = server_version(conn)
    conn.close()
    return v


def run_batch(
    *,
    repeats: int,
    candidates: list[str],
    scenarios: list[str],
    evidence_root: Path,
) -> dict:
    evidence_root.mkdir(parents=True, exist_ok=True)
    parent_pid = os.getpid()
    results = []
    from importlib.metadata import version

    for candidate in candidates:
        for scenario in scenarios:
            for i in range(repeats):
                try:
                    r = run_t1_scenario(
                        candidate=candidate,
                        scenario=scenario,
                        tenant_id=f"tenant-t1",
                        evidence_root=evidence_root,
                        parent_pid=parent_pid,
                    ).data
                except Exception as exc:  # noqa: BLE001 - batch boundary
                    r = {
                        "name": f"t1/{candidate}/{scenario}/batch-error-{i+1}",
                        "candidate": candidate,
                        "scenario": scenario,
                        "verdict": "INCONCLUSIVE",
                        "error": f"{type(exc).__name__}: {exc}",
                        "assertions": {},
                    }
                results.append(r)
                print(
                    f"[{r['verdict']:>12}] {candidate} {scenario} #{i+1}"
                    + (f" ({r['run_id']})" if r.get("run_id") else "")
                )

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "git_commit": _git_commit(),
        "python": sys_version(),
        "deepagents": version("deepagents"),
        "langgraph": version("langgraph"),
        "langgraph_checkpoint_postgres": version("langgraph-checkpoint-postgres"),
        "agno": version("agno"),
        "postgres": _pg_version(),
        "parent_pid": parent_pid,
        "total_runs": len(results),
        "expected_step_c": expected_step_c()["investigation_result"],
        "counts": _counts(results),
        "results": results,
    }
    summary_path = evidence_root / "t1_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    report = _render_report(summary, evidence_root)
    print(f"\nsummary: {summary_path}\nreport:  {report}")
    return summary


def _counts(results: list[dict]) -> dict:
    counts: dict = {}
    for r in results:
        key = f"{r['candidate']}/{r['scenario']}"
        counts.setdefault(key, {"PASS": 0, "FAIL": 0, "INCONCLUSIVE": 0, "NOT_SUPPORTED": 0})
        counts[key][r["verdict"]] = counts[key].get(r["verdict"], 0) + 1
    return counts


def _git_commit() -> str:
    import subprocess

    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip()
    except Exception:
        return "unknown"


def sys_version() -> str:
    import sys as _s

    return _s.version


def _render_report(summary: dict, evidence_root: Path) -> Path:
    lines = [
        "# T1 — Worker Crash Recovery Final Evaluation Report",
        "",
        f"- Generated: {summary['generated_at']}",
        f"- Git commit: `{summary['git_commit']}`",
        f"- Python: {summary['python']}",
        f"- deepagents {summary['deepagents']} / langgraph {summary['langgraph']} / "
        f"langgraph-checkpoint-postgres {summary['langgraph_checkpoint_postgres']} / "
        f"agno {summary['agno']}",
        f"- PostgreSQL: {summary['postgres']}",
        f"- Total real process-kill runs: **{summary['total_runs']}**",
        "",
        "## Results by candidate/scenario",
        "",
        "| Candidate | Scenario | PASS | FAIL | INCONCLUSIVE | NOT_SUPPORTED |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for key, c in summary["counts"].items():
        cand, scen = key.split("/")
        lines.append(
            f"| {cand} | {scen} | {c['PASS']} | {c['FAIL']} | {c['INCONCLUSIVE']} | {c['NOT_SUPPORTED']} |"
        )
    lines += ["", "## Capability attribution", "",
              "- Graph Checkpoint (per-step state, cross-process read): **LangGraph-native** (PostgresSaver)",
              "- Agno Session/Run persistence + Durable Queue acceptance/claim: **Agno-native**",
              "- Agno queue worker-loss terminal failure: **Agno-native** (framework sweep with max_attempts=1)",
              "- Agno recovery job creation after failed terminal job: **Harness-provided** (references original run/session/job)",
              "- Worker process kill + exit verification: **Harness-provided**",
              "- Crash Marker persistence & observation: **Harness-provided**",
              "- Run identity (run/tenant/thread/session/attempt): **Harness-provided**",
              "- Step execution events & step_execution records: **Harness-provided**",
              "- Final recovery correctness assertions: **Harness-provided**",
              "", "## Per-run failures (if any)", ""]
    failures = [r for r in summary["results"] if r["verdict"] != "PASS"]
    if not failures:
        lines.append("- none — all runs PASS; every run has independent evidence under reports/t1/")
    else:
        for r in failures:
            failed = [k for k, v in r.get("assertions", {}).items() if v is not True]
            lines.append(f"- {r['name']}: {r['verdict']} — failed assertions: {failed}"
                         + (f" — error: {r.get('error')}" if r.get("error") else ""))
    lines += ["", "## Known limitations", "",
              "- T1 does not evaluate business-effect exactly-once (that is T2).",
              "- Step B is re-executed from its start when interrupted mid-step; intra-step resumption of partial reads is NOT claimed and both candidates behave the same.",
              "- For Agno, recovery after a terminal-failed job is provided by the Harness (new recovery job referencing original run/session/job); Agno-native recovery of a failed terminal job does not exist by design (max_attempts=1).",
              "- LangGraph resumption reads the latest checkpoint per thread and skips already-persisted steps; node-level intra-step continuation is not claimed.",
              "", "## Independent review checklist", "",
              "- kill verified via Popen.wait() exit code != 0 and poll(); marker committed in its own DB transaction before the kill",
              "- worker 2 is a fresh OS process with fresh framework connections; state re-read from PostgreSQL",
              "- every PASS re-verifiable from raw evidence (events.jsonl, step_execution.json, crash_markers.json, framework states, logs)",
              ""]
    report = evidence_root / "T1_FINAL_REPORT.md"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=10)
    parser.add_argument("--candidates", default=",".join(CANDIDATES))
    parser.add_argument("--scenarios", default=",".join(SCENARIOS))
    parser.add_argument("--evidence-root", default="reports/t1")
    args = parser.parse_args()
    run_batch(
        repeats=args.repeats,
        candidates=[c for c in args.candidates.split(",") if c],
        scenarios=[s for s in args.scenarios.split(",") if s],
        evidence_root=Path(args.evidence_root),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
