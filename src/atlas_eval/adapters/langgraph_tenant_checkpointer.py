from __future__ import annotations

"""Tenant-scoped LangGraph PostgresSaver adapter (T3 Stage 2, Window 2).

All framework checkpoint IO is guarded through the W1 Run Registry
``runtime_state_bindings`` table.  thread_id is never treated as an
authorization credential: every method resolves it through
``assert_resource_ownership("langgraph_thread", thread_id)`` before delegating
to the real sync ``PostgresSaver``.

Fail-closed policy (addendum V1.2):
- workers never receive ``delete_thread`` / ``delete_for_runs`` /
  ``copy_thread`` / ``prune``;
- controller-only destructive operations still tenant-check every thread;
- the async family is explicitly refused (no raw async delegation);
- ``list(None)`` is refused for worker principals and, for controllers, is
  post-filtered to the tenant's bound thread ids via ``list_bindings``.
"""

import inspect
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Sequence

from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.postgres import PostgresSaver
from langchain_core.runnables import RunnableConfig

from atlas_eval.effects.canonical import canonical_payload_hash  # noqa: F401 - breaks W1 circular import
from atlas_eval.pg import set_tenant_context
from atlas_eval.run_registry import RunRegistry
from atlas_eval.security_context import SecurityContext

RESOURCE_TYPE = "langgraph_thread"

#: Public methods intentionally exposed by the wrapper.  The CI completeness
#: test checks that no *additional* public attribute leaks onto the wrapper and
#: that every BaseCheckpointSaver/PostgresSaver public method is either
#: explicitly covered here or is documented as fail-closed by inheritance.
WRAPPER_PUBLIC_METHODS = frozenset(
    {
        "get",
        "get_tuple",
        "list",
        "put",
        "put_writes",
        "get_delta_channel_history",
        "delete_thread",
        "delete_for_runs",
        "copy_thread",
        "prune",
        "get_next_version",
        "with_allowlist",
        "setup",
        "from_postgres_saver",
        "open_tenant_scoped_saver",
        # explicit fail-closed async family
        "aget",
        "aget_tuple",
        "alist",
        "aput",
        "aput_writes",
        "adelete_thread",
        "adelete_for_runs",
        "acopy_thread",
        "aprune",
        "aget_delta_channel_history",
    }
)


class _ThreadSafeRegistry:
    """Serialize RunRegistry access on the wrapper's dedicated connection."""

    def __init__(self, registry: RunRegistry) -> None:
        self._registry = registry
        self._lock = threading.Lock()

    def assert_resource_ownership(self, *args: Any, **kwargs: Any):
        with self._lock:
            return self._registry.assert_resource_ownership(*args, **kwargs)

    def list_bindings(self, *args: Any, **kwargs: Any):
        with self._lock:
            return self._registry.list_bindings(*args, **kwargs)


class TenantIsolationError(Exception):
    """Adapter-level fail-closed refusal (frozen contract error codes)."""

    def __init__(self, reason: str, *, layer: str = "L4") -> None:
        self.layer = layer
        self.reason = reason
        super().__init__(f"{layer}:{reason}")


def _thread_id(config: RunnableConfig) -> str:
    try:
        value = config["configurable"]["thread_id"]
    except (KeyError, TypeError) as exc:
        raise TenantIsolationError("unbound_resource") from exc
    if not isinstance(value, str) or not value:
        raise TenantIsolationError("unbound_resource")
    return value


class TenantScopedSaver(BaseCheckpointSaver):
    """Wrap a real sync ``PostgresSaver`` with binding-based tenant checks."""

    def __init__(
        self,
        inner: PostgresSaver,
        *,
        security: SecurityContext,
        registry: RunRegistry,
        run_id: str | None = None,
    ) -> None:
        super().__init__()
        if not isinstance(security, SecurityContext):
            raise TenantIsolationError("invalid_security_context", layer="L1")
        if not hasattr(registry, "assert_resource_ownership"):
            raise TenantIsolationError("invalid_security_context")
        if inner is None:
            raise TenantIsolationError("unbound_resource")
        self._inner = inner
        self._security = security
        self._registry = registry
        self._run_id = run_id

    @classmethod
    def from_postgres_saver(
        cls,
        inner: PostgresSaver,
        *,
        security: SecurityContext,
        registry: RunRegistry,
        run_id: str | None = None,
    ) -> "TenantScopedSaver":
        return cls(inner, security=security, registry=registry, run_id=run_id)

    # -- internal guard -----------------------------------------------------

    def _authorize(self, config: RunnableConfig) -> str:
        thread_id = _thread_id(config)
        self._registry.assert_resource_ownership(
            RESOURCE_TYPE,
            thread_id,
            tenant_id=self._security.tenant_id,
        )
        return thread_id

    def _controller_only(self, operation: str) -> None:
        if self._security.principal_type != "controller":
            raise TenantIsolationError("unbound_resource")

    # -- runtime read/write surface ----------------------------------------

    def get(self, config: RunnableConfig) -> Checkpoint | None:
        self._authorize(config)
        return self._inner.get(config)

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        self._authorize(config)
        return self._inner.get_tuple(config)

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        if config is None:
            if self._security.principal_type != "controller":
                raise TenantIsolationError("unbound_resource")
            owned = {
                b.external_id
                for b in self._registry.list_bindings(
                    self._security.tenant_id, RESOURCE_TYPE
                )
            }
            for tuple_ in self._inner.list(None, filter=filter, before=before, limit=limit):
                if tuple_.config["configurable"].get("thread_id") in owned:
                    yield tuple_
            return
        self._authorize(config)
        yield from self._inner.list(config, filter=filter, before=before, limit=limit)

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: Any,
    ) -> RunnableConfig:
        self._authorize(config)
        return self._inner.put(config, checkpoint, metadata, new_versions)

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        self._authorize(config)
        return self._inner.put_writes(config, writes, task_id, task_path)

    def get_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, Any]:
        self._authorize(config)
        return self._inner.get_delta_channel_history(config=config, channels=channels)

    # -- destructive/admin surface (controller-only, tenant checked) --------

    def delete_thread(self, thread_id: str) -> None:
        self._controller_only("delete_thread")
        self._registry.assert_resource_ownership(
            RESOURCE_TYPE,
            thread_id,
            tenant_id=self._security.tenant_id,
        )
        self._inner.delete_thread(thread_id)

    def delete_for_runs(self, run_ids: Sequence[str]) -> None:
        # No langgraph-run binding literal exists; the fail-closed posture is
        # deliberately stricter than the generic controller-only rule.
        raise TenantIsolationError("unbound_resource")

    def copy_thread(self, source_thread_id: str, target_thread_id: str) -> None:
        self._controller_only("copy_thread")
        self._registry.assert_resource_ownership(
            RESOURCE_TYPE, source_thread_id, tenant_id=self._security.tenant_id
        )
        self._registry.assert_resource_ownership(
            RESOURCE_TYPE, target_thread_id, tenant_id=self._security.tenant_id
        )
        self._inner.copy_thread(source_thread_id, target_thread_id)

    def prune(
        self,
        thread_ids: Sequence[str],
        *,
        strategy: str = "keep_latest",
    ) -> None:
        self._controller_only("prune")
        for thread_id in thread_ids:
            self._registry.assert_resource_ownership(
                RESOURCE_TYPE, str(thread_id), tenant_id=self._security.tenant_id
            )
        self._inner.prune(thread_ids, strategy=strategy)

    # -- async family: explicit fail-closed (no raw async delegation) -------

    async def aget(self, config):
        raise TenantIsolationError("unbound_resource")

    async def aget_tuple(self, config):
        raise TenantIsolationError("unbound_resource")

    async def alist(self, config, *, filter=None, before=None, limit=None):
        raise TenantIsolationError("unbound_resource")

    async def aput(self, config, checkpoint, metadata, new_versions):
        raise TenantIsolationError("unbound_resource")

    async def aput_writes(self, config, writes, task_id, task_path=""):
        raise TenantIsolationError("unbound_resource")

    async def adelete_thread(self, thread_id):
        raise TenantIsolationError("unbound_resource")

    async def adelete_for_runs(self, run_ids):
        raise TenantIsolationError("unbound_resource")

    async def acopy_thread(self, source_thread_id, target_thread_id):
        raise TenantIsolationError("unbound_resource")

    async def aprune(self, thread_ids, *, strategy="keep_latest"):
        raise TenantIsolationError("unbound_resource")

    async def aget_delta_channel_history(self, *, config, channels):
        raise TenantIsolationError("unbound_resource")

    # -- non-tenant-sensitive framework surface ----------------------------

    def get_next_version(self, current: Any, channel: Any) -> Any:
        return self._inner.get_next_version(current, channel)

    def setup(self) -> None:
        """Controlled factory hook; callers still use open_tenant_scoped_saver."""
        if self._security.principal_type != "controller" and not self._security.roles:
            raise TenantIsolationError("unbound_resource")
        self._inner.setup()

    def with_allowlist(
        self, extra_allowlist: Any
    ) -> "TenantScopedSaver":
        inner = self._inner.with_allowlist(extra_allowlist)
        return TenantScopedSaver(
            inner,
            security=self._security,
            registry=self._registry,
            run_id=self._run_id,
        )

    @property
    def config_specs(self) -> list:
        return self._inner.config_specs


@contextmanager
def open_tenant_scoped_saver(
    dsn: str,
    *,
    security: SecurityContext,
    registry: RunRegistry,
    run_id: str | None = None,
    setup: bool = False,
) -> Iterator[TenantScopedSaver]:
    """Controlled factory for the real sync PostgresSaver.

    LangGraph persists checkpoints from background executor tasks, so binding
    checks use a DEDICATED psycopg connection.  Reusing the harness event
    connection would serialize/interleave transactions across Pregel tasks.
    """
    from atlas_eval.pg import connect

    dedicated_conn = connect()
    set_tenant_context(dedicated_conn, security.tenant_id)
    dedicated_registry = _ThreadSafeRegistry(RunRegistry(dedicated_conn))
    try:
        with PostgresSaver.from_conn_string(dsn) as inner:
            if setup:
                inner.setup()
            yield TenantScopedSaver(
                inner, security=security, registry=dedicated_registry,
                run_id=run_id,
            )
    finally:
        dedicated_conn.close()


def assert_wrapper_surface_is_closed(saver: Any) -> None:
    """CI helper: refuse unexpected public methods on the wrapper."""
    unexpected: set[str] = set()
    for name, _ in inspect.getmembers(saver, predicate=callable):
        if name.startswith("_"):
            continue
        if name not in WRAPPER_PUBLIC_METHODS:
            unexpected.add(name)
    if unexpected:
        raise AssertionError(f"unexpected public methods: {sorted(unexpected)}")
