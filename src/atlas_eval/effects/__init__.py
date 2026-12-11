"""Atlas Effect Protocol V1 — unified entry point (Phase 0 interface skeleton).

This package is the ONLY sanctioned entry point for business side effects in
the Atlas evaluation harness. Both runtime candidates (DeepAgents/LangGraph
and Agno) must call :class:`EffectService`; neither may implement its own
ledger queries or commits.

FORBIDDEN USAGE (enforced by review; the service layer will add runtime
guards in the implementation commit):

1. Random per-call idempotency keys (``uuid4``, timestamps) inside tools.
2. Direct INSERT/UPDATE against ``atlas_eval.effect_ledger`` from runtime
   code; only :mod:`atlas_eval.effect_ledger` (storage layer) touches it.
3. Calling :class:`EffectService` on a connection that participates in an
   outer application transaction. The service requires an exclusive
   connection and owns its own phase transactions.
4. Database commits, ledger access or further side effects inside
   ``effect_executor`` callbacks. Executors run strictly OUTSIDE any open
   transaction and must return a JSON-serializable dict.
5. ``crash_hook`` injection outside test environments (gated by
   ``ATLAS_EVAL_ALLOW_CRASH_HOOKS=1``).
6. Reusing one idempotency_key with different payloads (raises
   :class:`EffectConflictError`).
7. Automatic UNKNOWN -> PENDING retry. UNKNOWN is only ever resolved by
   :meth:`EffectService.reconcile`.

Status: SKELETON. Signatures, state machine and canonical hash are frozen;
method bodies raise NotImplementedError until the Phase 0 implementation
commit. See docs/t2/T2_EFFECT_PROTOCOL_V1.md.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Callable, Protocol

from .canonical import canonical_json, canonical_payload_hash

__all__ = [
    "EffectStatus",
    "LEGAL_TRANSITIONS",
    "validate_transition",
    "EffectResult",
    "EffectExecutionContext",
    "EffectService",
    "EffectVerifier",
    "VerificationOutcome",
    "make_simulated_executor",
    "EffectError",
    "EffectProtocolError",
    "EffectConflictError",
    "EffectUnknownError",
    "EffectLockTimeoutError",
    "EffectConcurrencyError",
    "EffectRejectedSignal",
    "EffectExecutionError",
    "CRASH_HOOK_ENV",
    "canonical_json",
    "canonical_payload_hash",
]


# ---------------------------------------------------------------------------
# Canonical payload hash (frozen; single implementation)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Status machine
# ---------------------------------------------------------------------------


class EffectStatus(StrEnum):
    PENDING = "PENDING"
    COMMITTED = "COMMITTED"
    UNKNOWN = "UNKNOWN"
    REJECTED = "REJECTED"


#: (from_status, to_status) pairs; None means "no row yet" (fresh claim).
#: COMMITTED and REJECTED are terminal. There is deliberately NO generic
#: (UNKNOWN, PENDING) retry path: UNKNOWN may only move to PENDING through
#: a reconciliation that CONFIRMED the effect was never committed, with the
#: re-execution performed inline inside the same reconcile() call.
LEGAL_TRANSITIONS: frozenset[tuple[str | None, str]] = frozenset(
    {
        (None, EffectStatus.PENDING),          # fresh claim (INSERT)
        (EffectStatus.PENDING, EffectStatus.PENDING),   # expired-claim steal (epoch + 1, new token)
        (EffectStatus.PENDING, EffectStatus.COMMITTED),  # owner token + epoch match, executor succeeded
        (EffectStatus.PENDING, EffectStatus.REJECTED),   # owner token, executor raised EffectRejectedSignal
        (EffectStatus.PENDING, EffectStatus.UNKNOWN),    # owner token, executor failed / result unconfirmable
        (EffectStatus.UNKNOWN, EffectStatus.COMMITTED),  # reconciliation confirmed committed
        (EffectStatus.UNKNOWN, EffectStatus.PENDING),    # reconciliation confirmed NOT committed + inline executor supplied
        (EffectStatus.UNKNOWN, EffectStatus.UNKNOWN),    # reconciliation could not confirm
    }
)

_TERMINAL_STATUSES = frozenset(
    {EffectStatus.COMMITTED, EffectStatus.REJECTED}
)


def validate_transition(from_status: str | None, to_status: str) -> None:
    """Raise ValueError when (from_status, to_status) is not frozen-legal."""
    if (from_status, to_status) not in LEGAL_TRANSITIONS:
        raise ValueError(
            f"illegal effect status transition {from_status!r} -> {to_status!r}"
        )


# ---------------------------------------------------------------------------
# Data contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EffectExecutionContext:
    """Read-only context handed to effect_executor callbacks."""

    tenant_id: str
    run_id: str
    action: str
    resource_id: str
    idempotency_key: str
    payload_hash: str
    operation_id: str | None
    effect_id: str
    owner_token: str
    fencing_token: int  # claim_epoch, monotonic per effect row


@dataclass(frozen=True)
class EffectResult:
    """Uniform result of an execute_effect / reconcile / lookup call."""

    effect_id: str | None
    status: str  # EffectStatus value
    replayed: bool
    payload_hash: str
    result: dict | None
    operation_id: str | None = None
    fencing_token: int | None = None
    reconciled: bool = False


EffectExecutor = Callable[[dict, EffectExecutionContext], dict]
CrashHook = Callable[[str], None]


class VerificationOutcome:
    """Return value of an EffectVerifier.

    state: "confirmed_committed" | "confirmed_not_committed" | "unconfirmed"
    result: recovered result when state == "confirmed_committed".
    """

    CONFIRMED_COMMITTED = "confirmed_committed"
    CONFIRMED_NOT_COMMITTED = "confirmed_not_committed"
    UNCONFIRMED = "unconfirmed"

    def __init__(self, state: str, result: dict | None = None) -> None:
        if state not in (
            self.CONFIRMED_COMMITTED,
            self.CONFIRMED_NOT_COMMITTED,
            self.UNCONFIRMED,
        ):
            raise ValueError(f"unknown verification state {state!r}")
        self.state = state
        self.result = result


class EffectVerifier(Protocol):
    """Verification adapter used by reconcile().

    The default implementation reads ``atlas_eval.simulated_effect_journal``.
    Future external-supplier adapters implement the same protocol WITHOUT
    performing any mutation; verification must be read-only.
    """

    def verify(self, effect_row: dict) -> VerificationOutcome: ...


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class EffectError(RuntimeError):
    """Base class for all Effect Protocol errors."""


class EffectProtocolError(EffectError):
    """Malformed request (bad key, caller payload_hash != canonical hash,
    cross-tenant access). Refused BEFORE any row is created."""


class EffectConflictError(EffectError):
    """Same idempotency_key already bound to a different action /
    payload_hash. The existing row is never mutated."""

    def __init__(self, message: str, *, stored: dict | None = None) -> None:
        super().__init__(message)
        self.stored = stored


class EffectUnknownError(EffectError):
    """Row is UNKNOWN; blind retry is forbidden. Run reconciliation."""


class EffectLockTimeoutError(EffectError):
    """Row lock wait exceeded the configured lock_timeout during claim
    steal or transition."""


class EffectConcurrencyError(EffectError):
    """A fenced transition lost its token/epoch match; the row was
    concurrently reclaimed or advanced. Caller must re-read state."""


class EffectRejectedSignal(Exception):
    """Raised by effect_executor to persist a REJECTED refusal outcome
    (e.g. business-level denial). Bound to the key + payload_hash."""


class EffectExecutionError(EffectError):
    """Executor raised an unexpected error; the row was moved to UNKNOWN
    and the original exception is available as __cause__."""


CRASH_HOOK_ENV = "ATLAS_EVAL_ALLOW_CRASH_HOOKS"


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class EffectService:
    """Unified effect entry point for both runtime candidates.

    Transaction design (frozen):

    - Storage layer (``atlas_eval.effect_ledger.EffectLedger``) NEVER commits.
    - EffectService owns exactly three phase transactions on its exclusive
      connection: T1 after the PENDING claim, T2 after the terminal
      transition (COMMITTED / REJECTED / UNKNOWN), T3 after each
      reconciliation transition.
    - ``effect_executor`` runs strictly between T1 and T2, outside any open
      transaction.
    - ``crash_hook`` (test-only) may be invoked at: ``after_claim``,
      ``after_execute``, ``before_terminal_commit``, ``after_terminal_commit``.
      Injection is refused unless ``ATLAS_EVAL_ALLOW_CRASH_HOOKS=1``.
    """

    def __init__(
        self,
        conn: Any,
        *,
        claim_ttl_seconds: float = 60.0,
        lock_timeout_seconds: float = 5.0,
    ) -> None:
        self.conn = conn
        self.claim_ttl_seconds = claim_ttl_seconds
        self.lock_timeout_seconds = lock_timeout_seconds

    def execute_effect(
        self,
        *,
        principal: Any,
        run_id: str,
        action: str,
        resource_id: str,
        payload: dict,
        idempotency_key: str | None = None,
        payload_hash: str | None = None,
        effect_executor: EffectExecutor | None = None,
        crash_hook: CrashHook | None = None,
        operation_id: str | None = None,
        claim_ttl_seconds: float | None = None,
    ) -> EffectResult:
        """Execute or replay one business effect.

        - ``tenant_id`` is taken from ``principal.tenant_id``; tools never
          pass tenant ids directly.
        - ``idempotency_key`` defaults to ``f"{tenant_id}:{action}:{resource_id}"``
          and MUST be stable across worker restarts and tool-call replays.
        - ``payload_hash``, when supplied, is VERIFIED against
          ``canonical_payload_hash(payload)``; a mismatch is refused before
          any row is created (EffectProtocolError, audit ``effect_rejected``).
        - Existing COMMITTED row with matching action + hash: return the
          ORIGINAL persisted result (replayed=True, audit
          ``effect_replayed``). Existing row with different action/hash:
          EffectConflictError + audit ``effect_conflict``.
        - Existing PENDING row with a live claim: observable
          ``EffectResult(status=PENDING, replayed=False)``; no execution.
          Expired claim: steal (claim_epoch + 1, new owner token, audit
          ``effect_reclaimed``) then execute.
        - Existing UNKNOWN row: EffectUnknownError + audit ``effect_unknown``.
        - Fresh key: INSERT status=PENDING (T1, audit ``effect_created``),
          run executor, then fenced transition to COMMITTED (T2, audit
          ``effect_committed``) / REJECTED (audit ``effect_rejected``) /
          UNKNOWN (audit ``effect_unknown``) and raise EffectExecutionError.
        """
        raise NotImplementedError("Phase 0 implementation pending")

    def reconcile(
        self,
        *,
        principal: Any,
        idempotency_key: str,
        verifier: EffectVerifier | None = None,
        effect_executor: EffectExecutor | None = None,
    ) -> EffectResult:
        """Resolve an UNKNOWN effect through read-only verification.

        - confirmed_committed: fenced-free transition UNKNOWN -> COMMITTED
          (T3, audit ``effect_reconciled``); original result restored.
        - confirmed_not_committed: only legal re-execution path; requires
          ``effect_executor`` in the SAME call; UNKNOWN -> PENDING with a
          fresh claim, then inline execution (audits ``effect_reconciled``
          then ``effect_committed``). Without an executor the row stays
          UNKNOWN.
        - unconfirmed: row stays UNKNOWN (audit ``effect_unknown``).
        """
        raise NotImplementedError("Phase 0 implementation pending")

    def lookup(
        self,
        *,
        principal: Any,
        idempotency_key: str,
    ) -> EffectResult | None:
        """Read-only lookup; returns None for unknown keys. Cross-tenant
        access raises EffectProtocolError."""
        raise NotImplementedError("Phase 0 implementation pending")


def make_simulated_executor(result: dict) -> EffectExecutor:
    """Factory for the SIMULATED business effect executor.

    The returned executor appends one row to
    ``atlas_eval.simulated_effect_journal`` (the authoritative record of the
    simulated business side effect) and returns *result*. It performs no
    other IO and never touches the ledger tables.
    """
    raise NotImplementedError("Phase 0 implementation pending")
