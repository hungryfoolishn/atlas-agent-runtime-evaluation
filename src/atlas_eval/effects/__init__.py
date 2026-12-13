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
    "EffectAuthorizationError",
    "CRASH_HOOK_ENV",
    "canonical_json",
    "canonical_payload_hash",
]

# LAZY service exports (PEP 562). ``.service`` imports the storage layer
# (atlas_eval.effect_ledger), which itself imports atlas_eval.security_context
# -> effects.canonical; eager import here created a cycle
# (effect_ledger -> security_context -> effects.__init__ -> .service ->
# effect_ledger, mid-import ImportError). ``from atlas_eval.effects import X``
# keeps working via module-level __getattr__; canonical helpers above stay
# eagerly importable because canonical.py has no storage-layer dependency.
_LAZY_SERVICE_EXPORTS = {
    "CRASH_HOOK_ENV": "service",
    "LEGAL_TRANSITIONS": "service",
    "EffectConflictError": "service",
    "EffectConcurrencyError": "service",
    "EffectError": "service",
    "EffectExecutionContext": "service",
    "EffectExecutionError": "service",
    "EffectAuthorizationError": "service",
    "EffectLockTimeoutError": "service",
    "EffectProtocolError": "service",
    "EffectRejectedSignal": "service",
    "EffectResult": "service",
    "EffectService": "service",
    "EffectStatus": "service",
    "EffectUnknownError": "service",
    "EffectVerifier": "service",
    "SimulatedJournalVerifier": "service",
    "VerificationOutcome": "service",
    "make_simulated_executor": "service",
    "validate_transition": "service",
}


def __getattr__(name: str):
    module_name = _LAZY_SERVICE_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(
            f"module {__name__!r} has no attribute {name!r}"
        )
    import importlib

    value = getattr(importlib.import_module(f"{__name__}.{module_name}"), name)
    globals()[name] = value  # cache for subsequent accesses
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_SERVICE_EXPORTS))
