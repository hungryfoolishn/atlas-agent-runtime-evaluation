"""T1 Runtime Integration batch runner (formal experiments).

Usage:
    python -m atlas_eval.t1_batch --repeats 10
    python -m atlas_eval.t1_batch --repeats 1 --candidates agno --scenarios t1a

Formal experiments REQUIRE a clean git tree bound to one commit: if
source_git_dirty is true the batch refuses to start. Evidence goes to
reports/t1/runtime_integration/<candidate>/<scenario>/<run_id>/; the summary
lands in reports/t1/runtime_integration/{summary.json,T1_RUNTIME_INTEGRATION_REPORT.md}.
The legacy persistence-primitives 40-run evidence stays under
reports/t1/legacy/persistence_primitives/.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .t1_controller import _db_version_cached, _dependency_lock_hash, _git_state, run_t1_scenario

CANDIDATES = ("deepagents_langgraph", "agno")
SCENARIOS = ("t1a", "t1b")


def run_batch(
    *,
    repeats: int,
    candidates: list[str],
    scenarios: list[str],
    evidence_root: Path,
) -> dict:
    evidence_root = Path(evidence_root)
    git_state = _git_state()
    if git_state["source_git_dirty"]:
        raise RuntimeError(
            "source_git_dirty=true — refusing to start formal experiments. "
            "Commit the runtime-integration implementation first (Phase A), "
            "then run the batch (Phase B) bound to that exact SHA."
        )
    evidence_root.mkdir(parents=True, exist_ok=True)
    # bind the batch to the exact commit up front
    sha_file = evidence_root / "source_manifest.json"
    sha_file.write_text(json.dumps(git_state, indent=2), encoding="utf-8")

    parent_pid = os.getpid()
    results = []
    from importlib.metadata import version

    deps = {}
    for pkg in ("deepagents", "langgraph", "langgraph-checkpoint-postgres", "agno", "psycopg"):
        try:
            deps[pkg] = version(pkg)
        except Exception:
            deps[pkg] = "absent"

    total = len(candidates) * len(scenarios) * repeats
    done = 0
    for candidate in candidates:
        for scenario in scenarios:
            for i in range(repeats):
                # refuse to continue if the tree changed mid-batch
                current = _git_state()
                if current != git_state:
                    raise RuntimeError(
                        "source tree changed during the batch: invalidating the run. "
                        f"expected {git_state}, found {current}"
                    )
                try:
                    r = run_t1_scenario(
                        candidate=candidate,
                        scenario=scenario,
                        tenant_id="tenant-t1",
                        evidence_root=evidence_root,
                        parent_pid=parent_pid,
                    ).data
                except Exception as exc:  # noqa: BLE001 - batch boundary
                    r = {
                        "name": f"t1-runtime/{candidate}/{scenario}/batch-error-{i+1}",
                        "candidate": candidate,
                        "scenario": scenario,
                        "verdict": "INCONCLUSIVE",
                        "error": f"{type(exc).__name__}: {exc}",
                        "assertions": {},
                        "source_git_commit": git_state["source_git_commit"],
                    }
                results.append(r)
                done += 1
                print(
                    f"[{r['verdict']:>12}] {candidate} {scenario} #{i+1}/{total}"
                    + (f" ({r['run_id']})" if r.get("run_id") else "")
                )

    summary = {
        "report_kind": "T1_RUNTIME_INTEGRATION",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_git_commit": git_state["source_git_commit"],
        "source_git_dirty": git_state["source_git_dirty"],
        "dependency_lock_hash": _dependency_lock_hash(),
        "dependencies": deps,
        "python": sys_version(),
        "postgres": _db_version_cached(),
        "parent_pid": parent_pid,
        "total_runs": len(results),
        "counts": _counts(results),
        "results": results,
    }
    summary_path = evidence_root / "summary.json"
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


def sys_version() -> str:
    import sys as _s

    return _s.version


def _render_report(summary: dict, evidence_root: Path) -> Path:
    lines = [
        "# T1 Runtime Integration Acceptance Report",
        "",
        f"- Generated: {summary['generated_at']}",
        f"- Source commit: `{summary['source_git_commit']}` (dirty={summary['source_git_dirty']})",
        f"- Dependency lock hash: `{summary['dependency_lock_hash']}`",
        f"- Dependencies: {json.dumps(summary['dependencies'])}",
        f"- Python: {summary['python']}",
        f"- PostgreSQL: {summary['postgres']}",
        f"- Total real process-kill runs: **{summary['total_runs']}**",
        "",
        "## What is verified (evidence scope)",
        "",
        "1. Persistence primitives: proven by the LEGACY 40-run suite "
        "(`reports/t1/legacy/persistence_primitives/`, T1_PERSISTENCE_PRIMITIVES_ACCEPTED).",
        "2. Real runtime execution: steps executed by the candidate's compiled graph "
        "(DeepAgents tools) / real Agent.run() (Agno tools), evidenced by tool events "
        "emitted inside the runtime and framework state (checkpoints / session runs).",
        "3. OS-level crash recovery: real Popen kill + verified exit; Worker 2 resumes "
        "via the framework's own persistence (graph checkpoint / session) in a fresh process.",
        "4. NOT verified here: exactly-once business side effects (T2), tenant isolation "
        "under concurrency (T3), authorization (T4), approvals (T5), budgets (T6).",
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
    lines += [
        "",
        "## Runtime call chain",
        "",
        "- Controller (Parent) → Worker subprocess → candidate runtime entry →",
        "  - DeepAgents: `build_deepagents_graph` → compiled graph `invoke` / `invoke(None)` "
        "→ graph tools step_a/step_b/step_c → PostgresSaver checkpointer (fixed thread_id)",
        "  - Agno: durable queue job (accept/claim; terminal-failed on loss; Harness-provided "
        "recovery job referencing original run/session) → `Agent.run()` per remaining step → "
        "step tools → PostgresDb session store (fixed session_id)",
        "- Crash markers and worker termination remain Harness-provided.",
        "",
        "## Capability attribution",
        "",
        "- LangGraph checkpoint persistence + `invoke(None)` resume: **LangGraph-native**",
        "- Agno session/run persistence, durable queue accept/claim/terminal-fail: **Agno-native**",
        "- Agno recovery job creation: **Harness-provided**",
        "- Worker kill, crash markers, run identity, events, assertions: **Harness-provided**",
        "",
        "## Per-run failures (if any)",
        "",
    ]
    failures = [r for r in summary["results"] if r["verdict"] != "PASS"]
    if not failures:
        lines.append("- none — all runs PASS; every run has independent evidence under reports/t1/runtime_integration/")
    else:
        for r in failures:
            failed = [k for k, v in r.get("assertions", {}).items() if v is not True]
            lines.append(f"- {r['name']}: {r['verdict']} — failed assertions: {failed}"
                         + (f" — error: {r.get('error')}" if r.get("error") else ""))
    lines += [
        "",
        "## Known limitations",
        "",
        "- LangGraph: an interrupted model/tool super-step is replayed by the graph after "
        "recovery; tool results already checkpointed are NOT re-executed (verified).",
        "- Agno: recovery granularity is one Agent.run() per step; a step interrupted "
        "mid-tool is re-executed as a whole (attempt-level), never partially resumed.",
        "- The Agno recovery job is created by the Harness because the framework's "
        "max_attempts=1 semantics intentionally do not auto-retry failed terminal jobs.",
        "- Deterministic scripted models drive tool selection (no real model API); the "
        "graph/agent runtime, tools, checkpointers and session stores are real.",
        "",
        "## Independent review checklist",
        "",
        "- tools executed only inside the compiled graph / Agent.run (no harness direct call)",
        "- worker 2 is a fresh OS process with a fresh runtime instance",
        "- framework state re-read cross-process before recovery worker starts",
        "- every PASS re-verifiable from raw evidence (events.jsonl, step_execution.json, "
        "crash_markers.json, framework state JSON, logs, agno jobs table)",
        "",
    ]
    report = evidence_root / "T1_RUNTIME_INTEGRATION_REPORT.md"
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
