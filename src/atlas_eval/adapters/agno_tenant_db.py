from __future__ import annotations

"""Tenant-aware Agno PostgresDb adapter (T3 Stage 2, Window 2).

Agno's framework-owned tables carry no tenant column.  Every external id is
therefore resolved through W1 ``runtime_state_bindings`` BEFORE the framework
method is reached.  Queue writes are stamped server-side:
- ``payload["tenant_id"]`` is overwritten from the SecurityContext;
- ``deployment_id`` becomes tenant-scoped (``tenant_id:worker_id``);
- ``user_id`` becomes the tenant id, moving Agno's idempotency dedup
  namespace from global/anonymous to per-tenant (documented change).
"""

import time
from typing import Any, Dict, List, Optional, Tuple

from agno.db.postgres import PostgresDb

from atlas_eval.run_registry import BindingRecord, RunRegistry
from atlas_eval.security_context import SecurityContext

SESSION_RESOURCE = "agno_session"
RUN_RESOURCE = "agno_run"
JOB_RESOURCE = "agno_job"


class AgnoTenantIsolationError(Exception):
    """Adapter-level fail-closed refusal."""

    def __init__(self, reason: str, *, layer: str = "L4") -> None:
        self.layer = layer
        self.reason = reason
        super().__init__(f"{layer}:{reason}")


def _job_id(job: Dict[str, Any]) -> str:
    value = job.get("id")
    if not isinstance(value, str) or not value:
        raise AgnoTenantIsolationError("unbound_resource")
    return value


def _run_id_from_run(run: Any) -> str:
    value = run.get("run_id") if isinstance(run, dict) else getattr(run, "run_id", None)
    if not isinstance(value, str) or not value:
        raise AgnoTenantIsolationError("unbound_resource")
    return value


class TenantAwarePostgresDb(PostgresDb):
    """Real PostgresDb subclass; every override guards before delegation."""

    def __init__(
        self,
        *,
        security: SecurityContext,
        registry: RunRegistry,
        run_id: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if not isinstance(security, SecurityContext):
            raise AgnoTenantIsolationError("invalid_security_context", layer="L1")
        if not isinstance(registry, RunRegistry):
            raise AgnoTenantIsolationError("invalid_security_context")
        self._security = security
        self._registry = registry
        self._run_id = run_id

    # -- binding helpers ----------------------------------------------------

    def _require_binding(
        self, resource_type: str, external_id: str, *, allow_create: bool = False
    ) -> BindingRecord:
        if self._security.principal_type == "controller":
            allow_create = False
        existing = self._registry.get_binding(
            resource_type,
            external_id,
            tenant_id=self._security.tenant_id,
        )
        if existing is not None:
            if existing.tenant_id != self._security.tenant_id or (
                self._run_id is not None and existing.run_id != self._run_id
            ):
                raise AgnoTenantIsolationError("tenant_mismatch")
            return existing
        if not allow_create:
            raise AgnoTenantIsolationError("unbound_resource")
        run_id = self._run_id
        if not run_id:
            raise AgnoTenantIsolationError("unbound_resource")
        created_by = (
            "worker" if self._security.principal_type == "worker" else "controller"
        )
        return self._registry.create_binding(
            run_id=run_id,
            tenant_id=self._security.tenant_id,
            resource_type=resource_type,
            external_id=external_id,
            created_by=created_by,
        )

    def _controller_only(self, operation: str) -> None:
        if self._security.principal_type != "controller":
            raise AgnoTenantIsolationError("unbound_resource")

    def _assert_worker_id(self, worker_id: str) -> None:
        if worker_id != self._security.principal_id:
            raise AgnoTenantIsolationError("invalid_security_context", layer="L1")

    def _deployment_stamp(self, worker_id: str) -> str:
        return f"{self._security.tenant_id}:{worker_id}"

    # -- session surface ----------------------------------------------------

    def get_session(self, session_id: str, *args: Any, **kwargs: Any):
        self._require_binding(SESSION_RESOURCE, session_id)
        return super().get_session(session_id, *args, **kwargs)

    def get_sessions(self, *args: Any, **kwargs: Any):
        result = super().get_sessions(*args, **kwargs)
        owned = {
            b.external_id
            for b in self._registry.list_bindings(
                self._security.tenant_id, SESSION_RESOURCE
            )
        }
        if isinstance(result, tuple):
            rows, total = result
            rows = [r for r in rows if getattr(r, "session_id", None) in owned]
            return rows, len(rows)
        return [r for r in result if getattr(r, "session_id", None) in owned]

    def upsert_session(self, session: Any, *args: Any, **kwargs: Any):
        self._require_binding(SESSION_RESOURCE, session.session_id)
        return super().upsert_session(session, *args, **kwargs)

    def upsert_sessions(self, sessions: List[Any], *args: Any, **kwargs: Any):
        for session in sessions:
            self._require_binding(SESSION_RESOURCE, session.session_id)
        return super().upsert_sessions(sessions, *args, **kwargs)

    def delete_session(self, session_id: str, *args: Any, **kwargs: Any):
        self._controller_only("delete_session")
        self._require_binding(SESSION_RESOURCE, session_id)
        return super().delete_session(session_id, *args, **kwargs)

    def delete_sessions(self, session_ids: List[str], *args: Any, **kwargs: Any):
        self._controller_only("delete_sessions")
        for session_id in session_ids:
            self._require_binding(SESSION_RESOURCE, session_id)
        return super().delete_sessions(session_ids, *args, **kwargs)

    # -- run surface --------------------------------------------------------

    def upsert_run(
        self, run: Any, session_id: str, *args: Any, **kwargs: Any
    ) -> None:
        self._require_binding(SESSION_RESOURCE, session_id)
        run_id = _run_id_from_run(run)
        self._require_binding(RUN_RESOURCE, run_id, allow_create=True)
        return super().upsert_run(run, session_id, *args, **kwargs)

    def get_run(self, run_id: str, *args: Any, **kwargs: Any):
        self._require_binding(RUN_RESOURCE, run_id)
        return super().get_run(run_id, *args, **kwargs)

    def get_runs(self, *args: Any, **kwargs: Any):
        result = super().get_runs(*args, **kwargs)
        owned = {
            b.external_id
            for b in self._registry.list_bindings(
                self._security.tenant_id, RUN_RESOURCE
            )
        }
        if isinstance(result, tuple):
            rows, total = result
            rows = [r for r in rows if getattr(r, "run_id", None) in owned]
            return rows, len(rows)
        return [r for r in result if getattr(r, "run_id", None) in owned]

    def update_run_if_matches(
        self, run_id: str, session_id: str, *args: Any, **kwargs: Any
    ) -> bool:
        self._require_binding(RUN_RESOURCE, run_id)
        self._require_binding(SESSION_RESOURCE, session_id)
        return super().update_run_if_matches(run_id, session_id, *args, **kwargs)

    def update_run_in_session(
        self, session_id: str, run_id: str, *args: Any, **kwargs: Any
    ):
        self._require_binding(SESSION_RESOURCE, session_id)
        self._require_binding(RUN_RESOURCE, run_id)
        return super().update_run_in_session(
            session_id, run_id, *args, **kwargs
        )

    def append_run_to_session_if_absent(
        self, session_id: str, run_dict: Dict[str, Any], *args: Any, **kwargs: Any
    ):
        self._require_binding(SESSION_RESOURCE, session_id)
        run_id = _run_id_from_run(run_dict)
        self._require_binding(RUN_RESOURCE, run_id, allow_create=True)
        return super().append_run_to_session_if_absent(
            session_id, run_dict, *args, **kwargs
        )

    def delete_run(self, run_id: str, *args: Any, **kwargs: Any):
        self._controller_only("delete_run")
        self._require_binding(RUN_RESOURCE, run_id)
        return super().delete_run(run_id, *args, **kwargs)

    def delete_runs(self, run_ids: List[str], *args: Any, **kwargs: Any):
        self._controller_only("delete_runs")
        for run_id in run_ids:
            self._require_binding(RUN_RESOURCE, run_id)
        return super().delete_runs(run_ids, *args, **kwargs)

    # -- queue surface ------------------------------------------------------

    def enqueue_job(self, job: Dict[str, Any], *args: Any, **kwargs: Any):
        job_id = _job_id(job)
        session_id = job.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise AgnoTenantIsolationError("unbound_resource")
        self._require_binding(SESSION_RESOURCE, session_id)
        stamped = dict(job)
        stamped["user_id"] = self._security.tenant_id
        stamped["deployment_id"] = self._deployment_stamp(
            self._security.principal_id
        )
        payload = dict(stamped.get("payload") or {})
        payload["tenant_id"] = self._security.tenant_id
        stamped["payload"] = payload
        self._require_binding(JOB_RESOURCE, job_id, allow_create=True)
        return super().enqueue_job(stamped, *args, **kwargs)

    def claim_job(
        self,
        worker_id: str,
        lock_grace_seconds: int = 60,
        deployment_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        # worker_id is Agno's process-level claim identity (w1/w2); it is not
        # the registry principal_id.  Tenant identity comes from the context.
        # Caller deployment_id is ignored: the tenant-scoped stamp is the only
        # authority, preserving FOR UPDATE SKIP LOCKED / attempt fencing in
        # the framework-native super() call.
        claimed = super().claim_job(
            worker_id,
            lock_grace_seconds=lock_grace_seconds,
            deployment_id=self._deployment_stamp(self._security.principal_id),
        )
        if claimed is None:
            return None
        try:
            binding = self._require_binding(JOB_RESOURCE, claimed["id"])
        except AgnoTenantIsolationError as exc:
            self._audit_foreign_claim(claimed, exc.reason, binding=None)
            # Foreign claim is terminalized through the same fenced primitive.
            super().retry_or_fail_job(
                claimed["id"],
                worker_id,
                claimed.get("attempt", 1),
                error=exc.reason,
                retry_delay_seconds=30,
            )
            return None
        if binding.tenant_id != self._security.tenant_id or (
            self._run_id is not None and binding.run_id != self._run_id
        ):
            reason = "tenant_mismatch"
            self._audit_foreign_claim(claimed, reason, binding=binding)
            super().retry_or_fail_job(
                claimed["id"],
                worker_id,
                claimed.get("attempt", 1),
                error=reason,
                retry_delay_seconds=30,
            )
            return None
        return claimed

    def _audit_foreign_claim(
        self, job: Dict[str, Any], reason: str, *, binding: BindingRecord | None
    ) -> None:
        tenant = binding.tenant_id if binding is not None else self._security.tenant_id
        run_id = binding.run_id if binding is not None else None
        payload = {
            "tenant_id": tenant,
            "run_id": run_id,
            "job_id": job.get("id"),
            "attempted_tenant": self._security.tenant_id,
            "attempt": job.get("attempt"),
            "handling": "fenced_requeue_or_fail",
        }
        self._registry.append_audit_event(
            tenant_id=tenant,
            run_id=run_id,
            kind="queue_claim_foreign",
            payload=payload,
        )
        self._registry.append_audit_event(
            tenant_id=tenant,
            run_id=run_id,
            kind="security_rejected",
            payload={**payload, "layer": "L4", "reason": reason},
        )

    def get_job(self, job_id: str, *args: Any, **kwargs: Any):
        self._require_binding(JOB_RESOURCE, job_id)
        return super().get_job(job_id, *args, **kwargs)

    def list_jobs(self, *args: Any, **kwargs: Any):
        result = super().list_jobs(*args, **kwargs)
        owned = {
            b.external_id
            for b in self._registry.list_bindings(
                self._security.tenant_id, JOB_RESOURCE
            )
        }
        rows, total = result
        rows = [r for r in rows if r.get("id") in owned]
        return rows, len(rows)

    def complete_job(
        self, job_id: str, worker_id: str, attempt: int, status: str,
        error: Optional[str] = None,
    ) -> bool:
        self._require_binding(JOB_RESOURCE, job_id)
        return super().complete_job(
            job_id, worker_id, attempt, status, error=error
        )

    def retry_or_fail_job(
        self, job_id: str, worker_id: str, attempt: int, error: str,
        retry_delay_seconds: int = 30,
    ) -> Optional[str]:
        self._require_binding(JOB_RESOURCE, job_id)
        return super().retry_or_fail_job(
            job_id, worker_id, attempt, error,
            retry_delay_seconds=retry_delay_seconds,
        )

    def sweep_exhausted_jobs(
        self, lock_grace_seconds: int = 60, limit: int = 20
    ) -> List[Dict[str, Any]]:
        rows = super().sweep_exhausted_jobs(
            lock_grace_seconds=lock_grace_seconds, limit=limit
        )
        owned = {
            b.external_id
            for b in self._registry.list_bindings(
                self._security.tenant_id, JOB_RESOURCE
            )
        }
        return [r for r in rows if r.get("id") in owned]

    def acquire_sweep(
        self, job_id: str, worker_id: str, lock_grace_seconds: int = 60
    ) -> bool:
        self._require_binding(JOB_RESOURCE, job_id)
        return super().acquire_sweep(job_id, worker_id, lock_grace_seconds)

    def settle_swept_job(
        self, job_id: str, worker_id: str, status: str,
        error: Optional[str] = None,
    ) -> bool:
        self._require_binding(JOB_RESOURCE, job_id)
        return super().settle_swept_job(job_id, worker_id, status, error=error)

    def heartbeat_jobs(self, worker_id: str, job_ids: List[str]) -> int:
        for job_id in job_ids:
            self._require_binding(JOB_RESOURCE, job_id)
        return super().heartbeat_jobs(worker_id, job_ids)

    # -- controller-only bypass surface ------------------------------------

    def cancel_job(self, job_id: str) -> bool:
        self._controller_only("cancel_job")
        self._require_binding(JOB_RESOURCE, job_id)
        return super().cancel_job(job_id)

    def release_job(self, job_id: str, worker_id: str, attempt: int,
                    delay_seconds: int = 0) -> bool:
        self._controller_only("release_job")
        self._require_binding(JOB_RESOURCE, job_id)
        return super().release_job(job_id, worker_id, attempt, delay_seconds)

    def requeue_job(self, job_id: str) -> bool:
        self._controller_only("requeue_job")
        self._require_binding(JOB_RESOURCE, job_id)
        return super().requeue_job(job_id)

    def continue_job(self, job_id: str, continue_payload: Dict[str, Any]):
        self._controller_only("continue_job")
        self._require_binding(JOB_RESOURCE, job_id)
        return super().continue_job(job_id, continue_payload)

    def cleanup_jobs(self, older_than_seconds: int = 86400) -> int:
        self._controller_only("cleanup_jobs")
        return super().cleanup_jobs(older_than_seconds)


def build_tenant_aware_postgres_db(
    dsn: str,
    *,
    security: SecurityContext,
    registry: RunRegistry,
    run_id: str | None = None,
    db_schema: str = "agno_eval",
) -> TenantAwarePostgresDb:
    """Controlled factory: converts the harness DSN and performs bootstrap."""
    db_url = dsn.replace("postgresql://", "postgresql+psycopg://")
    db = TenantAwarePostgresDb(
        security=security, registry=registry, run_id=run_id,
        db_url=db_url, db_schema=db_schema,
    )
    db._get_table(table_type="sessions", create_table_if_not_found=True)
    db._get_table(table_type="runs", create_table_if_not_found=True)
    db._get_table(table_type="jobs", create_table_if_not_found=True)
    return db
