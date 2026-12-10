from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from uuid import uuid4


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    BUDGET_EXCEEDED = "budget_exceeded"


@dataclass(frozen=True, slots=True)
class Principal:
    principal_id: str
    tenant_id: str
    roles: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class RunContext:
    run_id: str
    thread_id: str
    principal: Principal
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @classmethod
    def create(cls, principal: Principal) -> "RunContext":
        return cls(run_id=str(uuid4()), thread_id=str(uuid4()), principal=principal)


@dataclass(frozen=True, slots=True)
class EvalEvent:
    run_id: str
    tenant_id: str
    event_type: str
    occurred_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    step_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
