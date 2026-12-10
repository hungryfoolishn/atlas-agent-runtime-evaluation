from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from atlas_eval.models import RunContext


class CapabilityStatus(StrEnum):
    NATIVE = "native"
    HARNESS_SHIM = "harness_shim"
    UNSUPPORTED = "unsupported"
    NOT_EVALUATED = "not_evaluated"


@dataclass(frozen=True, slots=True)
class Capability:
    name: str
    status: CapabilityStatus
    evidence: str = ""


@dataclass(frozen=True, slots=True)
class CandidateRun:
    candidate: str
    run_id: str
    native_execution_id: str | None
    metadata: dict[str, Any]


@runtime_checkable
class CandidateAdapter(Protocol):
    """Adapter contract. Implementations must expose, not conceal, harness shims."""

    name: str

    def start(self, context: RunContext, scenario: dict[str, Any]) -> CandidateRun:
        """Start a candidate execution and return its durable execution identity."""
        ...

    def resume(self, context: RunContext, execution: CandidateRun) -> CandidateRun:
        """Resume an existing execution after worker restart."""
        ...

    def capabilities(self) -> list[Capability]:
        """Declare native, shimmed, unsupported, and unevaluated capabilities."""
        ...

    def close(self) -> None:
        """Release adapter-owned resources."""
        ...
