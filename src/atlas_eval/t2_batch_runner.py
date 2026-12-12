"""T2 formal 40-run concurrent batch executor (Phase 2, parallel batch A).

Schedules ``runs_per_candidate`` formal T2b experiments per candidate across
parallel worker threads; every experiment is a real
``t2_controller.run_t2_formal_scenario`` invocation (worker_module
``atlas_eval.t1_worker``), which itself spawns real, killable subprocess
workers — threading plus subprocess isolation per the t1_controller pattern.

Isolation rules (frozen):
- one ``run_id`` (``t2run-{hex}``, controller-generated) and one dedicated
  tenant (``tenant-{candidate}-{batch-local-uuid}``) per run;
- shared-PostgreSQL concurrency safety comes from the Effect Ledger UNIQUE
  constraint and claim fencing (Effect Protocol V1) — the runner performs
  NO database cleanup, and never deletes other batches' data;
- evidence per run: ``<evidence_root>/runtime_integration/<candidate>/<scenario>/<run_id>/``.

Failures are auto-classified into ``FAILURE_CLASS`` from the frozen assertion
keys of the controller plus exception patterns. Reruns are recorded as
separate records (new run_id, ``rerun_of`` linkage); original failures are
NEVER mutated or removed. A SHA256 evidence manifest (file list + hashes) is
written per run, and a batch manifest + summary under
``<evidence_root>/t2_batch/<batch_id>/``. Credentials never enter evidence:
only ``dsn_configured: true`` is recorded.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path

from .pg import connect, ensure_harness_schema
from .t2_controller import run_t2_formal_scenario

BATCH_ATTEMPT_FIRST = 1


class FAILURE_CLASS(StrEnum):
    DUPLICATE_EFFECT = "DUPLICATE_EFFECT"
    PAYLOAD_BINDING_BYPASS = "PAYLOAD_BINDING_BYPASS"
    RECOVERY_FAILURE = "RECOVERY_FAILURE"
    CRASH_WINDOW_MISS = "CRASH_WINDOW_MISS"
    STATE_PERSISTENCE_FAILURE = "STATE_PERSISTENCE_FAILURE"
    AUTHORIZATION_FAILURE = "AUTHORIZATION_FAILURE"
    INFRASTRUCTURE_FAILURE = "INFRASTRUCTURE_FAILURE"
    EXPERIMENT_INVALID = "EXPERIMENT_INVALID"
    UNKNOWN = "UNKNOWN"


# Exception-text patterns; EXPERIMENT_INVALID wins over infrastructure.
_EXPERIMENT_INVALID_RE = (
    r"source_git_dirty|clean workspace|immutable commit|dependency lock|"
    r"unknown candidate|worker_module"
)
_INFRASTRUCTURE_RE = (
    r"OperationalError|could not connect|connection refused|"
    r"ConnectionError|TimeoutExpired|timeout|psycopg|SSL|EOF|"
    r"OutOfMemory|OSError|FileNotFoundError"
)
_AUTHORIZATION_RE = (
    r"tenant_scope_denied|role_denied|PermissionError|permission denied|"
    r"authorization"
)

# Ordered assertion-key -> class map; the FIRST failing key present in the
# map decides the class (priority = dict order).
_ASSERTION_CLASS_MAP: dict[str, FAILURE_CLASS] = {
    # duplicates first: the most protocol-critical failure
    "effect_count_is_one": FAILURE_CLASS.DUPLICATE_EFFECT,
    "simulated_effects_is_one": FAILURE_CLASS.DUPLICATE_EFFECT,
    # payload binding
    "payload_hash_binding": FAILURE_CLASS.PAYLOAD_BINDING_BYPASS,
    "result_digest_binding": FAILURE_CLASS.PAYLOAD_BINDING_BYPASS,
    "tool_args_consistent": FAILURE_CLASS.PAYLOAD_BINDING_BYPASS,
    # crash window
    "marker_observed": FAILURE_CLASS.CRASH_WINDOW_MISS,
    "kill_verified": FAILURE_CLASS.CRASH_WINDOW_MISS,
    "window_holds": FAILURE_CLASS.CRASH_WINDOW_MISS,
    "kill_count_is_one": FAILURE_CLASS.CRASH_WINDOW_MISS,
    # recovery
    "result_reused_after_recovery": FAILURE_CLASS.RECOVERY_FAILURE,
    "effect_result_present_after_recovery": FAILURE_CLASS.RECOVERY_FAILURE,
    "run_completed": FAILURE_CLASS.RECOVERY_FAILURE,
    "recovery_count_is_one": FAILURE_CLASS.RECOVERY_FAILURE,
    "replayed_audit_is_one": FAILURE_CLASS.RECOVERY_FAILURE,
    "tool_completion_replay": FAILURE_CLASS.RECOVERY_FAILURE,
    # state persistence
    "effect_status_committed": FAILURE_CLASS.STATE_PERSISTENCE_FAILURE,
    "created_audit_is_one": FAILURE_CLASS.STATE_PERSISTENCE_FAILURE,
    "committed_audit_is_one": FAILURE_CLASS.STATE_PERSISTENCE_FAILURE,
    "ledger_committed_events": FAILURE_CLASS.STATE_PERSISTENCE_FAILURE,
    "step_contract": FAILURE_CLASS.STATE_PERSISTENCE_FAILURE,
    "tool_calls_total_is_two": FAILURE_CLASS.STATE_PERSISTENCE_FAILURE,
    # contract-shape problems are experiment invalidity, not protocol failure
    "effect_action_is_execute_refund": FAILURE_CLASS.EXPERIMENT_INVALID,
    "operation_id_not_the_key": FAILURE_CLASS.EXPERIMENT_INVALID,
    "effect_marker_operation_bound": FAILURE_CLASS.EXPERIMENT_INVALID,
}


def classify_failure(*, data: dict | None = None, exception: BaseException | None = None) -> FAILURE_CLASS:
    """Auto-classify one failed run from controller data or an exception."""
    if exception is not None:
        text = f"{type(exception).__name__}: {exception}"
        if re.search(_EXPERIMENT_INVALID_RE, text, re.IGNORECASE):
            return FAILURE_CLASS.EXPERIMENT_INVALID
        if re.search(_INFRASTRUCTURE_RE, text, re.IGNORECASE):
            return FAILURE_CLASS.INFRASTRUCTURE_FAILURE
        if re.search(_AUTHORIZATION_RE, text, re.IGNORECASE):
            return FAILURE_CLASS.AUTHORIZATION_FAILURE
        return FAILURE_CLASS.UNKNOWN
    if data is None:
        return FAILURE_CLASS.UNKNOWN
    # empty-evidence guard: the worker died BEFORE the crash window (e.g.
    # queue-claim contention) -- no experiment evidence was produced at all,
    # so per-assertion classification would be meaningless.
    if (
        (data.get("window") or {}).get("marker_observed") is False
        and not data.get("tool_calls_total")
    ):
        return FAILURE_CLASS.EXPERIMENT_INVALID
    assertions = data.get("assertions") or {}
    failed = {k for k, v in assertions.items() if v is False}
    if not failed:
        return FAILURE_CLASS.UNKNOWN
    # audit-count semantics refine duplicate vs persistence
    if "created_audit_is_one" in failed and (data.get("created_audits") or 0) > 1:
        return FAILURE_CLASS.DUPLICATE_EFFECT
    if "simulated_effects_is_one" in failed and (data.get("simulated_effects") or 0) > 1:
        return FAILURE_CLASS.DUPLICATE_EFFECT
    # priority = _ASSERTION_CLASS_MAP declaration order, NOT assertion order
    for key, cls in _ASSERTION_CLASS_MAP.items():
        if key in failed:
            return cls
    return FAILURE_CLASS.UNKNOWN


@dataclass
class BatchRunRecord:
    attempt: int
    run_id: str | None
    candidate: str
    tenant_id: str
    status: str  # PASS | FAIL | INVALID
    failure_class: str | None
    failed_assertions: list[str]
    evidence_dir: str
    error: str | None
    rerun_of: str | None
    started_at: str
    finished_at: str | None = None


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _run_one(
    spec: dict, *, scenario: str, worker_module: str, evidence_root: Path,
    attempt: int, rerun_of: str | None,
) -> BatchRunRecord:
    """Execute ONE formal experiment; never raises (failures are records)."""
    record = BatchRunRecord(
        attempt=attempt, run_id=None, candidate=spec["candidate"],
        tenant_id=spec["tenant_id"], status="INVALID", failure_class=None,
        failed_assertions=[], evidence_dir="", error=None, rerun_of=rerun_of,
        started_at=_utcnow(),
    )
    try:
        result = run_t2_formal_scenario(
            candidate=spec["candidate"], scenario=scenario,
            tenant_id=spec["tenant_id"], evidence_root=Path(evidence_root),
            parent_pid=os.getpid(), worker_module=worker_module,
        )
        data = result.data
        record.run_id = data["run_id"]
        record.evidence_dir = str(
            Path(evidence_root) / "runtime_integration" / spec["candidate"]
            / scenario / record.run_id
        )
        record.status = "PASS" if result.verdict == "PASS" else "FAIL"
        if record.status == "FAIL":
            record.failed_assertions = [
                k for k, v in (data.get("assertions") or {}).items() if v is False
            ]
            record.failure_class = classify_failure(data=data).value
    except BaseException as exc:  # noqa: BLE001 - batch boundary
        record.status = "INVALID"
        record.error = f"{type(exc).__name__}: {exc}"
        record.failure_class = classify_failure(exception=exc).value
        record.finished_at = _utcnow()
        return record
    record.finished_at = _utcnow()
    build_evidence_manifest(Path(record.evidence_dir))
    return record


def build_evidence_manifest(run_dir: Path) -> dict | None:
    """SHA256 evidence checklist for one run directory.

    Writes ``evidence_manifest.json`` INSIDE the directory (the manifest file
    itself is excluded from its own listing). Returns the manifest or None
    when the directory does not exist.
    """
    run_dir = Path(run_dir)
    if not run_dir.is_dir():
        return None
    entries = []
    for path in sorted(p for p in run_dir.rglob("*") if p.is_file()):
        if path.name == "evidence_manifest.json":
            continue
        digest = hashlib.sha256()
        size = 0
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(65536), b""):
                digest.update(block)
                size += len(block)
        entries.append({
            "path": path.relative_to(run_dir).as_posix(),
            "sha256": digest.hexdigest(),
            "bytes": size,
        })
    manifest = {
        "run_dir": str(run_dir.resolve()),
        "generated_at": _utcnow(),
        "algorithm": "sha256",
        "file_count": len(entries),
        "files": entries,
    }
    (run_dir / "evidence_manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return manifest


def aggregate_batch(
    records: list[BatchRunRecord], requested: dict[str, int],
) -> dict:
    """Pure aggregation: raw first attempts and reruns stay separated."""
    first = [r for r in records if r.rerun_of is None]
    reruns = [r for r in records if r.rerun_of is not None]
    counts = {"PASS": 0, "FAIL": 0, "INVALID": 0}
    for r in first:
        counts[r.status] += 1
    per_candidate = {}
    for cand, n in requested.items():
        cf = [r for r in first if r.candidate == cand]
        cr = [r for r in reruns if r.candidate == cand]
        recovered = len({r.rerun_of for r in cr if r.status == "PASS"})
        per_candidate[cand] = {
            "requested": n,
            "first_pass": sum(1 for r in cf if r.status == "PASS"),
            "first_fail": sum(1 for r in cf if r.status == "FAIL"),
            "first_invalid": sum(1 for r in cf if r.status == "INVALID"),
            "reruns": len(cr),
            "rerun_recovered": recovered,
            "final_fail": sum(1 for r in cf if r.status == "FAIL") - recovered,
        }
    failure_classes: dict[str, int] = {}
    for r in first:
        if r.status != "PASS":
            key = r.failure_class or FAILURE_CLASS.UNKNOWN.value
            failure_classes[key] = failure_classes.get(key, 0) + 1
    rerun_recovered_ids = {r.rerun_of for r in reruns if r.status == "PASS"}
    return {
        "first_attempt": counts,
        "rerun_records": len(reruns),
        "rerun_recovered": len(rerun_recovered_ids),
        "final": {
            "pass": counts["PASS"] + len(rerun_recovered_ids),
            "fail_unrecovered": counts["FAIL"] - len(rerun_recovered_ids),
            "invalid": counts["INVALID"],
        },
        "failure_classes": failure_classes,
        "per_candidate": per_candidate,
    }


def write_batch_summary(
    batch_id: str, records: list[BatchRunRecord], aggregate: dict,
    batch_root: Path, *, scenario: str, worker_module: str, workers: int,
    started_at: str, finished_at: str,
) -> None:
    """Write batch_manifest.json + batch_summary.md (no credentials)."""
    batch_root = Path(batch_root)
    batch_root.mkdir(parents=True, exist_ok=True)
    manifest = {
        "batch_id": batch_id,
        "scenario": scenario,
        "worker_module": worker_module,
        "workers": workers,
        "started_at": started_at,
        "finished_at": finished_at,
        "dsn_configured": True,  # credentials never enter evidence
        "aggregate": aggregate,
        "records": [asdict(r) for r in records],
    }
    (batch_root / "batch_manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    lines = [
        f"# T2 Batch Summary — {batch_id}", "",
        f"- scenario: `{scenario}`  worker_module: `{worker_module}`  workers: {workers}",
        f"- started: {started_at}  finished: {finished_at}", "",
        "## First-attempt counts (raw 40-run view)", "",
        f"- PASS: {aggregate['first_attempt']['PASS']}  "
        f"FAIL: {aggregate['first_attempt']['FAIL']}  "
        f"INVALID: {aggregate['first_attempt']['INVALID']}",
        f"- reruns: {aggregate['rerun_records']}  "
        f"recovered by rerun: {aggregate['rerun_recovered']}", "",
        "## Failure classes (first attempts)", "",
    ]
    if aggregate["failure_classes"]:
        for cls, n in sorted(aggregate["failure_classes"].items()):
            lines.append(f"- {cls}: {n}")
    else:
        lines.append("- none")
    lines += ["", "## Per-run results", "",
              "| attempt | run_id | candidate | status | failure_class | failed assertions | rerun_of |",
              "|---|---|---|---|---|---|---|"]
    for r in records:
        failed = ",".join(r.failed_assertions) if r.failed_assertions else "-"
        lines.append(
            f"| {r.attempt} | {r.run_id or '-'} | {r.candidate} | {r.status} "
            f"| {r.failure_class or '-'} | {failed} | {r.rerun_of or '-'} |"
        )
    lines += ["", "Each run directory contains `evidence_manifest.json` "
              "(SHA256 per evidence file).", ""]
    (batch_root / "batch_summary.md").write_text(
        "\n".join(lines), encoding="utf-8"
    )


def preflight_migrations(dsn: str) -> dict:
    """Serially initialize ALL shared schema before concurrent workers start.

    Removes the concurrent first-setup race observed in batch
    t2batch-a3d398f9b2: LangGraph checkpoint_writes missing columns (partial
    PostgresSaver.setup under concurrency) and Agno pg_type unique-violation
    on shared-schema table creation. Task brief 3.3: migrations applied
    BEFORE the batch; no schema changes afterwards.
    """
    import os

    os.environ["ATLAS_EVAL_PG_DSN"] = dsn
    from atlas_eval.pg import connect, ensure_harness_schema, server_version

    conn = connect()
    ensure_harness_schema(conn)
    pg_version = server_version(conn)
    conn.close()

    from langgraph.checkpoint.postgres import PostgresSaver

    with PostgresSaver.from_conn_string(dsn) as saver:
        saver.setup()

    from agno.db.postgres import PostgresDb

    db = PostgresDb(
        db_url=dsn.replace("postgresql://", "postgresql+psycopg://"),
        db_schema="agno_eval",
    )
    db._get_table(table_type="sessions", create_table_if_not_found=True)
    db._get_table(table_type="runs", create_table_if_not_found=True)
    db._get_table(table_type="jobs", create_table_if_not_found=True)

    return {"pg_version": pg_version, "migrations_applied": True}


def run_t2_batch(
    *,
    candidates: list[str],
    runs_per_candidate: int,
    dsn: str,
    evidence_root: str | Path,
    workers: int = 2,
    scenario: str = "t2b",
    worker_module: str = "atlas_eval.t1_worker",
    rerun_failed: bool = False,
    max_reruns: int = 1,
) -> dict:
    """Run the formal T2b experiment batch with parallel worker threads.

    - ``candidates`` x ``runs_per_candidate`` experiments total, sharded over
      ``workers`` threads; each experiment spawns its own real subprocess
      workers (subprocess isolation per the t1_controller pattern).
    - ``dsn`` is parameterized and injected via ``ATLAS_EVAL_PG_DSN`` BEFORE
      threads start (the controller reads it per run); the DSN itself never
      enters evidence.
    - Shared PostgreSQL concurrency safety relies on the Effect Ledger UNIQUE
      constraint and claim fencing. The runner performs NO cleanup.
    - With ``rerun_failed=True`` every first-attempt FAIL is retried up to
      ``max_reruns`` times as a SEPARATE record (new run_id, ``rerun_of``
      linkage); original failures are preserved untouched.
    """
    os.environ["ATLAS_EVAL_PG_DSN"] = dsn
    conn = connect()
    ensure_harness_schema(conn)
    conn.close()  # readiness check only; no cleanup

    # Serial preflight migration: removes the concurrent first-setup race
    # (PostgresSaver partial migrations; Agno shared-schema table creation).
    migrations = preflight_migrations(dsn)

    batch_id = f"t2batch-{uuid.uuid4().hex[:10]}"
    started_at = _utcnow()
    evidence_root = Path(evidence_root)

    specs = []
    for candidate in candidates:
        for _ in range(runs_per_candidate):
            specs.append({
                "candidate": candidate,
                "tenant_id": f"tenant-{candidate}-{uuid.uuid4().hex[:10]}",
            })

    records: list[BatchRunRecord] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(
                _run_one, spec, scenario=scenario, worker_module=worker_module,
                evidence_root=evidence_root, attempt=BATCH_ATTEMPT_FIRST,
                rerun_of=None,
            )
            for spec in specs
        ]
        for future in futures:
            records.append(future.result())

    if rerun_failed:
        originals = [r for r in records if r.rerun_of is None and r.status == "FAIL"]
        for original in originals:
            for attempt in range(2, 2 + max_reruns):
                rerun = _run_one(
                    {"candidate": original.candidate,
                     "tenant_id": f"tenant-{original.candidate}-{uuid.uuid4().hex[:10]}"},
                    scenario=scenario, worker_module=worker_module,
                    evidence_root=evidence_root, attempt=attempt,
                    rerun_of=original.run_id,
                )
                records.append(rerun)
                if rerun.status != "FAIL":
                    break

    finished_at = _utcnow()
    requested = {cand: runs_per_candidate for cand in candidates}
    aggregate = aggregate_batch(records, requested)
    batch_root = evidence_root / "t2_batch" / batch_id
    write_batch_summary(
        batch_id, records, aggregate, batch_root, scenario=scenario,
        worker_module=worker_module, workers=workers,
        started_at=started_at, finished_at=finished_at,
    )
    return {
        "batch_id": batch_id,
        "evidence_root": str(batch_root.resolve()),
        "aggregate": aggregate,
        "records": [asdict(r) for r in records],
    }
