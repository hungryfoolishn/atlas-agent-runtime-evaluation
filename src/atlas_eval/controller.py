"""Parent-side scenario controller: spawn, observe, kill, restart, collect.

Real process termination (not simulated exceptions):
- Windows: Popen.kill() (TerminateProcess) + verified exit code;
- Linux:   SIGKILL via Popen.kill() + verified exit status.
The controller only acts AFTER the crash marker is durably committed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from .crash import CrashMarkerStore, CrashPoint
from .effect_ledger import PayloadConflict
from .pg import HARNESS_SCHEMA, connect, ensure_harness_schema


class ScenarioController:
    def __init__(self, evidence_root: Path) -> None:
        self.evidence_root = Path(evidence_root).resolve()
        self.conn = connect()
        ensure_harness_schema(self.conn)
        self.markers = CrashMarkerStore(self.conn)

    def _scope_scenario(self, tenant_id: str) -> None:
        """T3 Phase 1 RLS adaptation (addendum V1.2-F): the preflight
        controller polls harness tables for exactly one scenario tenant;
        install the session context for the scenario and clear it after."""
        from .pg import set_tenant_context, reset_tenant_context

        set_tenant_context(self.conn, tenant_id, local=False)
        self._tenant_scoped = True

    def _unscope_scenario(self) -> None:
        from .pg import reset_tenant_context

        if getattr(self, "_tenant_scoped", False):
            reset_tenant_context(self.conn)
            self._tenant_scoped = False

    def new_run(self, tenant_id: str, candidate: str) -> str:
        run_id = f"m2-{uuid.uuid4().hex[:12]}"
        # T3 Phase 1 RLS adaptation (addendum V1.2-F): the preflight
        # controller is multi-tenant across scenarios, so the tenant context
        # is transaction-scoped around each run INSERT (never session-sticky).
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config(%s, %s, true)",
                    ("atlas_eval.tenant_id", tenant_id),
                )
                cur.execute(
                    f"INSERT INTO {HARNESS_SCHEMA}.runs(run_id, tenant_id, candidate, status)"
                    f" VALUES (%s,%s,%s,'running')",
                    (run_id, tenant_id, candidate),
                )
        return run_id

    def start_worker(self, cfg: dict, workdir: Path) -> subprocess.Popen:
        workdir = Path(workdir).resolve()
        config_path = workdir / f"worker-{cfg['worker_id']}-config.json"
        config_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        env = dict(os.environ)  # ATLAS_EVAL_PG_DSN inherited; nothing in argv
        # Child stdout/stderr go to log FILES: PIPE buffers are never drained
        # by this controller and would eventually block the worker.
        log_path = workdir / f"worker-{cfg['worker_id']}.log"
        log_handle = open(log_path, "ab")
        proc = subprocess.Popen(
            [sys.executable, "-m", "atlas_eval.worker_proc", "--config", str(config_path)],
            cwd=str(workdir),
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        log_handle.close()
        (workdir / f"worker-{cfg['worker_id']}.pid").write_text(str(proc.pid), encoding="utf-8")
        return proc

    def wait_for_marker(self, run_id: str, crash_point: str, timeout_s: float = 120.0) -> dict:
        marker = self.markers.wait_for_marker(run_id=run_id, crash_point=crash_point, timeout_s=timeout_s)
        if marker is None:
            raise TimeoutError(f"marker {crash_point} not observed for run {run_id}")
        return marker

    @staticmethod
    def kill_and_verify(proc: subprocess.Popen, timeout_s: float = 30.0) -> dict:
        """Terminate the child for real and verify it actually exited."""
        pid = proc.pid
        proc.kill()  # Windows: TerminateProcess; POSIX: SIGKILL
        try:
            exit_code = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"worker pid {pid} did not exit within {timeout_s}s") from exc
        if proc.poll() is None:
            raise RuntimeError(f"worker pid {pid} still running after wait()")
        # A killed worker must not report a clean zero exit on either OS.
        killed = exit_code != 0
        if not killed:
            raise RuntimeError(f"worker pid {pid} exited cleanly (0) after kill - not accepted as a crash")
        return {"pid": pid, "exit_code": exit_code, "verified_exited": True}

    def run_t1_scenario(self, *, candidate: str, tenant_id: str, crash_point: str, workdir: Path) -> dict:
        """Kill at the given boundary after step A, restart, verify recovery."""
        workdir.mkdir(parents=True, exist_ok=True)
        self._scope_scenario(tenant_id)
        run_id = self.new_run(tenant_id, candidate)
        base_cfg = {
            "run_id": run_id,
            "tenant_id": tenant_id,
            "operation_id": "op-investigate-1",
            "idempotency_key": f"{tenant_id}:refund:A-1001",
            "action": "simulate_refund",
            "payload_hash": _sha256({"order_id": "A-1001", "amount": 120.0}),
            "result": {"refund_id": "R-A-1001", "executed": True},
        }

        attempt0_cfg = {
            **base_cfg,
            "worker_id": f"{run_id}-w0",
            "attempt": 0,
            "candidate": candidate,
            "crash_points": [crash_point],
        }
        proc0 = self.start_worker(attempt0_cfg, workdir)
        marker = self.wait_for_marker(run_id, crash_point)
        kill0 = self.kill_and_verify(proc0)

        attempt1_cfg = {
            **base_cfg,
            "worker_id": f"{run_id}-w1",
            "attempt": 1,
            "candidate": candidate,
            "crash_points": [],
        }
        proc1 = self.start_worker(attempt1_cfg, workdir)
        self.wait_for_marker(run_id, CrashPoint.RUN_COMPLETED.value)
        exit1 = proc1.wait(timeout=60)

        ledger_effects = _fetch_effects(self.conn, tenant_id)
        evidence = {
            "run_id": run_id,
            "candidate": candidate,
            "crash_point": crash_point,
            "marker_observed": marker,
            "kill": kill0,
            "recovery_exit_code": exit1,
            "effect_count": len(ledger_effects),
        }
        _write_json(workdir / "t1-evidence.json", evidence)
        return evidence

    def run_t2_scenario(self, *, candidate: str, tenant_id: str, workdir: Path) -> dict:
        """Kill AFTER effect commit but BEFORE tool result persistence; recover."""
        workdir.mkdir(parents=True, exist_ok=True)
        self._scope_scenario(tenant_id)
        run_id = self.new_run(tenant_id, candidate)
        base_cfg = {
            "run_id": run_id,
            "tenant_id": tenant_id,
            "operation_id": "op-mutate-1",
            "idempotency_key": f"{tenant_id}:refund:B-2002",
            "action": "simulate_refund",
            "payload_hash": _sha256({"order_id": "B-2002", "amount": 200.0}),
            "result": {"refund_id": "R-B-2002", "executed": True},
        }

        attempt0_cfg = {
            **base_cfg,
            "worker_id": f"{run_id}-w0",
            "attempt": 0,
            "candidate": candidate,
            "crash_points": [CrashPoint.AFTER_EFFECT_COMMIT.value],
        }
        proc0 = self.start_worker(attempt0_cfg, workdir)
        marker = self.wait_for_marker(run_id, CrashPoint.AFTER_EFFECT_COMMIT.value)
        kill0 = self.kill_and_verify(proc0)

        attempt1_cfg = {
            **base_cfg,
            "worker_id": f"{run_id}-w1",
            "attempt": 1,
            "candidate": candidate,
            "crash_points": [],
        }
        proc1 = self.start_worker(attempt1_cfg, workdir)
        self.wait_for_marker(run_id, CrashPoint.RUN_COMPLETED.value)
        exit1 = proc1.wait(timeout=60)

        effects = _fetch_effects(self.conn, tenant_id)
        audit = _fetch_audit(self.conn, run_id, tenant_id)
        evidence = {
            "run_id": run_id,
            "candidate": candidate,
            "marker_observed": marker,
            "kill": kill0,
            "recovery_exit_code": exit1,
            "effect_count": len(effects),
            "effect_ids": [e["effect_id"] for e in effects],
            "replay_audits": [a for a in audit if a["kind"] == "effect_replayed"],
            "recovery_verified": [a for a in audit if a["kind"] == "recovery_state_verified"],
        }
        _write_json(workdir / "t2-evidence.json", evidence)
        return evidence


def _sha256(payload: dict) -> str:
    """DELEGATE: the frozen Effect Protocol V1 hash (atlas_eval.effects)."""
    from .effects.canonical import canonical_payload_hash

    return canonical_payload_hash(payload)


def _fetch_effects(conn, tenant_id: str) -> list[dict]:
    from .effect_ledger import EffectLedger

    return EffectLedger(conn).effects(tenant_id)


def _fetch_audit(conn, run_id: str, tenant_id: str) -> list[dict]:
    # T3 Phase 1 RLS adaptation (addendum V1.2-F): transaction-scoped tenant
    # context so the evidence read sees exactly this scenario's audit rows.
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "SELECT set_config(%s, %s, true)",
                ("atlas_eval.tenant_id", tenant_id),
            )
            cur.execute(
                f"SELECT kind, payload_json FROM {HARNESS_SCHEMA}.audit_events "
                f"WHERE payload_json->>'run_id' = %s ORDER BY id",
                (run_id,),
            )
            rows = cur.fetchall()
    return [{"kind": k, "payload": p} for k, p in rows]


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
