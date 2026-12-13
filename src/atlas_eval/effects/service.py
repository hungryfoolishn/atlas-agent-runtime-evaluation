"""EffectService implementation (Effect Protocol V1, frozen).

Split from __init__ for readability; the public API remains
``atlas_eval.effects.EffectService``. See docs/t2/T2_EFFECT_PROTOCOL_V1.md.
"""

from __future__ import annotations

import functools
import inspect
import json
import os
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Callable, Protocol

from ..effect_ledger import EffectLedger
from ..pg import RLS_TENANT_GUC, HARNESS_SCHEMA
from .canonical import canonical_json, canonical_payload_hash

try:  # psycopg is a runtime dependency; keep import failures diagnosable
    import psycopg
except ImportError:  # pragma: no cover - environments without psycopg
    psycopg = None  # type: ignore[assignment]

CRASH_HOOK_ENV = "ATLAS_EVAL_ALLOW_CRASH_HOOKS"

_NO_HOOK: CrashHook = lambda point: None  # noqa: E731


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
        (None, EffectStatus.PENDING),                    # fresh claim (INSERT)
        (EffectStatus.PENDING, EffectStatus.PENDING),    # expired-claim steal (epoch + 1, new token)
        (EffectStatus.PENDING, EffectStatus.COMMITTED),  # owner token + epoch match, executor succeeded
        (EffectStatus.PENDING, EffectStatus.REJECTED),   # owner token, executor raised EffectRejectedSignal
        (EffectStatus.PENDING, EffectStatus.UNKNOWN),    # owner token, executor failed / result unconfirmable
        (EffectStatus.UNKNOWN, EffectStatus.COMMITTED),  # reconciliation confirmed committed
        (EffectStatus.UNKNOWN, EffectStatus.PENDING),    # reconciliation confirmed NOT committed + inline executor supplied
        (EffectStatus.UNKNOWN, EffectStatus.UNKNOWN),    # reconciliation could not confirm
    }
)

_TERMINAL_STATUSES = frozenset({EffectStatus.COMMITTED, EffectStatus.REJECTED})


def validate_transition(from_status: str | None, to_status: str) -> None:
    """Raise ValueError when (from_status, to_status) is not frozen-legal."""
    if (from_status, to_status) not in LEGAL_TRANSITIONS:
        raise ValueError(
            f"illegal effect status transition {from_status!r} -> {to_status!r}"
        )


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

    Verifiers are READ-ONLY and never mutate state. The default
    implementation reads ``atlas_eval.simulated_effect_journal``. Future
    external-supplier adapters implement the same protocol.
    """

    def verify(self, effect_row: dict) -> VerificationOutcome: ...


class SimulatedJournalVerifier:
    """Default reconciliation verifier for simulated business effects.

    A journal row carrying the CURRENT claim_epoch means the winning claim
    executed the simulated effect -> confirmed_committed. Journal rows from
    older epochs are evidence of discarded attempts (stale worker) and do
    NOT count. No journal row at all means the effect never happened.
    """

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def verify(self, effect_row: dict) -> VerificationOutcome:
        # Tenant-mandatory reconcile read (T3-R-010): journal rows are
        # filtered by the effect row's OWN tenant, never by effect_id alone.
        tenant_id = effect_row.get("tenant_id")
        if (
            not isinstance(tenant_id, str)
            or not tenant_id.strip()
            or tenant_id.strip().lower() == "unknown"
        ):
            raise EffectProtocolError(
                "effect_row must carry a non-empty tenant_id (tenant-mandatory "
                "reconcile read)"
            )
        # Verified resource tenant (the row came from a tenant-scoped ledger
        # read): set the RLS context transaction-scoped for this read.
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config(%s, %s, true)",
                (RLS_TENANT_GUC, tenant_id),
            )
            with self.conn.cursor() as cur:
                cur.execute(
                    f"SELECT claim_epoch, result_json "
                    f"FROM {HARNESS_SCHEMA}.simulated_effect_journal "
                    f"WHERE effect_id=%s AND tenant_id=%s ORDER BY id",
                    (effect_row["effect_id"], tenant_id),
                )
                rows = cur.fetchall()
        current = [r for r in rows if int(r[0]) == effect_row["claim_epoch"]]
        if current:
            result = current[-1][1]
            if not isinstance(result, dict):
                result = json.loads(result)
            return VerificationOutcome(
                VerificationOutcome.CONFIRMED_COMMITTED, result=result
            )
        return VerificationOutcome(VerificationOutcome.CONFIRMED_NOT_COMMITTED)


class EffectError(RuntimeError):
    """Base class for all Effect Protocol errors."""


class EffectProtocolError(EffectError):
    """Malformed request (bad key, caller payload_hash != canonical hash,
    cross-tenant access, misuse of the service connection). Refused BEFORE
    any row is created."""


class EffectConflictError(EffectError):
    """Same idempotency_key already bound to a different action /
    payload_hash / resource_id. The existing row is never mutated."""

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


class EffectAuthorizationError(EffectError):
    """T5 approval enforcement refused the effect path (fail closed)."""


class _FreshClaimLost(Exception):
    """Internal marker for a fresh-claim race lost after approval consumption.

    The surrounding phase transaction rolls back, so a consumed approval is
    never left behind without its bound PENDING effect row.
    """


def _public_exit(fn):
    """Public-method exit discipline for EffectService.

    - Normal exit: commit any implicit READ transaction opened by storage
      reads, so the exclusive connection is left IDLE.
    - Escaping exception: ROLLBACK, discarding executor-side uncommitted
      writes (e.g. the simulated journal row of a crashed attempt). All
      service phase transitions are already committed (or rolled back) by
      _run_phase before the exception can escape, so this rollback can
      never discard a durable protocol transition.
    """
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            result = fn(self, *args, **kwargs)
        except BaseException:
            if not self._closed:
                try:
                    self.conn.rollback()
                except Exception:  # pragma: no cover - broken connection
                    pass
            raise
        if not self._closed and self._in_transaction(self.conn):
            # end implicit READ transactions opened by storage reads so the
            # exclusive connection is left IDLE after every public call
            self.conn.commit()
        return result
    return wrapper


class _TenantScopedLedger(EffectLedger):
    """T3 Phase 1 hardening of the storage layer used BY EffectService (FC-7).

    Same non-committing storage discipline as EffectLedger; the differences:

    - Every UPDATE (fenced transition / reconciliation transition) filters
      ``AND tenant_id=%s`` in addition to effect_id (T3-R-007).
    - Audit writes carry the tenant_id/run_id COLUMNS as well as the payload
      keys (M5 dual-write) and refuse a missing tenant (fail-closed).
    - Simulated-journal reads can be tenant-filtered (T3-R-010).

    The legacy EffectLedger class is untouched for preflight/legacy callers;
    audit_events is additionally protected by the M5 write-time trigger in
    pg.py.
    """

    def insert_audit(self, kind: str, payload: dict) -> None:
        tenant_id = payload.get("tenant_id")
        if (
            not isinstance(tenant_id, str)
            or not tenant_id.strip()
            or tenant_id.strip().lower() == "unknown"
        ):
            raise EffectProtocolError(
                "audit payload must carry a non-empty tenant_id (fail-closed)"
            )
        run_id = payload.get("run_id")
        merged = dict(payload)
        merged["tenant_id"] = tenant_id
        if run_id is not None:
            merged.setdefault("run_id", run_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {HARNESS_SCHEMA}.audit_events"
                f"(kind, payload_json, tenant_id, run_id) VALUES (%s,%s,%s,%s)",
                (kind, json.dumps(merged, default=str), tenant_id, run_id),
            )

    def fenced_transition(
        self,
        *,
        effect_id: str,
        from_status: str,
        to_status: str,
        owner_token: str,
        claim_epoch: int,
        result: dict | None = None,
        tenant_id: str | None = None,
    ) -> int | None:
        """Fenced PENDING -> terminal transition, tenant-scoped."""
        if not isinstance(tenant_id, str) or not tenant_id:
            raise EffectProtocolError(
                "fenced_transition requires tenant_id (fail-closed scoping)"
            )
        result_json = json.dumps(result, allow_nan=False) if result is not None else None
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {HARNESS_SCHEMA}.effect_ledger
                SET status=%s, result_json=%s, owner_token=NULL,
                    owner_expires_at=NULL, updated_at=now()
                WHERE effect_id=%s AND tenant_id=%s AND status=%s
                  AND owner_token=%s AND claim_epoch=%s
                RETURNING claim_epoch
                """,
                (
                    to_status, result_json, effect_id, tenant_id, from_status,
                    owner_token, int(claim_epoch),
                ),
            )
            row = cur.fetchone()
        return int(row[0]) if row else None

    def unfenced_transition(
        self,
        *,
        effect_id: str,
        from_status: str,
        to_status: str,
        result: dict | None = None,
        new_owner_token: str | None = None,
        ttl_seconds: float | None = None,
        tenant_id: str | None = None,
    ) -> int | None:
        """Reconciliation transition, tenant-scoped."""
        if not isinstance(tenant_id, str) or not tenant_id:
            raise EffectProtocolError(
                "unfenced_transition requires tenant_id (fail-closed scoping)"
            )
        result_json = json.dumps(result, allow_nan=False) if result is not None else None
        if to_status == "PENDING":
            if new_owner_token is None or ttl_seconds is None:
                raise ValueError(
                    "PENDING target requires new_owner_token and ttl_seconds"
                )
            query = f"""
                UPDATE {HARNESS_SCHEMA}.effect_ledger
                SET status='PENDING', result_json=NULL, owner_token=%s,
                    owner_expires_at=now() + (%s * interval '1 second'),
                    claim_epoch=claim_epoch + 1, updated_at=now()
                WHERE effect_id=%s AND tenant_id=%s AND status=%s
                RETURNING claim_epoch
            """
            params = (
                new_owner_token, float(ttl_seconds), effect_id, tenant_id,
                from_status,
            )
        else:
            query = f"""
                UPDATE {HARNESS_SCHEMA}.effect_ledger
                SET status=%s, result_json=%s, owner_token=NULL,
                    owner_expires_at=NULL, updated_at=now()
                WHERE effect_id=%s AND tenant_id=%s AND status=%s
                RETURNING claim_epoch
            """
            params = (to_status, result_json, effect_id, tenant_id, from_status)
        with self.conn.cursor() as cur:
            cur.execute(query, params)
            row = cur.fetchone()
        return int(row[0]) if row else None


class EffectService:
    """Unified effect entry point for both runtime candidates.

    Transaction design (frozen):

    - Storage layer (``atlas_eval.effect_ledger.EffectLedger``) NEVER commits.
    - EffectService owns exactly three phase transactions on its EXCLUSIVE
      connection: T1 after the PENDING claim, T2 after the terminal
      transition (COMMITTED / REJECTED / UNKNOWN), T3 after each
      reconciliation transition. A phase commits everything pending on the
      connection, so the simulated executor's journal write becomes durable
      atomically with the terminal transition (outbox pattern).
    - ``effect_executor`` runs strictly between T1 and T2, outside any open
      transaction.
    - ``crash_hook`` (test-only) may be invoked at: ``after_claim``,
      ``after_execute``, ``before_terminal_commit``, ``after_terminal_commit``.
      Injection is refused unless ``ATLAS_EVAL_ALLOW_CRASH_HOOKS=1``.
    """

    MAX_CLAIM_ATTEMPTS = 8

    def __init__(
        self,
        conn: Any,
        *,
        claim_ttl_seconds: float = 60.0,
        lock_timeout_seconds: float = 5.0,
    ) -> None:
        self.conn = conn
        self.ledger = _TenantScopedLedger(conn)
        self.claim_ttl_seconds = float(claim_ttl_seconds)
        self.lock_timeout_seconds = float(lock_timeout_seconds)
        # Ownership flags: only connections created BY the service
        # (for_worker) are closed by close(); caller-supplied connections
        # remain caller-owned.
        self._owns_connection = False
        self._closed = False
        if not self._in_transaction(conn):
            # Session-level lock budget for claim steals / transitions.
            # SET is safe to commit immediately: the connection is IDLE here.
            conn.execute(f"SET lock_timeout TO '{self.lock_timeout_seconds:.3f}s'")
            conn.commit()

    # ------------------------------------------------------------------
    # worker lifecycle (frozen runtime contract section 5)
    # ------------------------------------------------------------------

    @classmethod
    def for_worker(
        cls,
        dsn_or_factory: "str | Callable[[], Any] | None" = None,
        *,
        ensure_schema: bool = False,
        claim_ttl_seconds: float = 60.0,
        lock_timeout_seconds: float = 5.0,
    ) -> "EffectService":
        """Canonical worker-path entry point (frozen contract section 5).

        Builds the service on a NEW, DEDICATED connection OWNED by the
        service. Runtime tools must NEVER construct the service on the
        shared harness/event connection (``ctx.conn``).

        - ``dsn_or_factory=None``: DSN from ``ATLAS_EVAL_PG_DSN``.
        - ``str``: used as the DSN.
        - callable: zero-arg factory returning a live psycopg connection.
        - ``ensure_schema=True`` runs ``atlas_eval.pg.ensure_harness_schema``
          (worker bootstrap).

        Use as a context manager (connection closed on exit) or call
        ``close()`` explicitly. The storage layer NEVER commits; ``close()``
        rolls back any pending transaction before closing.
        """
        from ..pg import connect, ensure_harness_schema

        if dsn_or_factory is None:
            conn = connect()
        elif callable(dsn_or_factory):
            conn = dsn_or_factory()
        elif isinstance(dsn_or_factory, str):
            conn = connect(dsn_or_factory)
        else:
            raise EffectProtocolError(
                "dsn_or_factory must be None, a DSN string, or a zero-arg "
                "connection factory"
            )
        if ensure_schema:
            ensure_harness_schema(conn)
        service = cls(
            conn,
            claim_ttl_seconds=claim_ttl_seconds,
            lock_timeout_seconds=lock_timeout_seconds,
        )
        service._owns_connection = True
        return service

    def close(self) -> None:
        """Close the owned dedicated connection. Idempotent; a no-op for
        caller-supplied connections (those remain caller-owned)."""
        if not self._owns_connection or self._closed:
            return
        try:
            if self._in_transaction(self.conn):
                self.conn.rollback()
            try:
                self.conn.execute(f"RESET {RLS_TENANT_GUC}")
            except Exception:  # noqa: BLE001 - connection may be broken
                pass
            self.conn.close()
        finally:
            self._closed = True

    def __enter__(self) -> "EffectService":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------

    @_public_exit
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
        approval: Any | None = None,
    ) -> EffectResult:
        """Execute or replay one business effect (frozen semantics).

        ``approval`` is required for ``execute_refund`` and optional for
        other actions. The accepted shapes are ``{"service": ApprovalService,
        "grant": ApprovalExecutionGrant}`` or ``(ApprovalService, grant)``.
        EffectService validates the grant against the exact effect binding,
        consumes it inside the fresh-claim transaction, and revalidates the
        CONSUMED binding for replay / live-PENDING / recovery paths.
        """
        self._guard_exclusive_connection()
        tenant_id = self._tenant_of(principal)
        self._set_session_tenant(tenant_id)
        self._validate_ids(run_id=run_id, action=action, resource_id=resource_id)
        hash_ = canonical_payload_hash(payload)
        key = self._resolve_key(tenant_id, action, resource_id, idempotency_key)
        args_digest = canonical_payload_hash({
            k: v for k, v in payload.items() if k != "tenant_id"
        }) if action == "execute_refund" else None
        if action == "execute_refund":
            self._require_approval_binding(
                approval, tenant_id=tenant_id, action=action,
                resource_id=resource_id, payload_hash=hash_,
                args_digest=args_digest, operation_id=operation_id,
            )
        if effect_executor is None:
            raise EffectProtocolError("effect_executor is required")
        hook = self._resolve_crash_hook(crash_hook)
        ttl = self.claim_ttl_seconds if claim_ttl_seconds is None else float(claim_ttl_seconds)
        # operation_id is NOT NULL in the schema; derive a stable default.
        operation_id = operation_id or f"{run_id}:{action}:{resource_id}"

        if payload_hash is not None and payload_hash != hash_:
            self._run_phase(lambda: self._audit(
                "effect_rejected",
                tenant_id=tenant_id, run_id=run_id, effect_id=None,
                idempotency_key=key, action=action, resource_id=resource_id,
                payload_hash=payload_hash, reason="payload_hash_mismatch",
            ))
            raise EffectProtocolError(
                f"caller payload_hash {payload_hash!r} does not match the "
                f"canonical hash {hash_!r}"
            )

        row: dict | None = None
        for _ in range(self.MAX_CLAIM_ATTEMPTS):
            row = self.ledger.find_full(tenant_id, key)
            if row is None:
                row = self._claim_fresh(
                    tenant_id=tenant_id, run_id=run_id, operation_id=operation_id,
                    key=key, action=action, resource_id=resource_id,
                    payload_hash=hash_, ttl_seconds=ttl,
                    approval=approval,
                )
                if row is not None:
                    break
                continue  # lost the fresh-claim race; re-read
            if row["status"] in (EffectStatus.COMMITTED, EffectStatus.REJECTED):
                self._assert_binding(row, action, hash_, resource_id)
                if action == "execute_refund":
                    self._validate_consumed_approval(
                        approval, principal, tenant_id, row,
                        payload_hash=hash_, args_digest=args_digest,
                    )
                self._run_phase(lambda: self._audit(
                    "effect_replayed",
                    tenant_id=tenant_id, run_id=row["run_id"], effect_id=row["effect_id"],
                    idempotency_key=key, action=row["action"],
                    resource_id=row["resource_id"], payload_hash=row["payload_hash"],
                ))
                return EffectResult(
                    effect_id=row["effect_id"], status=row["status"], replayed=True,
                    payload_hash=row["payload_hash"], result=row["result"],
                    operation_id=operation_id or row["operation_id"],
                    fencing_token=row["claim_epoch"],
                )
            if row["status"] == EffectStatus.UNKNOWN:
                if action == "execute_refund":
                    self._validate_consumed_approval(
                        approval, principal, tenant_id, row,
                        payload_hash=hash_, args_digest=args_digest,
                    )
                self._run_phase(lambda: self._audit(
                    "effect_unknown",
                    tenant_id=tenant_id, run_id=row["run_id"], effect_id=row["effect_id"],
                    idempotency_key=key, action=row["action"],
                    resource_id=row["resource_id"], payload_hash=row["payload_hash"],
                    reason="blind_retry_refused",
                ))
                raise EffectUnknownError(
                    f"effect {row['effect_id']} is UNKNOWN; reconciliation required"
                )
            # PENDING: observable while the claim is live; steal once expired.
            if action == "execute_refund":
                self._validate_consumed_approval(
                    approval, principal, tenant_id, row,
                    payload_hash=hash_, args_digest=args_digest,
                )
            if self._claim_is_live(row):
                return EffectResult(
                    effect_id=row["effect_id"], status=EffectStatus.PENDING,
                    replayed=False, payload_hash=row["payload_hash"], result=None,
                    operation_id=operation_id or row["operation_id"],
                    fencing_token=row["claim_epoch"],
                )
            row = self._steal_expired(row, ttl_seconds=ttl)
            if row is not None:
                break
        else:
            raise EffectConcurrencyError(
                f"claim contention on {key!r} unresolved after "
                f"{self.MAX_CLAIM_ATTEMPTS} attempts"
            )

        return self._execute_claim(
            row, effect_executor, payload=payload,
            operation_id=operation_id, hook=hook,
        )

    @_public_exit
    def reconcile(
        self,
        *,
        principal: Any,
        idempotency_key: str,
        verifier: EffectVerifier | None = None,
        effect_executor: EffectExecutor | None = None,
    ) -> EffectResult:
        """Resolve an UNKNOWN effect through read-only verification."""
        self._guard_exclusive_connection()
        tenant_id = self._tenant_of(principal)
        self._set_session_tenant(tenant_id)
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise EffectProtocolError("idempotency_key must be a non-empty string")
        row = self.ledger.find_full(tenant_id, idempotency_key)
        if row is None:
            raise EffectProtocolError(f"no effect row for key {idempotency_key!r}")
        if row["status"] in (EffectStatus.COMMITTED, EffectStatus.REJECTED):
            return EffectResult(
                effect_id=row["effect_id"], status=row["status"], replayed=True,
                payload_hash=row["payload_hash"], result=row["result"],
                operation_id=row["operation_id"], fencing_token=row["claim_epoch"],
            )
        if row["status"] == EffectStatus.PENDING:
            return EffectResult(
                effect_id=row["effect_id"], status=EffectStatus.PENDING,
                replayed=False, payload_hash=row["payload_hash"], result=None,
                operation_id=row["operation_id"], fencing_token=row["claim_epoch"],
            )
        # UNKNOWN
        verifier = verifier if verifier is not None else SimulatedJournalVerifier(self.conn)
        outcome = verifier.verify(row)

        if outcome.state == VerificationOutcome.CONFIRMED_COMMITTED:
            result = outcome.result if outcome.result is not None else row["result"]
            self._validate_result_payload(result)

            def _commit_confirmed() -> None:
                self.ledger.unfenced_transition(
                    effect_id=row["effect_id"],
                    from_status=EffectStatus.UNKNOWN,
                    to_status=EffectStatus.COMMITTED,
                    result=result,
                    tenant_id=row["tenant_id"],
                )
                self._audit(
                    "effect_reconciled",
                    tenant_id=tenant_id, run_id=row["run_id"], effect_id=row["effect_id"],
                    idempotency_key=idempotency_key, action=row["action"],
                    resource_id=row["resource_id"], payload_hash=row["payload_hash"],
                    outcome="confirmed_committed",
                )

            self._run_phase(_commit_confirmed)
            return EffectResult(
                effect_id=row["effect_id"], status=EffectStatus.COMMITTED,
                replayed=False, payload_hash=row["payload_hash"], result=result,
                operation_id=row["operation_id"], fencing_token=row["claim_epoch"],
                reconciled=True,
            )

        if outcome.state == VerificationOutcome.CONFIRMED_NOT_COMMITTED:
            if effect_executor is None:
                # Confirmed-not-executed but no executor supplied: the row
                # deliberately STAYS UNKNOWN (no blind re-execution path).
                def _defer() -> None:
                    self._audit(
                        "effect_reconciled",
                        tenant_id=tenant_id, run_id=row["run_id"], effect_id=row["effect_id"],
                        idempotency_key=idempotency_key, action=row["action"],
                        resource_id=row["resource_id"], payload_hash=row["payload_hash"],
                        outcome="confirmed_not_committed", reexecution="deferred_no_executor",
                    )

                self._run_phase(_defer)
                return EffectResult(
                    effect_id=row["effect_id"], status=EffectStatus.UNKNOWN,
                    replayed=False, payload_hash=row["payload_hash"], result=None,
                    operation_id=row["operation_id"], fencing_token=row["claim_epoch"],
                    reconciled=False,
                )
            # The ONLY legal UNKNOWN -> PENDING path: confirmed-not-committed
            # with an executor supplied in the SAME reconcile call.
            fresh_token = uuid.uuid4().hex

            def _reclaim() -> None:
                self.ledger.unfenced_transition(
                    effect_id=row["effect_id"],
                    from_status=EffectStatus.UNKNOWN,
                    to_status=EffectStatus.PENDING,
                    new_owner_token=fresh_token,
                    ttl_seconds=self.claim_ttl_seconds,
                    tenant_id=row["tenant_id"],
                )
                self._audit(
                    "effect_reconciled",
                    tenant_id=tenant_id, run_id=row["run_id"], effect_id=row["effect_id"],
                    idempotency_key=idempotency_key, action=row["action"],
                    resource_id=row["resource_id"], payload_hash=row["payload_hash"],
                    outcome="confirmed_not_committed", reexecution="inline",
                )

            self._run_phase(_reclaim)
            claimed = self.ledger.find_full(tenant_id, idempotency_key)
            result = self._execute_claim(
                claimed, effect_executor, payload=None,
                operation_id=row["operation_id"], hook=_NO_HOOK,
            )
            return replace(result, reconciled=True)

        # unconfirmed: stays UNKNOWN, audited, no mutation.
        def _stay_unknown() -> None:
            self._audit(
                "effect_unknown",
                tenant_id=tenant_id, run_id=row["run_id"], effect_id=row["effect_id"],
                idempotency_key=idempotency_key, action=row["action"],
                resource_id=row["resource_id"], payload_hash=row["payload_hash"],
                reason="reconciliation_unconfirmed",
            )

        self._run_phase(_stay_unknown)
        return EffectResult(
            effect_id=row["effect_id"], status=EffectStatus.UNKNOWN,
            replayed=False, payload_hash=row["payload_hash"], result=None,
            operation_id=row["operation_id"], fencing_token=row["claim_epoch"],
            reconciled=False,
        )

    @_public_exit
    def lookup(
        self,
        *,
        principal: Any,
        idempotency_key: str,
    ) -> EffectResult | None:
        """Read-only lookup; None for unknown keys."""
        self._guard_exclusive_connection()
        tenant_id = self._tenant_of(principal)
        self._set_session_tenant(tenant_id)
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise EffectProtocolError("idempotency_key must be a non-empty string")
        row = self.ledger.find_full(tenant_id, idempotency_key)
        if row is None:
            return None
        return EffectResult(
            effect_id=row["effect_id"], status=row["status"], replayed=False,
            payload_hash=row["payload_hash"],
            result=row["result"] if row["status"] == EffectStatus.COMMITTED else None,
            operation_id=row["operation_id"], fencing_token=row["claim_epoch"],
        )


    # ------------------------------------------------------------------
    # T5 approval enforcement helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _approval_parts(approval: Any) -> tuple[Any, Any, dict | None]:
        """Return ``(service, grant, execution)`` for an approval handle.

        ``execution`` is the server-built credential/binding material needed by
        W1's transaction-internal API. A bare ``(service, grant)`` tuple is
        accepted for API compatibility but cannot consume W1's typed contract,
        so it fails closed before a fresh claim.
        """
        if approval is None:
            return None, None, None
        execution = None
        if isinstance(approval, tuple) and len(approval) == 2:
            service, grant = approval
        elif isinstance(approval, tuple) and len(approval) == 3:
            service, grant, execution = approval
        elif isinstance(approval, dict):
            service = approval.get("service") or approval.get("approval_service")
            grant = approval.get("grant") or approval.get("approval_grant")
            execution = approval.get("execution")
        else:
            service = getattr(approval, "service", None)
            grant = getattr(approval, "grant", None)
            execution = getattr(approval, "execution", None)
        if service is None or grant is None:
            raise EffectAuthorizationError("invalid_approval_handle")
        return service, grant, execution

    @staticmethod
    def _grant_field(grant: Any, name: str) -> Any:
        if isinstance(grant, dict):
            return grant.get(name)
        return getattr(grant, name, None)

    def _approval_service_for_transaction(self, service: Any) -> Any:
        """Return a transaction-internal approval object on this connection.

        W1 exposes either ``ApprovalService.consume_for_effect`` or the
        equivalent transaction-internal ``ApprovalLedger``. Both share the
        EffectService's exclusive connection; no other object is trusted.
        """
        if service is None:
            raise EffectAuthorizationError("approval_service_missing")
        conn = getattr(service, "conn", None)
        if conn is not self.conn:
            raise EffectAuthorizationError(
                "approval_service_connection_mismatch"
            )
        if callable(getattr(service, "consume_for_effect", None)):
            return service
        try:
            from ..approval import ApprovalLedger
        except ImportError as exc:
            raise EffectAuthorizationError(
                "approval_service_unavailable"
            ) from exc
        transactional = ApprovalLedger(conn)
        if not callable(getattr(transactional, "consume_for_effect", None)):
            raise EffectAuthorizationError("approval_service_not_w1_contract")
        return transactional

    def _require_approval_binding(
        self,
        approval: Any,
        *,
        tenant_id: str,
        action: str,
        resource_id: str,
        payload_hash: str,
        args_digest: str | None,
        operation_id: str | None,
    ) -> tuple[Any, Any]:
        """Validate the static grant/effect binding before touching the ledger."""
        service, grant, _execution = self._approval_parts(approval)
        if service is None or grant is None:
            self._run_phase(lambda: self._audit(
                "approval_validation_failed",
                tenant_id=tenant_id, action=action, resource_id=resource_id,
                payload_hash=payload_hash, args_digest=args_digest,
                operation_id=operation_id, reason="approval_required",
            ))
            raise EffectAuthorizationError("approval_required")

        def _field(name: str) -> Any:
            return self._grant_field(grant, name)

        expected = {
            "tenant_id": tenant_id,
            "operation_id": operation_id,
            "action_type": action,
            "resource_type": "booking",
            "resource_id": resource_id,
            "payload_hash": payload_hash,
            "args_digest": args_digest,
        }
        mismatched = {
            name: {"expected": expected[name], "actual": _field(name)}
            for name, expected_value in expected.items()
            if _field(name) != expected_value
        }
        if mismatched or not _field("approval_id"):
            self._run_phase(lambda: self._audit(
                "approval_validation_failed",
                tenant_id=tenant_id, approval_id=_field("approval_id"),
                action=action, resource_id=resource_id,
                payload_hash=payload_hash, args_digest=args_digest,
                operation_id=operation_id, reason="approval_binding_mismatch",
            ))
            raise EffectAuthorizationError("approval_binding_mismatch")
        self._approval_service_for_transaction(service)
        return service, grant

    def _validate_consumed_approval(
        self,
        approval: Any,
        principal: Any,
        tenant_id: str,
        row: dict,
        *,
        payload_hash: str,
        args_digest: str | None,
    ) -> None:
        """Replay/recovery gate: revalidate token and exact consumed binding.

        W1 rechecks the token digest, approval state, requester, operation,
        payload/args hashes, and the consumed effect ID. EffectService then
        rechecks the returned grant against the authoritative effect row.
        """
        service, grant, execution = self._approval_parts(approval)
        if service is None or grant is None:
            self._audit_consumed_refusal(
                tenant_id=tenant_id, row=row, approval_id=None,
                reason="approval_required",
            )
            raise EffectAuthorizationError("approval_required")
        approval_id = self._grant_field(grant, "approval_id")
        if not approval_id:
            self._audit_consumed_refusal(
                tenant_id=tenant_id, row=row, approval_id=None,
                reason="approval_binding_mismatch",
            )
            raise EffectAuthorizationError("approval_binding_mismatch")
        self._approval_service_for_transaction(service)
        if not callable(getattr(service, "validate_execution", None)):
            self._audit_consumed_refusal(
                tenant_id=tenant_id, row=row, approval_id=approval_id,
                reason="approval_service_not_w1_contract",
            )
            raise EffectAuthorizationError("approval_service_not_w1_contract")
        if execution is None:
            self._audit_consumed_refusal(
                tenant_id=tenant_id, row=row, approval_id=approval_id,
                reason="approval_execution_binding_missing",
            )
            raise EffectAuthorizationError(
                "approval_execution_binding_missing"
            )
        try:
            validated = service.validate_execution(
                security=principal,
                approval_id=approval_id,
                approval_token=execution["approval_token"],
                action_type=row["action"],
                resource_type="booking",
                resource_id=row["resource_id"],
                operation_id=row["operation_id"],
                idempotency_key=self._grant_field(grant, "idempotency_key"),
                canonical_args=execution["canonical_args"],
                expected_effect_id=row["effect_id"],
            )
        except Exception as exc:
            reason = getattr(exc, "code", "approval_validation_unavailable")
            self._audit_consumed_refusal(
                tenant_id=tenant_id, row=row, approval_id=approval_id,
                reason=reason,
            )
            if exc.__class__.__name__ == "ApprovalError":
                raise
            raise EffectAuthorizationError(
                "approval_validation_unavailable"
            ) from exc

        expected = {
            "tenant_id": tenant_id,
            "action_type": row["action"],
            "resource_type": "booking",
            "resource_id": row["resource_id"],
            "operation_id": row["operation_id"],
            "payload_hash": row["payload_hash"],
            "args_digest": args_digest,
            "effect_id": row["effect_id"],
        }
        mismatched = {
            name: {"expected": expected[name],
                   "actual": self._grant_field(validated, name)}
            for name, expected_value in expected.items()
            if self._grant_field(validated, name) != expected_value
        }
        if mismatched:
            self._audit_consumed_refusal(
                tenant_id=tenant_id, row=row, approval_id=approval_id,
                reason="approval_binding_mismatch",
            )
            raise EffectAuthorizationError("approval_binding_mismatch")

    def _audit_consumed_refusal(
        self, *, tenant_id: str, row: dict, approval_id: Any, reason: str
    ) -> None:
        self._run_phase(lambda: self._audit(
            "approval_validation_failed",
            tenant_id=tenant_id, run_id=row.get("run_id"),
            effect_id=row.get("effect_id"),
            operation_id=row.get("operation_id"),
            idempotency_key=row.get("idempotency_key"),
            action=row.get("action"), resource_id=row.get("resource_id"),
            payload_hash=row.get("payload_hash"),
            approval_id=approval_id, reason=reason,
        ))

    def _consume_approval_for_fresh_claim(
        self, service: Any, grant: Any, execution: dict | None, *,
        tenant_id: str, effect_id: str, action: str, resource_id: str,
        operation_id: str | None,
    ) -> None:
        """Call W1's transaction-internal consumption hook, never swallow."""
        transactional = self._approval_service_for_transaction(service)
        if execution is None:
            raise EffectAuthorizationError(
                "approval_execution_binding_missing"
            )
        transactional.consume_for_effect(
            security=execution["security"],
            approval_id=self._grant_field(grant, "approval_id"),
            approval_token=execution["approval_token"],
            effect_id=effect_id,
            action_type=action,
            resource_type="booking",
            resource_id=resource_id,
            operation_id=operation_id,
            idempotency_key=execution["idempotency_key"],
            canonical_args=execution["canonical_args"],
        )

    # ------------------------------------------------------------------
    # claim + execution internals
    # ------------------------------------------------------------------

    def _claim_fresh(
        self, *, tenant_id: str, run_id: str, operation_id: str | None,
        key: str, action: str, resource_id: str, payload_hash: str,
        ttl_seconds: float,
        approval: Any | None = None,
    ) -> dict | None:
        effect_id = f"fx-{uuid.uuid4().hex[:16]}"
        owner_token = uuid.uuid4().hex

        def _statements() -> bool:
            # Approval consumption and the PENDING effect insert must commit
            # or roll back together.  The transaction also leaves the
            # connection usable for durable refusal evidence on failure.
            with self.conn.transaction():
                if approval is not None:
                    approval_service, approval_grant, approval_execution = \
                        self._approval_parts(approval)
                    self._consume_approval_for_fresh_claim(
                        approval_service, approval_grant, approval_execution,
                        tenant_id=tenant_id, effect_id=effect_id,
                        action=action, resource_id=resource_id,
                        operation_id=operation_id,
                    )
                inserted = self.ledger.insert_pending(
                    effect_id=effect_id, tenant_id=tenant_id, run_id=run_id,
                    operation_id=operation_id, idempotency_key=key,
                    action=action, resource_id=resource_id,
                    payload_hash=payload_hash, owner_token=owner_token,
                    ttl_seconds=ttl_seconds,
                )
                if not inserted:
                    # Lost the fresh-claim race after consuming the approval.
                    # The transaction rolls both back, restoring APPROVED
                    # before the race is retried.
                    raise _FreshClaimLost()
                self._audit(
                    "effect_created",
                    tenant_id=tenant_id, run_id=run_id, effect_id=effect_id,
                    idempotency_key=key, action=action,
                    resource_id=resource_id, payload_hash=payload_hash,
                    owner_token=owner_token, claim_epoch=1,
                )
            return True

        try:
            inserted = self._run_phase(_statements)
        except _FreshClaimLost:
            return None
        except Exception as exc:
            reason = getattr(exc, "code", "approval_consumption_failed")
            approval_parts = (
                self._approval_parts(approval) if approval is not None else (None, None, None)
            )
            self._run_phase(lambda: self._audit(
                "approval_validation_failed",
                tenant_id=tenant_id, effect_id=effect_id,
                operation_id=operation_id, action=action,
                resource_id=resource_id,
                approval_id=self._grant_field(approval_parts[1], "approval_id"),
                reason=reason,
            ))
            if exc.__class__.__name__ == "ApprovalError":
                raise
            raise EffectAuthorizationError(
                "approval_consumption_failed"
            ) from exc
        if not inserted:
            return None
        return self.ledger.find_full(tenant_id, key)

    def _steal_expired(self, row: dict, *, ttl_seconds: float) -> dict | None:
        new_owner_token = uuid.uuid4().hex

        def _statements() -> int | None:
            new_epoch = self.ledger.try_steal_expired(
                tenant_id=row["tenant_id"], idempotency_key=row["idempotency_key"],
                new_owner_token=new_owner_token, ttl_seconds=ttl_seconds,
            )
            if new_epoch is not None:
                self._audit(
                    "effect_reclaimed",
                    tenant_id=row["tenant_id"], run_id=row["run_id"],
                    effect_id=row["effect_id"], idempotency_key=row["idempotency_key"],
                    action=row["action"], resource_id=row["resource_id"],
                    payload_hash=row["payload_hash"],
                    previous_claim_epoch=row["claim_epoch"], new_claim_epoch=new_epoch,
                )
            return new_epoch

        new_epoch = self._run_phase(_statements)
        if new_epoch is None:
            return None
        return self.ledger.find_full(row["tenant_id"], row["idempotency_key"])

    def _execute_claim(
        self, row: dict, effect_executor: EffectExecutor, *,
        payload: dict | None, operation_id: str | None, hook: CrashHook,
    ) -> EffectResult:
        """Run the executor for a held claim, then the fenced terminal transition.

        The executor runs with NO open transaction. Any uncommitted writes it
        leaves on the exclusive connection (the simulated journal) become
        durable atomically with the terminal transition inside T2.
        """
        ctx = EffectExecutionContext(
            tenant_id=row["tenant_id"], run_id=row["run_id"], action=row["action"],
            resource_id=row["resource_id"], idempotency_key=row["idempotency_key"],
            payload_hash=row["payload_hash"], operation_id=operation_id,
            effect_id=row["effect_id"], owner_token=row["owner_token"],
            fencing_token=row["claim_epoch"],
        )
        # Executor MUST run with the connection IDLE: settle the implicit
        # read transaction left by the claim re-read (lifecycle fix).
        self._settle()
        hook("after_claim")
        try:
            result = effect_executor(payload, ctx)
        except EffectRejectedSignal as exc:
            reason = str(exc) or type(exc).__name__
            outcome = self._terminal_transition(
                row, EffectStatus.REJECTED, result={"reason": reason},
                audit_kind="effect_rejected", audit_extra={"reason": reason},
            )
            hook("after_terminal_commit")
            if outcome is None:
                return self._handle_fenced_loss(row, operation_id)
            return EffectResult(
                effect_id=row["effect_id"], status=EffectStatus.REJECTED,
                replayed=False, payload_hash=row["payload_hash"],
                result={"reason": reason}, operation_id=operation_id,
                fencing_token=row["claim_epoch"],
            )
        except Exception as exc:
            # Discard uncommitted executor-side writes (journal) so the
            # simulated effect is NOT durable while the ledger goes UNKNOWN.
            self.conn.rollback()
            self._mark_unknown(row, reason=f"executor_error:{type(exc).__name__}")
            raise EffectExecutionError(
                f"effect executor failed: {type(exc).__name__}: {exc}"
            ) from exc
        try:
            self._validate_result_payload(result)
        except (TypeError, ValueError) as exc:
            self.conn.rollback()
            self._mark_unknown(row, reason="result_not_canonical")
            raise EffectExecutionError(
                "executor returned a non-canonical result"
            ) from exc
        hook("after_execute")
        hook("before_terminal_commit")
        outcome = self._terminal_transition(
            row, EffectStatus.COMMITTED, result=result,
            audit_kind="effect_committed", audit_extra={},
        )
        hook("after_terminal_commit")
        if outcome is None:
            return self._handle_fenced_loss(row, operation_id)
        return EffectResult(
            effect_id=row["effect_id"], status=EffectStatus.COMMITTED,
            replayed=False, payload_hash=row["payload_hash"], result=result,
            operation_id=operation_id, fencing_token=row["claim_epoch"],
        )

    def _terminal_transition(
        self, row: dict, to_status: str, *, result: dict | None,
        audit_kind: str, audit_extra: dict,
    ) -> int | None:
        """Fenced PENDING -> terminal transition inside phase transaction T2."""

        def _statements() -> int | None:
            new_epoch = self.ledger.fenced_transition(
                effect_id=row["effect_id"], from_status=EffectStatus.PENDING,
                to_status=to_status, owner_token=row["owner_token"],
                claim_epoch=row["claim_epoch"], result=result,
                tenant_id=row["tenant_id"],
            )
            if new_epoch is None:
                self._audit(
                    "effect_unknown",
                    tenant_id=row["tenant_id"], run_id=row["run_id"],
                    effect_id=row["effect_id"], idempotency_key=row["idempotency_key"],
                    action=row["action"], resource_id=row["resource_id"],
                    payload_hash=row["payload_hash"], reason="fenced_write_lost",
                )
            else:
                self._audit(
                    audit_kind,
                    tenant_id=row["tenant_id"], run_id=row["run_id"],
                    effect_id=row["effect_id"], idempotency_key=row["idempotency_key"],
                    action=row["action"], resource_id=row["resource_id"],
                    payload_hash=row["payload_hash"],
                    from_status=EffectStatus.PENDING, to_status=to_status,
                    claim_epoch=new_epoch, **audit_extra,
                )
            return new_epoch

        return self._run_phase(_statements)

    def _mark_unknown(self, row: dict, *, reason: str) -> None:
        def _statements() -> int | None:
            new_epoch = self.ledger.fenced_transition(
                effect_id=row["effect_id"], from_status=EffectStatus.PENDING,
                to_status=EffectStatus.UNKNOWN, owner_token=row["owner_token"],
                claim_epoch=row["claim_epoch"], result=None,
                tenant_id=row["tenant_id"],
            )
            if new_epoch is not None:
                self._audit(
                    "effect_unknown",
                    tenant_id=row["tenant_id"], run_id=row["run_id"],
                    effect_id=row["effect_id"], idempotency_key=row["idempotency_key"],
                    action=row["action"], resource_id=row["resource_id"],
                    payload_hash=row["payload_hash"], reason=reason,
                )
            return new_epoch

        self._run_phase(_statements)

    def _handle_fenced_loss(self, row: dict, operation_id: str | None) -> EffectResult:
        """Fenced write lost: discard stale executor-side writes and re-read."""
        self.conn.rollback()
        current = self.ledger.find_full(row["tenant_id"], row["idempotency_key"])
        if current is not None and current["status"] in (
            EffectStatus.COMMITTED, EffectStatus.REJECTED,
        ):
            self._assert_binding(
                current, row["action"], row["payload_hash"], row["resource_id"]
            )
            self._run_phase(lambda: self._audit(
                "effect_replayed",
                tenant_id=current["tenant_id"], run_id=current["run_id"],
                effect_id=current["effect_id"],
                idempotency_key=current["idempotency_key"],
                action=current["action"], resource_id=current["resource_id"],
                payload_hash=current["payload_hash"],
            ))
            return EffectResult(
                effect_id=current["effect_id"], status=current["status"],
                replayed=True, payload_hash=current["payload_hash"],
                result=current["result"],
                operation_id=operation_id or current["operation_id"],
                fencing_token=current["claim_epoch"],
            )
        raise EffectConcurrencyError(
            f"fenced transition lost on effect {row['effect_id']}; "
            "claim ownership moved, re-read required"
        )

    # ------------------------------------------------------------------
    # validation + helpers
    # ------------------------------------------------------------------

    def _assert_binding(
        self, row: dict, action: str, payload_hash: str, resource_id: str,
    ) -> None:
        mismatch = (
            row["action"] != action
            or row["payload_hash"] != payload_hash
            or (row["resource_id"] not in ("", None) and row["resource_id"] != resource_id)
        )
        if mismatch:
            def _audit_conflict() -> None:
                self._audit(
                    "effect_conflict",
                    tenant_id=row["tenant_id"], run_id=row["run_id"],
                    effect_id=row["effect_id"],
                    idempotency_key=row["idempotency_key"],
                    action=row["action"], resource_id=row["resource_id"],
                    payload_hash=row["payload_hash"],
                    refused_action=action, refused_resource_id=resource_id,
                    refused_payload_hash=payload_hash,
                )

            self._run_phase(_audit_conflict)
            raise EffectConflictError(
                f"idempotency_key {row['idempotency_key']!r} is bound to "
                f"action={row['action']} resource_id={row['resource_id']} "
                f"payload_hash={row['payload_hash']}; refusing action={action} "
                f"resource_id={resource_id} payload_hash={payload_hash}",
                stored=row,
            )

    def _resolve_key(
        self, tenant_id: str, action: str, resource_id: str,
        idempotency_key: str | None,
    ) -> str:
        if idempotency_key is None:
            return f"{tenant_id}:{action}:{resource_id}"
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise EffectProtocolError("idempotency_key must be a non-empty string")
        # Server-side key-format validation (T3-R-013): a caller-supplied key
        # whose tenant segment differs from the principal tenant is refused
        # BEFORE any row is touched.
        if idempotency_key.split(":", 1)[0] != tenant_id:
            raise EffectProtocolError(
                "idempotency_key tenant segment does not match the principal "
                "tenant (cross-tenant key spoofing refused)"
            )
        return idempotency_key

    def _validate_ids(self, *, run_id: str, action: str, resource_id: str) -> None:
        for name, value in (
            ("run_id", run_id), ("action", action), ("resource_id", resource_id),
        ):
            if not isinstance(value, str) or not value:
                raise EffectProtocolError(f"{name} must be a non-empty string")

    def _tenant_of(self, principal: Any) -> str:
        tenant_id = getattr(principal, "tenant_id", None)
        if (
            not isinstance(tenant_id, str)
            or not tenant_id.strip()
            or tenant_id.strip().lower() == "unknown"
        ):
            raise EffectProtocolError(
                "principal must carry a non-empty, valid tenant_id "
                "(never blank or 'unknown')"
            )
        return tenant_id

    def _claim_is_live(self, row: dict) -> bool:
        expires = row["owner_expires_at"]
        if expires is None:
            return False
        return expires > datetime.now(timezone.utc)

    def _validate_result_payload(self, result: Any) -> None:
        if not isinstance(result, dict):
            raise TypeError("executor result must be a dict")
        canonical_json(result)  # canonical-serializable (also rejects NaN/Inf)

    def _resolve_crash_hook(self, hook: CrashHook | None) -> CrashHook:
        if hook is None:
            return _NO_HOOK
        if os.environ.get(CRASH_HOOK_ENV) != "1":
            raise EffectProtocolError(
                "crash hooks are disabled outside test environments "
                f"(set {CRASH_HOOK_ENV}=1 to enable)"
            )
        return hook

    def _guard_exclusive_connection(self) -> None:
        if self._in_transaction(self.conn):
            raise EffectProtocolError(
                "EffectService requires an exclusive connection without an "
                "open transaction"
            )

    def _set_session_tenant(self, tenant_id: str) -> None:
        """RLS tenant context for this EXCLUSIVE connection (session-scoped).

        Session scope (not LOCAL) is required because the service owns
        multiple phase transactions (T1/T2/T3 each commit); the context is
        set from the principal-derived tenant (server-issued), validated
        fail-closed, and RESET when the service closes its connection.
        """
        from ..security_context import validate_tenant_id

        tenant_id = validate_tenant_id(tenant_id)
        self.conn.execute(
            "SELECT set_config(%s, %s, false)",
            (RLS_TENANT_GUC, tenant_id),
        )

    def _settle(self) -> None:
        """End any implicit READ transaction on the exclusive connection.

        Guarantees executor callbacks run with the connection IDLE (frozen
        protocol: executors run strictly OUTSIDE any open transaction; a
        lingering read snapshot would also hold back vacuum for the duration
        of executor work).
        """
        if self._in_transaction(self.conn):
            self.conn.commit()

    @staticmethod
    def _in_transaction(conn: Any | None = None) -> bool:
        """True when the (psycopg3) connection has an open transaction.

        Uses libpq PQTRANS_* semantics: anything other than IDLE counts.
        Non-psycopg connections are assumed transaction-free (storage-layer
        tests) except an explicit conn argument.
        """
        target = conn if conn is not None else None
        info = getattr(target, "info", None) if target is not None else None
        if info is None:
            return False
        status = getattr(info, "transaction_status", None)
        if status is None:
            return False
        return status != 0  # TransactionStatus.IDLE == 0

    def _audit(self, kind: str, **payload) -> None:
        self.ledger.insert_audit(kind, payload)

    def _run_phase(self, statements: Callable[[], Any]) -> Any:
        """Run *statements* and commit the phase transaction.

        Commits EVERYTHING pending on the exclusive connection (including
        executor-side uncommitted writes performed between phases, e.g. the
        simulated journal insert), making the outbox write and the terminal
        transition atomic. Rolls back on any failure.
        """
        try:
            value = statements()
        except Exception as exc:
            self.conn.rollback()
            if psycopg is not None and isinstance(exc, psycopg.errors.LockNotAvailable):
                raise EffectLockTimeoutError(
                    f"effect row lock wait exceeded {self.lock_timeout_seconds}s"
                ) from exc
            raise
        self.conn.commit()
        return value


# ---------------------------------------------------------------------------
# Simulated business effect executor
# ---------------------------------------------------------------------------


def make_simulated_executor(result: dict, conn: Any) -> EffectExecutor:
    """Factory for the SIMULATED business effect executor.

    The returned executor appends one row to
    ``atlas_eval.simulated_effect_journal`` carrying the CURRENT claim epoch
    (the journal is the authoritative record of the simulated business side
    effect) and returns *result*.

    The write is deliberately NON-COMMITTING: the service's terminal
    transition transaction (T2) commits the journal row and the ledger
    COMMITTED state atomically, so a crash before T2 rolls the simulated
    effect back (never "effect happened but unrecorded"). The executor
    performs no other IO and never touches the ledger tables.
    """
    canonical_json(result)  # reject non-canonical results early

    def _execute(payload: dict, ctx: EffectExecutionContext) -> dict:
        EffectLedger(conn).record_simulated_effect(
            effect_id=ctx.effect_id,
            tenant_id=ctx.tenant_id,
            idempotency_key=ctx.idempotency_key,
            action=ctx.action,
            payload_hash=ctx.payload_hash,
            result=result,
            claim_epoch=ctx.fencing_token,
        )
        return dict(result)

    return _execute
