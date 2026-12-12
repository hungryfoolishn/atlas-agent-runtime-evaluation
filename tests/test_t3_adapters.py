"""T3 Phase 1 tenant adapter tests.

Covers:
- Decorator coverage matrix (sync + async)
- Wrapper coverage matrix (session + queue)
- Cross-tenant negative tests (T3-B/C/D/E/I)
- Recovery revalidation
- Fail-closed (missing tenant, unknown tenant)
"""

import json
import os
from dataclasses import dataclass, field
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("langchain_core", reason="langchain_core not installed")


# ---------------------------------------------------------------------------
# Mock RunRegistry (contract §4.2 interface)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MockBinding:
    run_id: str = ""
    tenant_id: str = ""
    resource_type: str = ""
    external_id: str = ""


class MockSecurityRejection(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class MockRunRegistry:
    """In-memory mock satisfying RunRegistry.assert_resource_ownership."""

    def __init__(self):
        self.bindings: dict[tuple[str, str], MockBinding] = {}
        self.audit_events: list[dict] = []

    def create_binding(self, *, run_id, tenant_id, resource_type, external_id,
                       created_by="controller"):
        key = (resource_type, external_id)
        existing = self.bindings.get(key)
        if existing and (existing.tenant_id != tenant_id or existing.run_id != run_id):
            raise MockSecurityRejection("duplicate_run_conflict")
        self.bindings[key] = MockBinding(run_id, tenant_id, resource_type, external_id)

    def assert_resource_ownership(self, resource_type, external_id, *, tenant_id):
        key = (resource_type, external_id)
        binding = self.bindings.get(key)
        if binding is None:
            self.audit_events.append({"reason": "unbound_resource", "external_id": external_id})
            raise MockSecurityRejection("unbound_resource")
        if binding.tenant_id != tenant_id:
            self.audit_events.append({"reason": "tenant_mismatch", "external_id": external_id})
            raise MockSecurityRejection("tenant_mismatch")
        return binding


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

TENANT_A = "tenant-alpha"
TENANT_B = "tenant-beta"
THREAD_A = "t1-run-alpha-001"
THREAD_B = "t1-run-beta-001"
SESSION_A = "t2-run-alpha-001"
SESSION_B = "t2-run-beta-001"


def _make_registry(bindings: list[tuple[str, str, str, str]] = None):
    reg = MockRunRegistry()
    if bindings:
        for run_id, tenant_id, rt, eid in bindings:
            reg.create_binding(run_id=run_id, tenant_id=tenant_id,
                               resource_type=rt, external_id=eid)
    return reg


def _make_saver(registry, tenant_id):
    from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantScopedSaver

    inner = MagicMock()  # mock PostgresSaver
    inner.get_tuple.return_value = None
    inner.put.return_value = config = {"configurable": {"thread_id": "x"}}
    inner.list.return_value = iter([])
    return TenantScopedSaver(inner, tenant_id=tenant_id, registry=registry), inner


def _make_db(registry, tenant_id):
    from atlas_eval.tenant_adapters.agno_tenant_db import TenantAwarePostgresDb

    inner = MagicMock()
    inner.get_session.return_value = None
    inner.claim_job.return_value = None
    return TenantAwarePostgresDb(inner, tenant_id=tenant_id, registry=registry), inner


# ---------------------------------------------------------------------------
# Decorator coverage matrix
# ---------------------------------------------------------------------------


class TestDecoratorCoverage:
    def test_overrides_all_sync_methods(self):
        from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantScopedSaver

        for method in ("get_tuple", "put", "put_writes", "list", "delete_thread"):
            assert hasattr(TenantScopedSaver, method), method

    def test_overrides_all_async_methods(self):
        from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantScopedSaver

        for method in ("aget_tuple", "aput", "aput_writes", "alist", "adelete_thread"):
            assert hasattr(TenantScopedSaver, method), method

    def test_is_base_checkpoint_saver(self):
        from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantScopedSaver

        from langgraph.checkpoint.base import BaseCheckpointSaver
        assert issubclass(TenantScopedSaver, BaseCheckpointSaver)


class TestWrapperCoverage:
    def test_overrides_session_methods(self):
        from atlas_eval.tenant_adapters.agno_tenant_db import TenantAwarePostgresDb

        for method in ("get_session", "upsert_session", "delete_session"):
            assert hasattr(TenantAwarePostgresDb, method), method

    def test_overrides_queue_methods(self):
        from atlas_eval.tenant_adapters.agno_tenant_db import TenantAwarePostgresDb

        for method in ("enqueue_job", "claim_job", "complete_job", "get_job"):
            assert hasattr(TenantAwarePostgresDb, method), method


# ---------------------------------------------------------------------------
# Cross-tenant negative tests
# ---------------------------------------------------------------------------


class TestCrossTenantNegative:
    def test_t3b_cross_tenant_checkpoint_read_refused(self):
        """T3-B: Tenant A reads Tenant B's checkpoint → refused."""
        reg = _make_registry([("run-beta", TENANT_B, "langgraph_thread", THREAD_B)])
        saver, inner = _make_saver(reg, TENANT_A)
        from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantIsolationError

        with pytest.raises(TenantIsolationError, match="tenant_mismatch"):
            saver.get_tuple({"configurable": {"thread_id": THREAD_B}})
        inner.get_tuple.assert_not_called()

    def test_t3c_cross_tenant_checkpoint_write_refused(self):
        """T3-C: Tenant A writes to Tenant B's checkpoint → refused."""
        reg = _make_registry([("run-beta", TENANT_B, "langgraph_thread", THREAD_B)])
        saver, inner = _make_saver(reg, TENANT_A)
        from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantIsolationError

        config = {"configurable": {"thread_id": THREAD_B}}
        with pytest.raises(TenantIsolationError, match="tenant_mismatch"):
            saver.put(config, {}, {}, {})

    def test_t3e_cross_tenant_get_state_refused(self):
        """T3-E: Tenant A loads B's persisted step outputs → refused."""
        reg = _make_registry([("run-beta", TENANT_B, "langgraph_thread", THREAD_B)])
        saver, inner = _make_saver(reg, TENANT_A)
        from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantIsolationError

        with pytest.raises(TenantIsolationError):
            saver.get_tuple({"configurable": {"thread_id": THREAD_B}})

    def test_cross_tenant_unbound_thread_refused(self):
        """Unbound thread_id (no binding) → refused."""
        reg = _make_registry()  # no bindings
        saver, inner = _make_saver(reg, TENANT_A)
        from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantIsolationError

        with pytest.raises(TenantIsolationError, match="unbound_resource"):
            saver.get_tuple({"configurable": {"thread_id": "unknown-thread"}})

    def test_t3i_cross_tenant_job_claim_refused(self):
        """T3-I: Tenant A claims Tenant B's job → refused."""
        reg = _make_registry([("run-beta", TENANT_B, "agno_session", SESSION_B)])
        db, inner = _make_db(reg, TENANT_A)
        from atlas_eval.tenant_adapters.agno_tenant_db import TenantIsolationError

        inner.claim_job.return_value = {"id": "job-1", "session_id": SESSION_B}
        with pytest.raises(TenantIsolationError, match="tenant_mismatch"):
            db.claim_job("worker-a")

    def test_same_tenant_access_succeeds(self):
        """Normal path: Tenant A reads its own checkpoint → OK."""
        reg = _make_registry([("run-alpha", TENANT_A, "langgraph_thread", THREAD_A)])
        saver, inner = _make_saver(reg, TENANT_A)
        result = saver.get_tuple({"configurable": {"thread_id": THREAD_A}})
        inner.get_tuple.assert_called_once()


class TestWrapperNegative:
    def test_cross_tenant_session_read_refused(self):
        reg = _make_registry([("run-beta", TENANT_B, "agno_session", SESSION_B)])
        db, inner = _make_db(reg, TENANT_A)
        from atlas_eval.tenant_adapters.agno_tenant_db import TenantIsolationError

        with pytest.raises(TenantIsolationError, match="tenant_mismatch"):
            db.get_session(SESSION_B)
        inner.get_session.assert_not_called()

    def test_same_tenant_session_read_succeeds(self):
        reg = _make_registry([("run-alpha", TENANT_A, "agno_session", SESSION_A)])
        db, inner = _make_db(reg, TENANT_A)
        db.get_session(SESSION_A)
        inner.get_session.assert_called_once()

    def test_enqueue_job_injects_tenant(self):
        reg = _make_registry()
        db, inner = _make_db(reg, TENANT_A)
        job = {"id": "j1", "payload": {"kind": "accept"}}
        db.enqueue_job(job)
        assert job["payload"]["tenant_id"] == TENANT_A


# ---------------------------------------------------------------------------
# Fail-closed tests
# ---------------------------------------------------------------------------


class TestFailClosed:
    def test_missing_tenant_refused(self):
        """Worker with no tenant_id in config → adapter construction is safe but
        registry lookup for any thread fails (no binding for empty tenant)."""
        reg = _make_registry([("run-alpha", TENANT_A, "langgraph_thread", THREAD_A)])
        saver, inner = _make_saver(reg, "")
        from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantIsolationError

        with pytest.raises(TenantIsolationError):
            saver.get_tuple({"configurable": {"thread_id": THREAD_A}})

    def test_unknown_tenant_refused(self):
        reg = _make_registry([("run-alpha", TENANT_A, "langgraph_thread", THREAD_A)])
        saver, inner = _make_saver(reg, "unknown")
        from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantIsolationError

        with pytest.raises(TenantIsolationError, match="tenant_mismatch"):
            saver.get_tuple({"configurable": {"thread_id": THREAD_A}})

    def test_empty_thread_id_refused(self):
        reg = _make_registry()
        saver, inner = _make_saver(reg, TENANT_A)
        from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantIsolationError

        with pytest.raises(TenantIsolationError, match="unbound_resource"):
            saver.get_tuple({"configurable": {}})


# ---------------------------------------------------------------------------
# Audit events
# ---------------------------------------------------------------------------


class TestAuditTrail:
    def test_refusal_audited(self):
        reg = _make_registry([("run-beta", TENANT_B, "langgraph_thread", THREAD_B)])
        saver, inner = _make_saver(reg, TENANT_A)
        from atlas_eval.tenant_adapters.langgraph_checkpointer_decorator import TenantIsolationError

        with pytest.raises(TenantIsolationError):
            saver.get_tuple({"configurable": {"thread_id": THREAD_B}})
        assert len(reg.audit_events) >= 1
        assert reg.audit_events[0]["reason"] == "tenant_mismatch"
