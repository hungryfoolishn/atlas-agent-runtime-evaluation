"""Atlas Effect Protocol V1 — unified entry point for business side effects.

This package is the ONLY sanctioned entry point for business side effects
in the Atlas evaluation harness. Both runtime candidates (DeepAgents/LangGraph
and Agno) must call :class:`EffectService`; neither may implement its own
ledger queries or commits.

FORBIDDEN USAGE (enforced where cheap; otherwise by review):

1. Random per-call idempotency keys (``uuid4``, timestamps) inside tools.
2. Direct INSERT/UPDATE against ``atlas_eval.effect_ledger`` from runtime
   code; only :mod:`atlas_eval.effect_ledger` (storage layer) touches it.
3. Calling :class:`EffectService` on a connection that participates in an
   outer application transaction (guarded at call time), or on the shared
   harness/event connection (``ctx.conn``). Worker paths MUST obtain the
   service via ``EffectService.for_worker(...)`` (dedicated, service-owned
   connection) or an equivalent service instance built on its own
   connection.
4. Ledger access, audit writes or transaction commits inside
   ``effect_executor`` callbacks. Executors run strictly OUTSIDE any open
   service transaction; the service-provided simulated executor writes the
   journal WITHOUT committing, and the write becomes durable atomically
   with the terminal transition (outbox pattern).
5. ``crash_hook`` injection outside test environments (gated by
   ``ATLAS_EVAL_ALLOW_CRASH_HOOKS=1``).
6. Reusing one idempotency_key with different payloads (raises
   :class:`EffectConflictError`).
7. Automatic UNKNOWN -> PENDING retry. UNKNOWN is only ever resolved by
   :meth:`EffectService.reconcile`.

See docs/t2/T2_EFFECT_PROTOCOL_V1.md (frozen).
"""

from .canonical import canonical_json, canonical_payload_hash
from .service import (
    CRASH_HOOK_ENV,
    LEGAL_TRANSITIONS,
    EffectConflictError,
    EffectConcurrencyError,
    EffectError,
    EffectExecutionContext,
    EffectExecutionError,
    EffectLockTimeoutError,
    EffectProtocolError,
    EffectRejectedSignal,
    EffectResult,
    EffectService,
    EffectStatus,
    EffectUnknownError,
    EffectVerifier,
    SimulatedJournalVerifier,
    VerificationOutcome,
    make_simulated_executor,
    validate_transition,
)

__all__ = [
    "EffectStatus",
    "LEGAL_TRANSITIONS",
    "validate_transition",
    "EffectResult",
    "EffectExecutionContext",
    "EffectService",
    "EffectVerifier",
    "VerificationOutcome",
    "SimulatedJournalVerifier",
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
