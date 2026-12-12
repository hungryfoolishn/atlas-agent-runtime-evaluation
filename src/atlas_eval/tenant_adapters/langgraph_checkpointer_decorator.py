"""Tenant-Aware Checkpointer Decorator for LangGraph PostgresSaver.

Implements T3 Phase 0 W2 design (Approach A) per the frozen Phase 1 contract.
Wraps PostgresSaver with per-call authorization via runtime_state_bindings.
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Iterator, Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)


class TenantIsolationError(Exception):
    def __init__(self, reason: str, *, layer: str = "adapter", detail: str = ""):
        self.reason = reason
        self.layer = layer
        self.detail = detail
        super().__init__(f"[{layer}] {reason}" + (f": {detail}" if detail else ""))


class TenantScopedSaver(BaseCheckpointSaver):
    """Wraps PostgresSaver; every method authorizes before delegating."""

    def __init__(self, inner: Any, *, tenant_id: str, registry: Any):
        super().__init__()
        self._inner = inner
        self._tenant_id = tenant_id
        self._registry = registry

    def _authorize(self, config: RunnableConfig | None, operation: str) -> None:
        if config is None:
            return
        thread_id = config.get("configurable", {}).get("thread_id")
        if not thread_id:
            raise TenantIsolationError("unbound_resource", detail="missing thread_id")
        try:
            self._registry.assert_resource_ownership(
                "langgraph_thread", str(thread_id), tenant_id=self._tenant_id
            )
        except Exception as exc:
            reason = getattr(exc, "reason", "unbound_resource")
            raise TenantIsolationError(reason, layer="run_registry",
                detail=f"{operation} thread={thread_id}") from exc

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        self._authorize(config, "get_tuple")
        return self._inner.get_tuple(config)

    def put(self, config, checkpoint, metadata, new_versions) -> RunnableConfig:
        self._authorize(config, "put")
        return self._inner.put(config, checkpoint, metadata, new_versions)

    def put_writes(self, config, writes, task_id, task_path="") -> None:
        self._authorize(config, "put_writes")
        return self._inner.put_writes(config, writes, task_id, task_path)

    def list(self, config, *, filter=None, before=None, limit=None):
        if config is not None:
            self._authorize(config, "list")
            yield from self._inner.list(config, filter=filter, before=before, limit=limit)

    def delete_thread(self, thread_id: str) -> None:
        self._authorize({"configurable": {"thread_id": thread_id}}, "delete_thread")
        return self._inner.delete_thread(thread_id)

    def setup(self) -> None:
        return self._inner.setup()

    async def aget_tuple(self, config):
        self._authorize(config, "aget_tuple")
        return await self._inner.aget_tuple(config)

    async def aput(self, config, checkpoint, metadata, new_versions):
        self._authorize(config, "aput")
        return await self._inner.aput(config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        self._authorize(config, "aput_writes")
        return await self._inner.aput_writes(config, writes, task_id, task_path)

    async def alist(self, config, *, filter=None, before=None, limit=None):
        if config is not None:
            self._authorize(config, "alist")
            async for tup in self._inner.alist(config, filter=filter, before=before, limit=limit):
                yield tup

    async def adelete_thread(self, thread_id):
        self._authorize({"configurable": {"thread_id": thread_id}}, "adelete_thread")
        return await self._inner.adelete_thread(thread_id)
