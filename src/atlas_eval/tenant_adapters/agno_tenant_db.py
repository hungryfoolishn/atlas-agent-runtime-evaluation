"""Tenant-Aware PostgresDb Wrapper for Agno.

Implements T3 Phase 0 W3 design per the frozen Phase 1 contract.
Wraps PostgresDb session/queue operations with tenant authorization.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .langgraph_checkpointer_decorator import TenantIsolationError

RESOURCE_TYPE = "agno_session"


class TenantAwarePostgresDb:
    """Wraps Agno PostgresDb; authorizes session/job operations."""

    def __init__(self, inner: Any, *, tenant_id: str, registry: Any,
                 run_id: str = ""):
        self._inner = inner
        self._tenant_id = tenant_id
        self._registry = registry
        self._run_id = run_id

    def _authorize_session(self, session_id: str, operation: str) -> None:
        try:
            self._registry.assert_resource_ownership(
                RESOURCE_TYPE, session_id, tenant_id=self._tenant_id
            )
        except Exception as exc:
            reason = getattr(exc, "reason", "unbound_resource")
            raise TenantIsolationError(reason, layer="run_registry",
                detail=f"{operation} session={session_id}") from exc

    def _authorize_job(self, job_id: str, operation: str) -> None:
        try:
            self._registry.assert_resource_ownership(
                "agno_job", job_id, tenant_id=self._tenant_id
            )
        except Exception as exc:
            reason = getattr(exc, "reason", "unbound_resource")
            raise TenantIsolationError(reason, layer="run_registry",
                detail=f"{operation} job={job_id}") from exc

    # -- Session operations --

    def get_session(self, session_id: str, **kwargs) -> Any:
        self._authorize_session(session_id, "get_session")
        return self._inner.get_session(session_id, **kwargs)

    def upsert_session(self, session: Any, **kwargs) -> Any:
        sid = getattr(session, "session_id", None) or (
            session.get("session_id") if isinstance(session, dict) else None)
        if sid:
            self._authorize_session(str(sid), "upsert_session")
        return self._inner.upsert_session(session, **kwargs)

    def delete_session(self, session_id: str, **kwargs) -> bool:
        self._authorize_session(session_id, "delete_session")
        return self._inner.delete_session(session_id, **kwargs)

    # -- Durable queue operations --

    def enqueue_job(self, job: Dict[str, Any], **kwargs) -> Dict[str, Any]:
        # Inject tenant_id into job payload for binding
        payload = job.get("payload") or {}
        payload.setdefault("tenant_id", self._tenant_id)
        job["payload"] = payload
        return self._inner.enqueue_job(job, **kwargs)

    def claim_job(self, worker_id: str, **kwargs) -> Optional[Dict[str, Any]]:
        claimed = self._inner.claim_job(worker_id, **kwargs)
        if claimed is not None:
            session_id = claimed.get("session_id")
            if session_id:
                self._authorize_session(str(session_id), "claim_job")
        return claimed

    def complete_job(self, job_id: str, worker_id: str, attempt: int,
                     status: str, error: Optional[str] = None) -> bool:
        self._authorize_job(job_id, "complete_job")
        return self._inner.complete_job(job_id, worker_id, attempt, status, error)

    def get_job(self, job_id: str, **kwargs) -> Optional[Dict[str, Any]]:
        self._authorize_job(job_id, "get_job")
        return self._inner.get_job(job_id, **kwargs)

    def retry_or_fail_job(self, job_id: str, worker_id: str, attempt: int,
                          error: Optional[str] = None, **kwargs) -> bool:
        self._authorize_job(job_id, "retry_or_fail_job")
        return self._inner.retry_or_fail_job(job_id, worker_id, attempt, error, **kwargs)

    # -- Pass-through (Controller/admin only) --

    def sweep_exhausted_jobs(self, **kwargs) -> List[Dict[str, Any]]:
        return self._inner.sweep_exhausted_jobs(**kwargs)

    def settle_swept_job(self, job_id: str, **kwargs) -> bool:
        return self._inner.settle_swept_job(job_id, **kwargs)

    def __getattr__(self, name: str) -> Any:
        """Delegate all other attributes to the inner PostgresDb."""
        return getattr(self._inner, name)
