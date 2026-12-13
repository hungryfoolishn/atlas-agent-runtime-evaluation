"""T6 Budget Core (Budget Protocol V1, Phase 1 W1).

Server-authoritative budget admission/settlement over PostgreSQL, strictly
layered AFTER T4 authorization and BEFORE T5 approval consumption / T2 effect
claims (frozen: ``docs/t6/T6_BUDGET_PROTOCOL_V1.md``).

Public interface (stable for W2/W3 runtime guards):

- :class:`BudgetContext`      - frozen, server-constructed budget scope per
  ``(tenant_id, run_id)``; never reconstructed from serialized config.
- :class:`BudgetPolicy`       - immutable server policy projection.
- :class:`BudgetState`        - server admission ledger row projection.
- :class:`BudgetReservation`  - typed, non-serializable reservation handle
  (private construction marker; callers may hold references only).
- :class:`BudgetSettlement`   - settlement result projection.
- :class:`BudgetExhausted`    - typed fail-closed denial with frozen reason
  codes (never a provider error; must not trigger fallback/retry).
- :class:`BudgetService`      - the single shared budget service.

Transaction discipline mirrors the T2/T5 core: the service never commits a
connection it does not own; every state mutation and its audit row happen in
ONE PostgreSQL transaction (audit failure rolls back the mutation); atomic
reservation locks the run-scope ledger row, then the tenant-scope ledger row
with ``SET LOCAL lock_timeout``. There is no Python-lock primary concurrency
control and no check-then-charge application path.
"""

from __future__ import annotations

import json
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any, Callable, Iterable, Iterator, Mapping

from .pg import HARNESS_SCHEMA, RLS_TENANT_GUC
from .security_context import validate_tenant_id

try:  # psycopg is a runtime dependency; keep import failures diagnosable
    import psycopg
except ImportError:  # pragma: no cover - environments without psycopg
    psycopg = None  # type: ignore[assignment]


__all__ = [
    "ALLOWED_TRANSITIONS",
    "BUDGET_DIMENSIONS",
    "BUDGET_EXHAUSTED_REASONS",
    "BUDGET_STATES",
    "DEFAULT_POLICY_ID",
    "DEFAULT_POLICY_VERSION",
    "EXHAUSTION_REASON_BY_DIMENSION",
    "MEASUREMENT_SOURCES",
    "RESERVABLE_DIMENSIONS",
    "BudgetContext",
    "BudgetError",
    "BudgetExhausted",
    "BudgetPolicy",
    "BudgetReservation",
    "BudgetService",
    "BudgetSettlement",
    "BudgetState",
    "BudgetUsageRecord",
    "make_reservation_key",
]


# ---------------------------------------------------------------------------
# Frozen vocabularies
# ---------------------------------------------------------------------------

BUDGET_DIMENSIONS = frozenset({
    "token", "model_call", "tool_call", "per_tool_call", "time",
    "cost", "concurrency", "subagent", "retry", "tenant",
})
#: Dimensions a guard may reserve. ``tenant`` is not directly reservable:
#: tenant enforcement is the tenant-scope ledger row locked in every
#: reservation transaction.
RESERVABLE_DIMENSIONS = BUDGET_DIMENSIONS - {"tenant"}

BUDGET_STATES = frozenset({"RESERVED", "COMMITTED", "RELEASED", "UNKNOWN"})

#: Frozen state machine (docs/t6/T6_BUDGET_STATE_MACHINE.md section 2).
ALLOWED_TRANSITIONS = frozenset({
    ("RESERVED", "RESERVED"),
    ("RESERVED", "COMMITTED"),
    ("RESERVED", "RELEASED"),
    ("RESERVED", "UNKNOWN"),
    ("UNKNOWN", "UNKNOWN"),
    ("UNKNOWN", "COMMITTED"),
    ("UNKNOWN", "RELEASED"),
})

#: Frozen measurement sources (protocol section 7) plus ``owner_release`` for
#: the fenced owner release path required by the state machine ("owner
#: releases an unexecuted hold"; the reason itself lives in the audit row).
MEASUREMENT_SOURCES = frozenset({
    "provider_report", "executor_report", "journal_verifier",
    "floor_estimate", "estimate_fallback", "zero_cache_hit",
    "unknown_keep_estimate", "sweep_not_started", "sweep_keep_estimate",
    "owner_release",
})

#: Sources that may settle a missing measurement (never silently zero):
#: missing usage falls back to the reservation estimate marked approximate.
APPROXIMATE_FALLBACK_SOURCES = frozenset({
    "floor_estimate", "estimate_fallback", "sweep_keep_estimate",
})

EXHAUSTION_REASON_BY_DIMENSION = {
    "token": "TOKEN_BUDGET_EXHAUSTED",
    "model_call": "MODEL_CALL_BUDGET_EXHAUSTED",
    "tool_call": "TOOL_CALL_BUDGET_EXHAUSTED",
    "per_tool_call": "PER_TOOL_CALL_BUDGET_EXHAUSTED",
    "time": "TIME_BUDGET_EXHAUSTED",
    "cost": "COST_BUDGET_EXHAUSTED",
    "concurrency": "CONCURRENCY_BUDGET_EXHAUSTED",
    "subagent": "RECURSION_BUDGET_EXHAUSTED",
    "retry": "RETRY_BUDGET_EXHAUSTED",
}

#: Frozen public reason codes (runtime integration contract section 6).
BUDGET_EXHAUSTED_REASONS = frozenset({
    "MODEL_CALL_BUDGET_EXHAUSTED",
    "TOKEN_BUDGET_EXHAUSTED",
    "TOOL_CALL_BUDGET_EXHAUSTED",
    "PER_TOOL_CALL_BUDGET_EXHAUSTED",
    "TIME_BUDGET_EXHAUSTED",
    "COST_BUDGET_EXHAUSTED",
    "CONCURRENCY_BUDGET_EXHAUSTED",
    "RECURSION_BUDGET_EXHAUSTED",
    "RETRY_BUDGET_EXHAUSTED",
    "BUDGET_POLICY_MISSING",
    "BUDGET_RECONCILIATION_REQUIRED",
})

DEFAULT_POLICY_ID = "t6-core"
DEFAULT_POLICY_VERSION = "v1"

_MAX_TEXT = 512


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class BudgetError(RuntimeError):
    """Fail-closed budget refusal carrying a stable internal reason code.

    Non-exhaustion failures (missing context/policy/usage conflicts, fencing
    losses, invalid handles) use :class:`BudgetError`. Runtime layers must map
    these to deterministic refusals; they never authorize work.
    """

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


class BudgetExhausted(BudgetError):
    """Typed budget denial with a frozen public reason code.

    Harness-defined: not a provider error, must not trigger model/provider
    fallback or a generic retry. Every denial is audited by the service.
    """

    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        dimension: str | None = None,
    ) -> None:
        if code not in BUDGET_EXHAUSTED_REASONS:
            raise ValueError("invalid_budget_exhausted_reason")
        self.dimension = dimension
        super().__init__(code, message)


# ---------------------------------------------------------------------------
# Server-constructed typed handles (T5 P2-03 hardening: no broad handles)
# ---------------------------------------------------------------------------


_SERVER_TOKEN = object()

_REDACTED_KEYS = frozenset({
    "approval_token", "authorization", "security_context", "principal",
    "principal_id", "payload", "payload_json", "api_key", "token_digest",
})


def _require_server_handle(token: Any) -> None:
    if token is not _SERVER_TOKEN:
        raise BudgetError(
            "budget_invalid_handle",
            "budget handles are server-constructed and cannot be created "
            "from external/model/tool/job data",
        )


def _require_text(value: Any, *, field_name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_TEXT
        or ":" in value
    ):
        raise BudgetError(
            "budget_invalid_arguments", f"invalid {field_name}"
        )
    return value


def _require_simple_text(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > _MAX_TEXT:
        raise BudgetError(
            "budget_invalid_arguments", f"invalid {field_name}"
        )
    return value


def _require_principal(principal_id: Any) -> str:
    if not isinstance(principal_id, str) or not principal_id.strip():
        raise BudgetError(
            "budget_context_rejected",
            "missing server-issued principal identity (fail-closed)",
        )
    return principal_id


def _amount(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise BudgetError("budget_invalid_arguments", "invalid amount")
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, (float, str)):
        try:
            amount = Decimal(str(value))
        except InvalidOperation:
            raise BudgetError(
                "budget_invalid_arguments", "invalid amount"
            ) from None
    else:
        raise BudgetError("budget_invalid_arguments", "invalid amount")
    if not amount.is_finite() or amount < 0:
        raise BudgetError("budget_invalid_arguments", "invalid amount")
    return amount


def _detail_json(detail: Any) -> str | None:
    """Redacted, canonical detail payload (never business/approval data)."""
    if detail is None:
        return None
    if not isinstance(detail, dict):
        raise BudgetError("budget_invalid_arguments", "detail must be a dict")
    for key in detail:
        if isinstance(key, str) and key.strip().lower() in _REDACTED_KEYS:
            raise BudgetError(
                "budget_detail_redacted",
                f"detail key {key!r} is forbidden in budget evidence",
            )
    try:
        return json.dumps(
            detail, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
    except (TypeError, ValueError) as exc:
        raise BudgetError(
            "budget_invalid_arguments", "detail is not canonical-serializable"
        ) from exc


def make_reservation_key(
    *,
    tenant_id: str,
    run_id: str,
    dimension: str,
    operation_id: str,
    logical_key: str,
    tool_id: str | None = None,
) -> str:
    """Tenant-prefixed canonical reservation idempotency key.

    Embeds run, dimension, logical operation identity (and tool for
    ``per_tool_call``), satisfying the frozen uniqueness contract
    ``(tenant_id, idempotency_key)`` and the W2/W3 shorthand
    ``(budget_id, kind, idempotency_key)`` by construction.
    """
    parts = [
        "t6bud",
        _require_text(tenant_id, field_name="tenant_id"),
        _require_text(run_id, field_name="run_id"),
        _require_text(dimension, field_name="dimension"),
        _require_text(operation_id, field_name="operation_id"),
        _require_text(logical_key, field_name="idempotency_key"),
    ]
    if tool_id is not None:
        parts.append(_require_text(tool_id, field_name="tool_id"))
    return ":".join(parts)


# ---------------------------------------------------------------------------
# Frozen dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BudgetPolicy:
    """Immutable server policy projection (never caller/model supplied)."""

    policy_id: str
    policy_version: str
    dimension: str
    scope: str
    unit: str
    limit_value: Decimal
    estimate_kind: str
    estimate_value: Decimal
    tool_id: str | None = None
    window_seconds: int | None = None
    created_at: datetime | None = None
    token: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        _require_server_handle(self.token)


@dataclass(frozen=True, slots=True)
class BudgetState:
    """Server admission ledger row (run scope or tenant scope)."""

    budget_id: str
    tenant_id: str
    run_id: str | None
    scope_type: str
    dimension: str
    tool_id: str | None
    policy_id: str
    policy_version: str
    limit_value: Decimal
    reserved_amount: Decimal
    committed_amount: Decimal
    released_amount: Decimal
    deadline_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    token: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        _require_server_handle(self.token)

    @property
    def used_amount(self) -> Decimal:
        """Effective used amount (frozen admission invariant formula)."""
        return (
            self.reserved_amount + self.committed_amount - self.released_amount
        )

    @property
    def remaining(self) -> Decimal:
        return self.limit_value - self.used_amount


@dataclass(frozen=True, slots=True)
class BudgetContext:
    """Frozen budget scope per ``(tenant_id, run_id)``.

    Created once by the controller from server policy; recovered by
    ``(tenant_id, run_id)`` on restart. Never reconstructed from serialized
    config and never carries client-supplied limits.
    """

    budget_id: str
    tenant_id: str
    run_id: str
    policy_id: str
    policy_version: str
    run_states: Mapping[tuple[str, str | None], BudgetState]
    tenant_states: Mapping[tuple[str, str | None], BudgetState]
    policies: Mapping[tuple[str, str | None], BudgetPolicy]
    deadline_at: datetime | None = None
    token: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        _require_server_handle(self.token)
        object.__setattr__(
            self, "run_states", MappingProxyType(dict(self.run_states))
        )
        object.__setattr__(
            self, "tenant_states", MappingProxyType(dict(self.tenant_states))
        )
        object.__setattr__(
            self, "policies", MappingProxyType(dict(self.policies))
        )

    def run_state(
        self, dimension: str, tool_id: str | None = None
    ) -> BudgetState | None:
        return self.run_states.get((dimension, tool_id))

    def tenant_state(
        self, dimension: str, tool_id: str | None = None
    ) -> BudgetState | None:
        return self.tenant_states.get((dimension, tool_id))

    def policy(
        self, dimension: str, tool_id: str | None = None
    ) -> BudgetPolicy | None:
        return self.policies.get((dimension, tool_id))

    def remaining(
        self,
        dimension: str,
        tool_id: str | None = None,
        *,
        scope: str = "run",
    ) -> Decimal | None:
        states = self.run_states if scope == "run" else self.tenant_states
        state = states.get((dimension, tool_id))
        return None if state is None else state.remaining


@dataclass(frozen=True, slots=True)
class BudgetReservation:
    """Typed reservation handle. Server-constructed; reference only."""

    reservation_id: str
    budget_id: str
    tenant_budget_id: str
    tenant_id: str
    run_id: str
    operation_id: str
    idempotency_key: str
    dimension: str
    tool_id: str | None
    parent_operation_id: str | None
    estimated_amount: Decimal
    actual_amount: Decimal | None
    status: str
    owner_token: str | None
    claim_epoch: int
    owner_expires_at: datetime | None
    policy_id: str
    policy_version: str
    price_version: str | None
    measurement_source: str | None
    approximate: bool
    created_at: datetime | None = None
    settled_at: datetime | None = None
    reconciled_at: datetime | None = None
    token: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        _require_server_handle(self.token)


@dataclass(frozen=True, slots=True)
class BudgetSettlement:
    """Frozen settlement result projection (state machine section 3)."""

    reservation_id: str
    dimension: str
    settled_amount: Decimal
    measurement_source: str
    outcome: str
    approximate: bool
    price_version: str | None
    claim_epoch: int
    status: str
    token: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        _require_server_handle(self.token)


@dataclass(frozen=True, slots=True)
class BudgetUsageRecord:
    """Append-only measurement/settlement evidence projection."""

    usage_id: int
    reservation_id: str
    tenant_id: str
    run_id: str
    operation_id: str
    dimension: str
    kind: str
    estimated_amount: Decimal
    actual_amount: Decimal | None
    measurement_source: str
    price_version: str | None
    approximate: bool
    recorded_at: datetime | None = None
    token: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        _require_server_handle(self.token)


# ---------------------------------------------------------------------------
# Internal denial signal (audited after the rolled-back admission transaction)
# ---------------------------------------------------------------------------


class _Denial(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        exhausted: bool = False,
        dimension: str | None = None,
        audit_kind: str = "budget_denied",
        payload: dict | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.exhausted = exhausted
        self.dimension = dimension
        self.audit_kind = audit_kind
        self.payload = payload or {}
        super().__init__(message)

    def as_budget_error(self) -> BudgetError:
        if self.exhausted:
            return BudgetExhausted(
                self.code, self.message, dimension=self.dimension
            )
        return BudgetError(self.code, self.message)


# ---------------------------------------------------------------------------
# Row mappers
# ---------------------------------------------------------------------------


def _state_from_row(row: Mapping[str, Any]) -> BudgetState:
    return BudgetState(
        budget_id=row["budget_id"],
        tenant_id=row["tenant_id"],
        run_id=row["run_id"],
        scope_type=row["scope_type"],
        dimension=row["dimension"],
        tool_id=row["tool_id"],
        policy_id=row["policy_id"],
        policy_version=row["policy_version"],
        limit_value=Decimal(row["limit_value"]),
        reserved_amount=Decimal(row["reserved_amount"]),
        committed_amount=Decimal(row["committed_amount"]),
        released_amount=Decimal(row["released_amount"]),
        deadline_at=row["deadline_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        token=_SERVER_TOKEN,
    )


def _policy_from_row(row: Mapping[str, Any]) -> BudgetPolicy:
    return BudgetPolicy(
        policy_id=row["policy_id"],
        policy_version=row["policy_version"],
        dimension=row["dimension"],
        scope=row["scope"],
        unit=row["unit"],
        limit_value=Decimal(row["limit_value"]),
        estimate_kind=row["estimate_kind"],
        estimate_value=Decimal(row["estimate_value"]),
        tool_id=row["tool_id"],
        window_seconds=row["window_seconds"],
        created_at=row["created_at"],
        token=_SERVER_TOKEN,
    )


def _reservation_from_row(row: Mapping[str, Any]) -> BudgetReservation:
    return BudgetReservation(
        reservation_id=row["reservation_id"],
        budget_id=row["budget_id"],
        tenant_budget_id=row["tenant_budget_id"],
        tenant_id=row["tenant_id"],
        run_id=row["run_id"],
        operation_id=row["operation_id"],
        idempotency_key=row["idempotency_key"],
        dimension=row["dimension"],
        tool_id=row["tool_id"],
        parent_operation_id=row["parent_operation_id"],
        estimated_amount=Decimal(row["estimated_amount"]),
        actual_amount=(
            None if row["actual_amount"] is None
            else Decimal(row["actual_amount"])
        ),
        status=row["status"],
        owner_token=row["owner_token"],
        claim_epoch=int(row["claim_epoch"]),
        owner_expires_at=row["owner_expires_at"],
        policy_id=row["policy_id"],
        policy_version=row["policy_version"],
        price_version=row["price_version"],
        measurement_source=row["measurement_source"],
        approximate=bool(row["approximate"]),
        created_at=row["created_at"],
        settled_at=row["settled_at"],
        reconciled_at=row["reconciled_at"],
        token=_SERVER_TOKEN,
    )


def _usage_from_row(row: Mapping[str, Any]) -> BudgetUsageRecord:
    return BudgetUsageRecord(
        usage_id=int(row["usage_id"]),
        reservation_id=row["reservation_id"],
        tenant_id=row["tenant_id"],
        run_id=row["run_id"],
        operation_id=row["operation_id"],
        dimension=row["dimension"],
        kind=row["kind"],
        estimated_amount=Decimal(row["estimated_amount"]),
        actual_amount=(
            None if row["actual_amount"] is None
            else Decimal(row["actual_amount"])
        ),
        measurement_source=row["measurement_source"],
        price_version=row["price_version"],
        approximate=bool(row["approximate"]),
        recorded_at=row["recorded_at"],
        token=_SERVER_TOKEN,
    )


# ---------------------------------------------------------------------------
# BudgetService
# ---------------------------------------------------------------------------


class BudgetService:
    """The single shared Budget Core service (one instance per connection).

    Storage-layer discipline: the service NEVER commits a caller-owned
    transaction. Methods invoked on an idle connection run as one atomic
    service-owned transaction; methods invoked inside an open transaction
    join it and leave commit ownership with the caller.
    """

    def __init__(
        self,
        conn: Any,
        *,
        lock_timeout_seconds: float = 2.0,
        owner_ttl_seconds: float = 600.0,
        max_retries: int = 3,
    ) -> None:
        self.conn = conn
        self.lock_timeout_seconds = float(lock_timeout_seconds)
        self.owner_ttl_seconds = float(owner_ttl_seconds)
        self.max_retries = max(1, int(max_retries))

    # -- lifecycle ---------------------------------------------------------

    @classmethod
    def for_worker(
        cls,
        dsn_or_factory: "str | Callable[[], Any] | None" = None,
        *,
        ensure_schema: bool = False,
        lock_timeout_seconds: float = 2.0,
        owner_ttl_seconds: float = 600.0,
    ) -> "BudgetService":
        """Dedicated worker connection entry point (never the shared event
        connection). Use as a context manager or call :meth:`close`."""
        from .pg import connect

        if dsn_or_factory is None:
            conn = connect()
        elif callable(dsn_or_factory):
            conn = dsn_or_factory()
        elif isinstance(dsn_or_factory, str):
            conn = connect(dsn_or_factory)
        else:
            raise BudgetError(
                "budget_invalid_arguments",
                "dsn_or_factory must be None, a DSN string, or a zero-arg "
                "connection factory",
            )
        if ensure_schema:
            from .pg import ensure_harness_schema

            ensure_harness_schema(conn)
        service = cls(
            conn,
            lock_timeout_seconds=lock_timeout_seconds,
            owner_ttl_seconds=owner_ttl_seconds,
        )
        service._owns_connection = True
        return service

    def close(self) -> None:
        owns = getattr(self, "_owns_connection", False)
        if not owns:
            return
        try:
            if self.conn.info.transaction_status != 0:
                self.conn.rollback()
            try:
                self.conn.execute(f"RESET {RLS_TENANT_GUC}")
            except Exception:  # noqa: BLE001 - connection may be broken
                pass
            self.conn.close()
        finally:
            self._owns_connection = False

    def __enter__(self) -> "BudgetService":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- transaction/audit primitives --------------------------------------

    @contextmanager
    def _transaction(self, tenant_id: str) -> Iterator[None]:
        """Tenant-scoped transaction with ``SET LOCAL lock_timeout``.

        Idle connection: one service-owned transaction (committed/rolled back
        at exit). Open transaction: join it, restore the previous tenant GUC
        on exit, and leave commit ownership with the caller.
        """
        tenant_id = validate_tenant_id(tenant_id)
        conn = self.conn
        in_txn = conn.info.transaction_status != 0
        lock_timeout = f"{max(0.001, self.lock_timeout_seconds):.3f}s"
        if in_txn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT current_setting(%s, true)", (RLS_TENANT_GUC,)
                )
                previous = cur.fetchone()[0]
                cur.execute(
                    "SELECT set_config(%s, %s, true)",
                    ("lock_timeout", lock_timeout),
                )
                cur.execute(
                    "SELECT set_config(%s, %s, true)",
                    (RLS_TENANT_GUC, tenant_id),
                )
            try:
                yield
            finally:
                try:
                    with conn.cursor() as cur:
                        if previous is None:
                            cur.execute(f"RESET {RLS_TENANT_GUC}")
                        else:
                            cur.execute(
                                "SELECT set_config(%s, %s, true)",
                                (RLS_TENANT_GUC, previous),
                            )
                except Exception:  # noqa: BLE001 - aborted caller txn
                    pass
        else:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                    "SELECT set_config(%s, %s, true)",
                    ("lock_timeout", lock_timeout),
                )
                    cur.execute(
                        "SELECT set_config(%s, %s, true)",
                        (RLS_TENANT_GUC, tenant_id),
                    )
                yield

    def _audit(self, kind: str, payload: Mapping[str, Any]) -> None:
        """Same-transaction audit write (M5 dual-write convention)."""
        tenant_id = payload.get("tenant_id")
        run_id = payload.get("run_id")
        if (
            not isinstance(tenant_id, str)
            or not tenant_id.strip()
            or tenant_id.strip().lower() == "unknown"
        ):
            raise BudgetError(
                "budget_audit_failed",
                "audit payload must carry a non-empty tenant_id (fail-closed)",
            )
        body = json.dumps(dict(payload), default=str, sort_keys=True)
        with self.conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {HARNESS_SCHEMA}.audit_events"
                f"(kind, payload_json, tenant_id, run_id) "
                f"VALUES (%s, %s, %s, %s)",
                (kind, body, tenant_id, run_id),
            )

    def _audit_denial_and_raise(self, denial: _Denial) -> None:
        """Persist the denial audit (fail-closed) then raise the typed error.

        Denials roll back the admission transaction first; the audit is
        committed in its own transaction (or the caller's open transaction).
        If the audit itself fails, nothing is authorized and the audit
        failure is raised instead.
        """
        payload = {
            "tenant_id": denial.payload.get("tenant_id"),
            "run_id": denial.payload.get("run_id"),
            "dimension": denial.dimension,
            "reason": denial.code,
            "layer": "L7",
            **{k: v for k, v in denial.payload.items() if k != "tenant_id"},
        }
        tenant_id = payload["tenant_id"]
        try:
            with self._transaction(tenant_id):
                self._audit(denial.audit_kind, payload)
        except BudgetError:
            raise
        except Exception as exc:
            raise BudgetError(
                "budget_audit_failed",
                f"budget denial audit failed: {denial.code}",
            ) from exc
        raise denial.as_budget_error() from None

    # -- policies ----------------------------------------------------------

    def ensure_policies(
        self, policies: Iterable[BudgetPolicy]
    ) -> list[BudgetPolicy]:
        """Insert immutable policy rows (platform path; idempotent).

        Conflicting re-publication of the same policy identity with different
        values is refused; policies are never updated in place.
        """
        wanted: list[BudgetPolicy] = []
        for policy in policies:
            if not isinstance(policy, BudgetPolicy):
                raise BudgetError(
                    "budget_invalid_arguments",
                    "policies must be BudgetPolicy",
                )
            wanted.append(policy)
        if not wanted:
            return []
        with self.conn.transaction():
            with self.conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                for policy in wanted:
                    cur.execute(
                        f"""
                        INSERT INTO {HARNESS_SCHEMA}.budget_policies(
                            policy_id, policy_version, dimension, scope,
                            tool_id, unit, limit_value, estimate_kind,
                            estimate_value, window_seconds)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (policy_id, policy_version, dimension,
                                     scope) DO NOTHING
                        """,
                        (
                            policy.policy_id,
                            policy.policy_version,
                            policy.dimension,
                            policy.scope,
                            policy.tool_id,
                            policy.unit,
                            policy.limit_value,
                            policy.estimate_kind,
                            policy.estimate_value,
                            policy.window_seconds,
                        ),
                    )
                cur.execute(
                    f"""
                    SELECT * FROM {HARNESS_SCHEMA}.budget_policies
                    WHERE policy_id = %s AND policy_version = %s
                    """,
                    (wanted[0].policy_id, wanted[0].policy_version),
                )
                rows = cur.fetchall()
        stored = {
            (row["dimension"], row["scope"], row["tool_id"]): row
            for row in rows
        }
        for policy in wanted:
            row = stored.get((policy.dimension, policy.scope, policy.tool_id))
            if row is None:
                raise BudgetError(
                    "budget_policy_conflict",
                    f"policy row missing after insert: {policy}",
                )
            if (
                row["unit"] != policy.unit
                or Decimal(row["limit_value"]) != policy.limit_value
                or row["estimate_kind"] != policy.estimate_kind
                or Decimal(row["estimate_value"]) != policy.estimate_value
                or row["window_seconds"] != policy.window_seconds
            ):
                raise BudgetError(
                    "budget_policy_conflict",
                    "policy identity already published with different values; "
                    "publish a new policy_version",
                )
        return [_policy_from_row(row) for row in rows]
    # -- budget context ----------------------------------------------------

    def create_budget_context(
        self,
        *,
        tenant_id: str,
        run_id: str,
        policy_id: str = DEFAULT_POLICY_ID,
        policy_version: str = DEFAULT_POLICY_VERSION,
        principal_id: str | None = None,
    ) -> BudgetContext:
        """Controller-only context creation (idempotent, server policies).

        Creates the tenant-scope and run-scope admission ledger rows for every
        policy dimension and returns the frozen context. Workers never create
        or reset budget scopes; recovery re-resolves via
        :meth:`resolve_budget_context`.
        """
        tenant_id = validate_tenant_id(tenant_id)
        _require_simple_text(run_id, field_name="run_id")
        _require_simple_text(policy_id, field_name="policy_id")
        _require_simple_text(policy_version, field_name="policy_version")
        _require_principal(principal_id)
        denial: _Denial | None = None
        context: BudgetContext | None = None
        with self._transaction(tenant_id):
            context, denial = self._create_context_locked(
                tenant_id, run_id, policy_id, policy_version
            )
        if denial is not None:
            self._audit_denial_and_raise(denial)
        assert context is not None
        return context

    def _create_context_locked(
        self,
        tenant_id: str,
        run_id: str,
        policy_id: str,
        policy_version: str,
    ) -> tuple[BudgetContext | None, _Denial | None]:
        cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
        cur.execute(
            f"SELECT tenant_id FROM {HARNESS_SCHEMA}.runs WHERE run_id = %s",
            (run_id,),
        )
        run_row = cur.fetchone()
        if run_row is None:
            return None, _Denial(
                "budget_context_rejected",
                "run is not registered for this tenant (fail-closed)",
                audit_kind="budget_context_rejected",
                payload={
                    "tenant_id": tenant_id, "run_id": run_id,
                    "policy_id": policy_id,
                    "policy_version": policy_version,
                },
            )
        cur.execute(
            f"""
            SELECT * FROM {HARNESS_SCHEMA}.budget_policies
            WHERE policy_id = %s AND policy_version = %s
            ORDER BY dimension, scope, COALESCE(tool_id, '')
            """,
            (policy_id, policy_version),
        )
        prows = cur.fetchall()
        if not prows:
            return None, _Denial(
                "budget_context_rejected",
                "budget policy not found in the server catalog",
                audit_kind="budget_context_rejected",
                payload={
                    "tenant_id": tenant_id, "run_id": run_id,
                    "policy_id": policy_id,
                    "policy_version": policy_version,
                },
            )
        root = f"bg:{tenant_id}:{run_id}"
        run_states: dict[tuple[str, str | None], BudgetState] = {}
        tenant_states: dict[tuple[str, str | None], BudgetState] = {}
        policies: dict[tuple[str, str | None], BudgetPolicy] = {}
        for prow in prows:
            policy = _policy_from_row(prow)
            # Operation-scope policies are W1-unsupported; reservations always
            # require BOTH run and tenant ledger rows, so operation-scope
            # rows stay catalog-only and are never admitted here.
            if policy.scope == "operation":
                continue
            tool = (
                policy.tool_id if policy.dimension == "per_tool_call" else None
            )
            key = (policy.dimension, tool)
            policies[key] = policy
            if policy.scope == "run":
                budget_id = f"{root}:run:{policy.dimension}"
                if tool:
                    budget_id += f":{tool}"
                deadline_param = (
                    policy.limit_value if policy.dimension == "time" else None
                )
                cur.execute(
                    f"""
                    INSERT INTO {HARNESS_SCHEMA}.budget_state(
                        budget_id, tenant_id, run_id, scope_type, dimension,
                        tool_id, policy_id, policy_version, limit_value,
                        deadline_at)
                    VALUES (%s, %s, %s, 'run', %s, %s, %s, %s, %s,
                            CASE WHEN %s::numeric IS NULL THEN NULL
                                 ELSE now()
                                      + (%s::numeric * interval '1 second')
                            END)
                    ON CONFLICT (budget_id) DO NOTHING
                    """,
                    (
                        budget_id, tenant_id, run_id, policy.dimension, tool,
                        policy.policy_id, policy.policy_version,
                        policy.limit_value, deadline_param, deadline_param,
                    ),
                )
                state_row = self._load_state_row(cur, budget_id)
                denial = self._require_state_row(
                    state_row, policy, tenant_id, run_id, budget_id
                )
                if denial is not None:
                    return None, denial
                run_states[key] = _state_from_row(state_row)
            else:  # tenant scope (run_id IS NULL)
                budget_id = f"bt:{tenant_id}:{policy.dimension}"
                if tool:
                    budget_id += f":{tool}"
                cur.execute(
                    f"""
                    INSERT INTO {HARNESS_SCHEMA}.budget_state(
                        budget_id, tenant_id, run_id, scope_type, dimension,
                        tool_id, policy_id, policy_version, limit_value,
                        deadline_at)
                    VALUES (%s, %s, NULL, 'tenant', %s, %s, %s, %s, %s, NULL)
                    ON CONFLICT (budget_id) DO NOTHING
                    """,
                    (
                        budget_id, tenant_id, policy.dimension, tool,
                        policy.policy_id, policy.policy_version,
                        policy.limit_value,
                    ),
                )
                state_row = self._load_state_row(cur, budget_id)
                denial = self._require_state_row(
                    state_row, policy, tenant_id, run_id, budget_id
                )
                if denial is not None:
                    return None, denial
                tenant_states[key] = _state_from_row(state_row)
        if not run_states:
            return None, _Denial(
                "budget_context_rejected",
                "policy set contains no run-scope dimensions",
                audit_kind="budget_context_rejected",
                payload={
                    "tenant_id": tenant_id, "run_id": run_id,
                    "policy_id": policy_id,
                    "policy_version": policy_version,
                },
            )
        deadline = getattr(run_states.get(("time", None)), "deadline_at", None)
        context = BudgetContext(
            budget_id=root,
            tenant_id=tenant_id,
            run_id=run_id,
            policy_id=policy_id,
            policy_version=policy_version,
            run_states=run_states,
            tenant_states=tenant_states,
            policies=policies,
            deadline_at=deadline,
            token=_SERVER_TOKEN,
        )
        return context, None

    def _require_state_row(self, state_row, policy, tenant_id, run_id, budget_id):
        if state_row is None:
            return _Denial(
                "budget_context_rejected",
                "budget state row missing after insert (fail-closed)",
                audit_kind="budget_context_rejected",
                payload={
                    "tenant_id": tenant_id, "run_id": run_id,
                    "budget_id": budget_id,
                },
            )
        if (
            state_row["policy_id"] != policy.policy_id
            or state_row["policy_version"] != policy.policy_version
            or Decimal(state_row["limit_value"]) != policy.limit_value
            or state_row["scope_type"] != policy.scope
        ):
            return _Denial(
                "budget_context_rejected",
                "existing budget state conflicts with the immutable policy",
                audit_kind="budget_context_rejected",
                payload={
                    "tenant_id": tenant_id, "run_id": run_id,
                    "budget_id": budget_id,
                },
            )
        return None

    @staticmethod
    def _load_state_row(cur, budget_id: str):
        cur.execute(
            f"SELECT * FROM {HARNESS_SCHEMA}.budget_state "
            f"WHERE budget_id = %s",
            (budget_id,),
        )
        return cur.fetchone()

    def resolve_budget_context(
        self,
        *,
        tenant_id: str,
        run_id: str,
        policy_id: str = DEFAULT_POLICY_ID,
        policy_version: str = DEFAULT_POLICY_VERSION,
    ) -> BudgetContext:
        """Recovery/restart re-resolution by ``(tenant_id, run_id)``.

        Fails closed (audit ``budget_context_rejected``) when the run, policy
        or admission ledger rows are missing or conflict. Never keyed by
        attempt/job/worker id.
        """
        tenant_id = validate_tenant_id(tenant_id)
        _require_simple_text(run_id, field_name="run_id")
        _require_simple_text(policy_id, field_name="policy_id")
        _require_simple_text(policy_version, field_name="policy_version")
        denial: _Denial | None = None
        context: BudgetContext | None = None
        with self._transaction(tenant_id):
            context, denial = self._resolve_context_locked(
                tenant_id, run_id, policy_id, policy_version
            )
        if denial is not None:
            self._audit_denial_and_raise(denial)
        assert context is not None
        return context

    def get_budget_context(
        self,
        *,
        tenant_id: str,
        run_id: str,
        policy_id: str = DEFAULT_POLICY_ID,
        policy_version: str = DEFAULT_POLICY_VERSION,
    ) -> BudgetContext | None:
        """Non-raising variant of :meth:`resolve_budget_context` (probes)."""
        try:
            return self.resolve_budget_context(
                tenant_id=tenant_id,
                run_id=run_id,
                policy_id=policy_id,
                policy_version=policy_version,
            )
        except BudgetError:
            return None

    def _resolve_context_locked(
        self,
        tenant_id: str,
        run_id: str,
        policy_id: str,
        policy_version: str,
    ) -> tuple[BudgetContext | None, _Denial | None]:
        cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
        cur.execute(
            f"SELECT tenant_id FROM {HARNESS_SCHEMA}.runs WHERE run_id = %s",
            (run_id,),
        )
        if cur.fetchone() is None:
            return None, _Denial(
                "budget_context_rejected",
                "run is not registered for this tenant (fail-closed)",
                audit_kind="budget_context_rejected",
                payload={
                    "tenant_id": tenant_id, "run_id": run_id,
                    "policy_id": policy_id,
                    "policy_version": policy_version,
                },
            )
        cur.execute(
            f"""
            SELECT * FROM {HARNESS_SCHEMA}.budget_state
            WHERE tenant_id = %s
              AND policy_id = %s AND policy_version = %s
              AND (run_id = %s OR (run_id IS NULL AND scope_type = 'tenant'))
            ORDER BY budget_id
            """,
            (tenant_id, policy_id, policy_version, run_id),
        )
        rows = cur.fetchall()
        if not rows:
            return None, _Denial(
                "budget_context_rejected",
                "budget state rows not found for (tenant_id, run_id)",
                audit_kind="budget_context_rejected",
                payload={
                    "tenant_id": tenant_id, "run_id": run_id,
                    "policy_id": policy_id,
                    "policy_version": policy_version,
                },
            )
        run_states = {}
        tenant_states = {}
        for row in rows:
            state = _state_from_row(row)
            key = (state.dimension, state.tool_id)
            if state.scope_type == "run":
                run_states[key] = state
            elif state.scope_type == "tenant":
                tenant_states[key] = state
        for key, state in run_states.items():
            if tenant_states.get(key) is None:
                return None, _Denial(
                    "budget_context_rejected",
                    "run-scope dimension lacks its tenant-scope ledger row "
                    "(fail-closed)",
                    audit_kind="budget_context_rejected",
                    payload={
                        "tenant_id": tenant_id, "run_id": run_id,
                        "dimension": state.dimension,
                        "tool_id": state.tool_id,
                    },
                )
        deadline = getattr(run_states.get(("time", None)), "deadline_at", None)
        context = BudgetContext(
            budget_id=f"bg:{tenant_id}:{run_id}",
            tenant_id=tenant_id,
            run_id=run_id,
            policy_id=policy_id,
            policy_version=policy_version,
            run_states=run_states,
            tenant_states=tenant_states,
            # Resolved contexts carry ledger-backed limit projections; the
            # authoritative estimate source stays the immutable policy row.
            policies={
                key: BudgetPolicy(
                    policy_id=state.policy_id,
                    policy_version=state.policy_version,
                    dimension=state.dimension,
                    scope="run",
                    unit=state.dimension,
                    limit_value=state.limit_value,
                    estimate_kind="derived",
                    estimate_value=Decimal(0),
                    tool_id=state.tool_id,
                    token=_SERVER_TOKEN,
                )
                for key, state in run_states.items()
            },
            deadline_at=deadline,
            token=_SERVER_TOKEN,
        )
        return context, None
    # -- atomic reservation ------------------------------------------------

    def reserve(
        self,
        ctx: BudgetContext,
        *,
        dimension: str,
        operation_id: str,
        idempotency_key: str,
        owner_token: str,
        principal_id: str | None = None,
        tool_id: str | None = None,
        parent_operation_id: str | None = None,
        estimated_amount: Any = None,
        price_version: str | None = None,
        owner_ttl_seconds: float | None = None,
    ) -> BudgetReservation:
        """Atomic L7 reservation (one PostgreSQL transaction).

        Locks the run-scope ledger row, then the tenant-scope ledger row,
        verifies headroom/deadline/concurrency/retry admission for BOTH
        scopes, inserts the idempotent reservation and updates both ledger
        rows. The same idempotency key returns the existing reservation; it
        never creates a second hold.
        """
        self._validate_context(ctx)
        if dimension not in RESERVABLE_DIMENSIONS:
            raise BudgetError(
                "budget_invalid_arguments",
                f"unreservable dimension {dimension!r}",
            )
        if dimension == "concurrency":
            raise BudgetError(
                "budget_invalid_arguments",
                "concurrency is enforced at admission; reserve the guarded "
                "dimension instead",
            )
        if dimension == "per_tool_call" and not tool_id:
            raise BudgetError(
                "budget_invalid_arguments", "per_tool_call requires tool_id"
            )
        if dimension == "subagent" and not parent_operation_id:
            raise BudgetError(
                "budget_invalid_arguments", "subagent requires parent_operation_id"
            )
        if dimension == "cost" and not price_version:
            raise BudgetError(
                "budget_invalid_arguments",
                "cost reservation requires price_version",
            )
        tenant_id = validate_tenant_id(ctx.tenant_id)
        _require_simple_text(ctx.run_id, field_name="run_id")
        _require_simple_text(operation_id, field_name="operation_id")
        _require_text(idempotency_key, field_name="idempotency_key")
        _require_simple_text(owner_token, field_name="owner_token")
        _require_principal(principal_id)
        key = (dimension, tool_id)
        policy = ctx.policies.get(key)
        if policy is None:
            raise BudgetError(
                "budget_policy_missing",
                f"no policy for dimension {dimension!r}",
            )
        if estimated_amount is None:
            estimate = policy.estimate_value
            if estimate <= 0:
                raise BudgetError(
                    "budget_invalid_arguments",
                    "policy estimate is zero; estimated_amount is required",
                )
            estimate = _amount(estimate)
        else:
            estimate = _amount(estimated_amount)
            if estimate <= 0:
                raise BudgetError(
                    "budget_invalid_arguments",
                    "estimated_amount must be positive",
                )
        canonical_key = make_reservation_key(
            tenant_id=tenant_id,
            run_id=ctx.run_id,
            dimension=dimension,
            operation_id=operation_id,
            logical_key=idempotency_key,
            tool_id=tool_id,
        )
        ttl = (
            self.owner_ttl_seconds
            if owner_ttl_seconds is None
            else float(owner_ttl_seconds)
        )
        base_payload = {
            "tenant_id": tenant_id,
            "run_id": ctx.run_id,
            "operation_id": operation_id,
            "policy_id": ctx.policy_id,
            "policy_version": ctx.policy_version,
            "idempotency_key": canonical_key,
            "principal_id": principal_id,
        }
        joined = self.conn.info.transaction_status != 0
        attempt = 0
        while True:
            attempt += 1
            try:
                with self._transaction(tenant_id):
                    reservation, denial = self._reserve_locked(
                        ctx,
                        dimension=dimension,
                        tool_id=tool_id,
                        parent_operation_id=parent_operation_id,
                        operation_id=operation_id,
                        canonical_key=canonical_key,
                        owner_token=owner_token,
                        estimated_amount=estimate,
                        price_version=price_version,
                        ttl_seconds=ttl,
                        base_payload=base_payload,
                    )
            except Exception as exc:  # noqa: BLE001 - narrowed below
                lock_timeout = (
                    psycopg is not None
                    and isinstance(exc, psycopg.errors.LockNotAvailable)
                )
                if not lock_timeout or joined or attempt >= self.max_retries:
                    if lock_timeout:
                        self._audit_denial_and_raise(
                            _Denial(
                                "budget_lock_timeout",
                                "budget admission lock wait exceeded "
                                "lock_timeout (fail-closed)",
                                dimension=dimension,
                                payload=base_payload,
                            )
                        )
                    raise
                time.sleep(0.05 * attempt)
                continue
            if denial is not None:
                self._audit_denial_and_raise(denial)
            assert reservation is not None
            return reservation

    def _reserve_locked(
        self,
        ctx: BudgetContext,
        *,
        dimension: str,
        tool_id: str | None,
        parent_operation_id: str | None,
        operation_id: str,
        canonical_key: str,
        owner_token: str,
        estimated_amount: Decimal,
        price_version: str | None,
        ttl_seconds: float,
        base_payload: dict,
    ) -> tuple[BudgetReservation | None, _Denial | None]:
        cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
        tenant_id = ctx.tenant_id
        run_id = ctx.run_id
        key = (dimension, tool_id)
        run_state = ctx.run_states.get(key)
        tenant_state = ctx.tenant_states.get(key)
        if run_state is None or tenant_state is None:
            return None, _Denial(
                "budget_state_missing",
                "run/tenant admission ledger rows missing for dimension "
                "(fail-closed)",
                dimension=dimension,
                payload=base_payload,
            )
        # Server deadline check (run-scope time row governs ALL reservations).
        time_state = ctx.run_states.get(("time", None))
        if time_state is not None and time_state.deadline_at is not None:
            cur.execute(
                "SELECT (now() >= %s::timestamptz) AS expired",
                (time_state.deadline_at,),
            )
            if cur.fetchone()["expired"]:
                return None, _Denial(
                    "TIME_BUDGET_EXHAUSTED",
                    "server deadline reached; no new reservation admitted",
                    exhausted=True,
                    dimension="time",
                    payload=base_payload,
                )
        # Deterministic lock order (frozen): run scope, then tenant scope.
        cur.execute(
            f"SELECT * FROM {HARNESS_SCHEMA}.budget_state "
            f"WHERE budget_id = %s FOR UPDATE",
            (run_state.budget_id,),
        )
        run_row = cur.fetchone()
        if run_row is None:
            return None, _Denial(
                "budget_state_missing",
                "run-scope admission ledger row missing (fail-closed)",
                dimension=dimension,
                payload=base_payload,
            )
        cur.execute(
            f"SELECT * FROM {HARNESS_SCHEMA}.budget_state "
            f"WHERE budget_id = %s FOR UPDATE",
            (tenant_state.budget_id,),
        )
        tenant_row = cur.fetchone()
        if tenant_row is None:
            return None, _Denial(
                "budget_state_missing",
                "tenant-scope admission ledger row missing (fail-closed)",
                dimension=dimension,
                payload=base_payload,
            )
        # Concurrency admission (live RESERVED/UNKNOWN reservations).
        run_conc = ctx.run_states.get(("concurrency", None))
        if run_conc is not None:
            cur.execute(
                f"""
                SELECT count(*) AS n
                FROM {HARNESS_SCHEMA}.budget_reservations
                WHERE tenant_id = %s AND run_id = %s
                  AND status IN ('RESERVED', 'UNKNOWN')
                """,
                (tenant_id, run_id),
            )
            if Decimal(cur.fetchone()["n"]) + 1 > run_conc.limit_value:
                return None, _Denial(
                    "CONCURRENCY_BUDGET_EXHAUSTED",
                    "run-scope live reservation limit reached",
                    exhausted=True,
                    dimension=dimension,
                    payload=base_payload,
                )
        tenant_conc = ctx.tenant_states.get(("concurrency", None))
        if tenant_conc is not None:
            cur.execute(
                f"""
                SELECT count(*) AS n
                FROM {HARNESS_SCHEMA}.budget_reservations
                WHERE tenant_id = %s AND status IN ('RESERVED', 'UNKNOWN')
                """,
                (tenant_id,),
            )
            if Decimal(cur.fetchone()["n"]) + 1 > tenant_conc.limit_value:
                return None, _Denial(
                    "CONCURRENCY_BUDGET_EXHAUSTED",
                    "tenant-scope live reservation limit reached",
                    exhausted=True,
                    dimension=dimension,
                    payload=base_payload,
                )
        # Retry admission: attempt N must settle before attempt N+1.
        if dimension == "retry":
            cur.execute(
                f"""
                SELECT idempotency_key, status
                FROM {HARNESS_SCHEMA}.budget_reservations
                WHERE tenant_id = %s AND run_id = %s AND operation_id = %s
                """,
                (tenant_id, run_id, operation_id),
            )
            attempts = [
                (row["idempotency_key"], row["status"])
                for row in cur.fetchall()
                if row["idempotency_key"] != canonical_key
            ]
            if any(
                status in ("RESERVED", "UNKNOWN")
                for _, status in attempts
            ):
                return None, _Denial(
                    "RETRY_BUDGET_EXHAUSTED",
                    "previous attempt for this operation is not settled",
                    exhausted=True,
                    dimension=dimension,
                    payload=base_payload,
                )
            run_retry = ctx.run_states.get(("retry", None))
            if run_retry is not None and (
                Decimal(len({k for k, _ in attempts})) + 1
                > run_retry.limit_value
            ):
                return None, _Denial(
                    "RETRY_BUDGET_EXHAUSTED",
                    "retry attempt limit reached for this operation",
                    exhausted=True,
                    dimension=dimension,
                    payload=base_payload,
                )
        # Admission invariant (frozen) on BOTH locked ledger rows.
        for row, scope_name in ((run_row, "run"), (tenant_row, "tenant")):
            used = (
                Decimal(row["reserved_amount"])
                + Decimal(row["committed_amount"])
                - Decimal(row["released_amount"])
            )
            if used + estimated_amount > Decimal(row["limit_value"]):
                return None, _Denial(
                    EXHAUSTION_REASON_BY_DIMENSION[dimension],
                    f"{scope_name}-scope {dimension} budget exhausted",
                    exhausted=True,
                    dimension=dimension,
                    payload=base_payload,
                )
        # Idempotent reservation insert (authoritative uniqueness).
        reservation_id = f"br-{uuid.uuid4().hex}"
        cur.execute(
            f"""
            INSERT INTO {HARNESS_SCHEMA}.budget_reservations(
                reservation_id, budget_id, tenant_budget_id, tenant_id,
                run_id, operation_id, idempotency_key, dimension, tool_id,
                parent_operation_id, estimated_amount, status, owner_token,
                claim_epoch, owner_expires_at, policy_id, policy_version,
                price_version)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'RESERVED',
                    %s, 1, now() + (%s::numeric * interval '1 second'),
                    %s, %s, %s)
            ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
            RETURNING reservation_id
            """,
            (
                reservation_id, run_row["budget_id"], tenant_row["budget_id"],
                tenant_id, run_id, operation_id, canonical_key, dimension,
                tool_id, parent_operation_id, estimated_amount, owner_token,
                float(ttl_seconds), ctx.policy_id, ctx.policy_version,
                price_version,
            ),
        )
        inserted = cur.fetchone()
        if inserted is None:
            cur.execute(
                f"""
                SELECT * FROM {HARNESS_SCHEMA}.budget_reservations
                WHERE tenant_id = %s AND idempotency_key = %s
                """,
                (tenant_id, canonical_key),
            )
            existing_row = cur.fetchone()
            if existing_row is None:
                return None, _Denial(
                    "budget_state_missing",
                    "idempotent reservation row disappeared (fail-closed)",
                    dimension=dimension,
                    payload=base_payload,
                )
            existing = _reservation_from_row(existing_row)
            if (
                existing.run_id != run_id
                or existing.operation_id != operation_id
                or existing.dimension != dimension
                or existing.tool_id != tool_id
                or existing.estimated_amount != estimated_amount
                or existing.parent_operation_id != parent_operation_id
                or (existing.price_version or None) != (price_version or None)
            ):
                return None, _Denial(
                    "budget_idempotency_conflict",
                    "idempotency key already bound to a different "
                    "reservation payload",
                    dimension=dimension,
                    payload=base_payload,
                )
            if existing.status == "UNKNOWN":
                return None, _Denial(
                    "BUDGET_RECONCILIATION_REQUIRED",
                    "replayed reservation is UNKNOWN; verifier/sweep "
                    "resolution required (no generic UNKNOWN -> RESERVED)",
                    exhausted=True,
                    dimension=dimension,
                    payload=base_payload,
                )
            return existing, None
        # Ledger updates under the row locks (guarded by the invariant).
        for row, scope_name in ((run_row, "run"), (tenant_row, "tenant")):
            cur.execute(
                f"""
                UPDATE {HARNESS_SCHEMA}.budget_state
                SET reserved_amount = reserved_amount + %s,
                    updated_at = now()
                WHERE budget_id = %s
                  AND reserved_amount + committed_amount - released_amount
                      + %s <= limit_value
                RETURNING budget_id
                """,
                (estimated_amount, row["budget_id"], estimated_amount),
            )
            if cur.fetchone() is None:
                return None, _Denial(
                    EXHAUSTION_REASON_BY_DIMENSION[dimension],
                    f"{scope_name}-scope admission lost the guarded ledger "
                    "update (fail-closed)",
                    exhausted=True,
                    dimension=dimension,
                    payload=base_payload,
                )
        self._audit(
            "budget_reserved",
            {
                **base_payload,
                "reservation_id": reservation_id,
                "budget_id": run_row["budget_id"],
                "tenant_budget_id": tenant_row["budget_id"],
                "dimension": dimension,
                "tool_id": tool_id,
                "estimated_amount": str(estimated_amount),
                "claim_epoch": 1,
            },
        )
        cur.execute(
            f"SELECT * FROM {HARNESS_SCHEMA}.budget_reservations "
            f"WHERE reservation_id = %s",
            (reservation_id,),
        )
        return _reservation_from_row(cur.fetchone()), None
    # -- settlement --------------------------------------------------------

    def settle(
        self,
        reservation: BudgetReservation,
        *,
        measurement_source: str,
        actual_amount: Any = None,
        price_version: str | None = None,
        approximate: bool | None = None,
        detail: dict | None = None,
    ) -> BudgetSettlement:
        """Settle a RESERVED hold as consumed (fenced, one transaction).

        - UNKNOWN reservations must be resolved via :meth:`reconcile` /
          :meth:`sweep_unknown` (never silently settled as zero).
        - missing usage never settles as zero: provider/executor reports
          require ``actual_amount``; estimate fallbacks settle at the
          reservation estimate with ``approximate=true``.
        - idempotent: the same ``(reservation_id, measurement_source)``
          returns the original result; conflicting payloads are rejected and
          audited.
        """
        self._validate_reservation(reservation)
        if measurement_source not in MEASUREMENT_SOURCES:
            raise BudgetError(
                "budget_invalid_arguments",
                f"invalid measurement_source {measurement_source!r}",
            )
        tenant_id = validate_tenant_id(reservation.tenant_id)
        denial: _Denial | None = None
        settlement: BudgetSettlement | None = None
        with self._transaction(tenant_id):
            settlement, denial = self._settle_locked(
                reservation,
                measurement_source=measurement_source,
                actual_amount=actual_amount,
                price_version=price_version,
                approximate=approximate,
                detail=detail,
            )
        if denial is not None:
            self._audit_denial_and_raise(denial)
        assert settlement is not None
        return settlement

    def _settle_locked(
        self,
        reservation: BudgetReservation,
        *,
        measurement_source: str,
        actual_amount: Any,
        price_version: str | None,
        approximate: bool | None,
        detail: dict | None,
    ) -> tuple[BudgetSettlement | None, _Denial | None]:
        cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
        denial = self._load_and_verify_reservation(cur, reservation)
        if denial is not None:
            return None, denial
        cur.execute(
            f"SELECT * FROM {HARNESS_SCHEMA}.budget_reservations "
            f"WHERE reservation_id = %s FOR UPDATE",
            (reservation.reservation_id,),
        )
        row = cur.fetchone()
        status = row["status"]
        if status in ("COMMITTED", "RELEASED"):
            return self._replay_settlement(cur, row, actual_amount), None
        if status == "UNKNOWN":
            return None, _Denial(
                "BUDGET_RECONCILIATION_REQUIRED",
                "UNKNOWN reservation requires verifier/sweep resolution",
                exhausted=True,
                dimension=row["dimension"],
                payload=self._reservation_payload(row),
            )
        # RESERVED: fenced owner settlement.
        if (
            row["owner_token"] != reservation.owner_token
            or int(row["claim_epoch"]) != int(reservation.claim_epoch)
        ):
            return None, _Denial(
                "budget_owner_fence",
                "settlement lost the owner fence (epoch/token mismatch)",
                dimension=row["dimension"],
                payload=self._reservation_payload(row),
            )
        if row["owner_expires_at"] is not None:
            cur.execute(
                "SELECT (now() > %s::timestamptz) AS expired",
                (row["owner_expires_at"],),
            )
            if cur.fetchone()["expired"]:
                return None, _Denial(
                    "BUDGET_RECONCILIATION_REQUIRED",
                    "owner claim expired; reclaim/sweep required",
                    exhausted=True,
                    dimension=row["dimension"],
                    payload=self._reservation_payload(row),
                )
        estimated = Decimal(row["estimated_amount"])
        if measurement_source == "unknown_keep_estimate":
            return self._mark_unknown_locked(
                cur, row, reason="unknown_keep_estimate",
                crash_reference=None,
                fenced=(reservation.owner_token, int(reservation.claim_epoch)),
            )
        if actual_amount is None:
            if measurement_source in ("provider_report", "executor_report"):
                return None, _Denial(
                    "budget_missing_usage",
                    "provider/executor settlement requires actual_amount; "
                    "missing usage is never settled as zero",
                    dimension=row["dimension"],
                    payload=self._reservation_payload(row),
                )
            if measurement_source == "zero_cache_hit":
                actual = Decimal(0)
                approximate = False if approximate is None else approximate
            else:
                actual = estimated
                approximate = True if approximate is None else approximate
        else:
            actual = _amount(actual_amount)
            approximate = False if approximate is None else bool(approximate)
        effective_price = price_version or row["price_version"]
        if row["dimension"] == "cost" and not effective_price:
            return None, _Denial(
                "budget_invalid_arguments",
                "cost settlement requires price_version",
                dimension=row["dimension"],
                payload=self._reservation_payload(row),
            )
        cur.execute(
            f"""
            UPDATE {HARNESS_SCHEMA}.budget_reservations
            SET status = 'COMMITTED', actual_amount = %s,
                measurement_source = %s,
                price_version = COALESCE(%s, price_version),
                approximate = %s, settled_at = now(),
                owner_token = NULL, owner_expires_at = NULL
            WHERE reservation_id = %s AND status = 'RESERVED'
              AND owner_token = %s AND claim_epoch = %s
            RETURNING *
            """,
            (
                actual, measurement_source, effective_price or None,
                bool(approximate), reservation.reservation_id,
                reservation.owner_token, int(reservation.claim_epoch),
            ),
        )
        updated = cur.fetchone()
        if updated is None:
            return None, _Denial(
                "budget_owner_fence",
                "settlement lost the fenced update (concurrent transition)",
                dimension=row["dimension"],
                payload=self._reservation_payload(row),
            )
        self._ledger_delta(
            cur, updated["budget_id"], updated["tenant_budget_id"],
            committed=actual, released=estimated,
        )
        self._insert_usage_locked(
            cur, updated, kind="settlement", actual=actual,
            measurement_source=measurement_source,
            price_version=effective_price or None,
            approximate=bool(approximate), detail=detail,
        )
        self._audit(
            "budget_settled",
            {
                **self._reservation_payload(updated),
                "settled_amount": str(actual),
                "measurement_source": measurement_source,
                "approximate": bool(approximate),
                "outcome": "committed",
            },
        )
        return BudgetSettlement(
            reservation_id=updated["reservation_id"],
            dimension=updated["dimension"],
            settled_amount=actual,
            measurement_source=measurement_source,
            outcome="committed",
            approximate=bool(approximate),
            price_version=effective_price or None,
            claim_epoch=int(updated["claim_epoch"]),
            status="COMMITTED",
            token=_SERVER_TOKEN,
        ), None

    def _replay_settlement(
        self, cur, row, actual_amount: Any
    ) -> BudgetSettlement:
        cur.execute(
            f"""
            SELECT * FROM {HARNESS_SCHEMA}.budget_usage_records
            WHERE reservation_id = %s AND kind = 'settlement'
            ORDER BY usage_id LIMIT 1
            """,
            (row["reservation_id"],),
        )
        usage = cur.fetchone()
        if usage is None:
            raise BudgetError(
                "budget_state_corrupt",
                "terminal reservation lacks its settlement usage record",
            )
        if (
            actual_amount is not None
            and row["actual_amount"] is not None
            and Decimal(row["actual_amount"]) != _amount(actual_amount)
        ):
            raise BudgetError(
                "budget_usage_conflict",
                "replayed settlement payload conflicts with the original "
                "measurement",
            )
        outcome = "committed" if row["status"] == "COMMITTED" else "released"
        return BudgetSettlement(
            reservation_id=row["reservation_id"],
            dimension=row["dimension"],
            settled_amount=(
                Decimal(row["actual_amount"])
                if row["status"] == "COMMITTED"
                else Decimal(row["estimated_amount"])
            ),
            measurement_source=usage["measurement_source"],
            outcome=outcome,
            approximate=bool(row["approximate"]),
            price_version=row["price_version"],
            claim_epoch=int(row["claim_epoch"]),
            status=row["status"],
            token=_SERVER_TOKEN,
        )

    def release(
        self,
        reservation: BudgetReservation,
        *,
        reason: str,
        measurement_source: str = "owner_release",
        detail: dict | None = None,
    ) -> BudgetSettlement:
        """Fenced release of an unexecuted RESERVED hold (one transaction).

        The release reason is encoded in the audit payload
        (``budget_released``); no consumption is recorded.
        """
        self._validate_reservation(reservation)
        if measurement_source not in MEASUREMENT_SOURCES:
            raise BudgetError(
                "budget_invalid_arguments",
                f"invalid measurement_source {measurement_source!r}",
            )
        _require_simple_text(reason, field_name="release reason")
        tenant_id = validate_tenant_id(reservation.tenant_id)
        denial: _Denial | None = None
        settlement: BudgetSettlement | None = None
        with self._transaction(tenant_id):
            settlement, denial = self._release_locked(
                reservation, reason=reason,
                measurement_source=measurement_source, detail=detail,
            )
        if denial is not None:
            self._audit_denial_and_raise(denial)
        assert settlement is not None
        return settlement

    def _release_locked(
        self,
        reservation: BudgetReservation,
        *,
        reason: str,
        measurement_source: str,
        detail: dict | None,
    ) -> tuple[BudgetSettlement | None, _Denial | None]:
        cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
        denial = self._load_and_verify_reservation(cur, reservation)
        if denial is not None:
            return None, denial
        cur.execute(
            f"SELECT * FROM {HARNESS_SCHEMA}.budget_reservations "
            f"WHERE reservation_id = %s FOR UPDATE",
            (reservation.reservation_id,),
        )
        row = cur.fetchone()
        if row["status"] == "RELEASED":
            return self._replay_settlement(cur, row, None), None
        if row["status"] in ("COMMITTED", "UNKNOWN"):
            return None, _Denial(
                "budget_terminal_transition",
                f"cannot release a {row['status']} reservation",
                dimension=row["dimension"],
                payload=self._reservation_payload(row),
            )
        if (
            row["owner_token"] != reservation.owner_token
            or int(row["claim_epoch"]) != int(reservation.claim_epoch)
        ):
            return None, _Denial(
                "budget_owner_fence",
                "release lost the owner fence (epoch/token mismatch)",
                dimension=row["dimension"],
                payload=self._reservation_payload(row),
            )
        estimated = Decimal(row["estimated_amount"])
        cur.execute(
            f"""
            UPDATE {HARNESS_SCHEMA}.budget_reservations
            SET status = 'RELEASED', measurement_source = %s,
                settled_at = now(), owner_token = NULL,
                owner_expires_at = NULL
            WHERE reservation_id = %s AND status = 'RESERVED'
              AND owner_token = %s AND claim_epoch = %s
            RETURNING *
            """,
            (
                measurement_source, reservation.reservation_id,
                reservation.owner_token, int(reservation.claim_epoch),
            ),
        )
        updated = cur.fetchone()
        if updated is None:
            return None, _Denial(
                "budget_owner_fence",
                "release lost the fenced update (concurrent transition)",
                dimension=row["dimension"],
                payload=self._reservation_payload(row),
            )
        self._ledger_delta(
            cur, updated["budget_id"], updated["tenant_budget_id"],
            committed=Decimal(0), released=estimated,
        )
        self._insert_usage_locked(
            cur, updated, kind="settlement", actual=None,
            measurement_source=measurement_source,
            price_version=updated["price_version"], approximate=False,
            detail=detail,
        )
        self._audit(
            "budget_released",
            {
                **self._reservation_payload(updated),
                "measurement_source": measurement_source,
                "release_reason": reason,
                "outcome": "released",
            },
        )
        return BudgetSettlement(
            reservation_id=updated["reservation_id"],
            dimension=updated["dimension"],
            settled_amount=estimated,
            measurement_source=measurement_source,
            outcome="released",
            approximate=False,
            price_version=updated["price_version"],
            claim_epoch=int(updated["claim_epoch"]),
            status="RELEASED",
            token=_SERVER_TOKEN,
        ), None

    def mark_unknown(
        self,
        reservation: BudgetReservation,
        *,
        reason: str,
        crash_reference: str | None = None,
        detail: dict | None = None,
    ) -> BudgetSettlement:
        """Fenced RESERVED -> UNKNOWN transition (crash/lost outcome).

        The hold stays frozen (never silently refunded or settled as zero)
        until a verifier resolves it or the conservative sweep expires it.
        """
        self._validate_reservation(reservation)
        _require_simple_text(reason, field_name="unknown reason")
        if crash_reference is not None:
            _require_simple_text(crash_reference, field_name="crash_reference")
        tenant_id = validate_tenant_id(reservation.tenant_id)
        denial: _Denial | None = None
        settlement: BudgetSettlement | None = None
        with self._transaction(tenant_id):
            settlement, denial = self._mark_unknown_for_owner(
                reservation, reason=reason,
                crash_reference=crash_reference, detail=detail,
            )
        if denial is not None:
            self._audit_denial_and_raise(denial)
        assert settlement is not None
        return settlement

    def _mark_unknown_for_owner(
        self,
        reservation: BudgetReservation,
        *,
        reason: str,
        crash_reference: str | None,
        detail: dict | None,
    ) -> tuple[BudgetSettlement | None, _Denial | None]:
        cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
        denial = self._load_and_verify_reservation(cur, reservation)
        if denial is not None:
            return None, denial
        cur.execute(
            f"SELECT * FROM {HARNESS_SCHEMA}.budget_reservations "
            f"WHERE reservation_id = %s FOR UPDATE",
            (reservation.reservation_id,),
        )
        row = cur.fetchone()
        if row["status"] == "UNKNOWN":
            estimated = Decimal(row["estimated_amount"])
            return BudgetSettlement(
                reservation_id=row["reservation_id"],
                dimension=row["dimension"],
                settled_amount=estimated,
                measurement_source="unknown_keep_estimate",
                outcome="unknown",
                approximate=False,
                price_version=row["price_version"],
                claim_epoch=int(row["claim_epoch"]),
                status="UNKNOWN",
                token=_SERVER_TOKEN,
            ), None
        if row["status"] != "RESERVED":
            return None, _Denial(
                "budget_terminal_transition",
                f"cannot mark a {row['status']} reservation UNKNOWN",
                dimension=row["dimension"],
                payload=self._reservation_payload(row),
            )
        if (
            row["owner_token"] != reservation.owner_token
            or int(row["claim_epoch"]) != int(reservation.claim_epoch)
        ):
            return None, _Denial(
                "budget_owner_fence",
                "UNKNOWN transition lost the owner fence",
                dimension=row["dimension"],
                payload=self._reservation_payload(row),
            )
        return self._mark_unknown_locked(
            cur, row, reason=reason, crash_reference=crash_reference,
            detail=detail,
            fenced=(reservation.owner_token, int(reservation.claim_epoch)),
        )

    def _mark_unknown_locked(
        self,
        cur,
        row,
        *,
        reason: str,
        crash_reference: str | None,
        detail: dict | None = None,
        fenced: tuple[str | None, int] | None = None,
    ) -> tuple[BudgetSettlement | None, _Denial | None]:
        estimated = Decimal(row["estimated_amount"])
        detail_payload: dict = {"reason": reason}
        if crash_reference:
            detail_payload["crash_reference"] = crash_reference
        if detail:
            detail_payload.update(detail)
        if fenced is None:
            # Sweep reclaim of an expired lease (verifier-gated UNKNOWN).
            cur.execute(
                f"""
                UPDATE {HARNESS_SCHEMA}.budget_reservations
                SET status = 'UNKNOWN', owner_token = NULL,
                    claim_epoch = claim_epoch + 1,
                    measurement_source = 'unknown_keep_estimate',
                    reconciled_at = now()
                WHERE reservation_id = %s AND status = 'RESERVED'
                  AND owner_expires_at < now()
                RETURNING *
                """,
                (row["reservation_id"],),
            )
        else:
            cur.execute(
                f"""
                UPDATE {HARNESS_SCHEMA}.budget_reservations
                SET status = 'UNKNOWN', owner_token = NULL,
                    measurement_source = 'unknown_keep_estimate',
                    reconciled_at = now()
                WHERE reservation_id = %s AND status = 'RESERVED'
                  AND owner_token = %s AND claim_epoch = %s
                RETURNING *
                """,
                (row["reservation_id"], fenced[0], int(fenced[1])),
            )
        updated = cur.fetchone()
        if updated is None:
            return None, _Denial(
                "budget_owner_fence",
                "UNKNOWN transition lost the fenced update",
                dimension=row["dimension"],
                payload=self._reservation_payload(row),
            )
        self._insert_usage_locked(
            cur, updated, kind="observation", actual=None,
            measurement_source="unknown_keep_estimate",
            price_version=updated["price_version"], approximate=False,
            detail=detail_payload,
        )
        self._audit(
            "budget_reconciled",
            {
                **self._reservation_payload(updated),
                "measurement_source": "unknown_keep_estimate",
                "outcome": "unknown",
                "reason": reason,
                "crash_reference": crash_reference,
            },
        )
        return BudgetSettlement(
            reservation_id=updated["reservation_id"],
            dimension=updated["dimension"],
            settled_amount=estimated,
            measurement_source="unknown_keep_estimate",
            outcome="unknown",
            approximate=False,
            price_version=updated["price_version"],
            claim_epoch=int(updated["claim_epoch"]),
            status="UNKNOWN",
            token=_SERVER_TOKEN,
        ), None
    # -- reconciliation / sweep --------------------------------------------

    def reconcile(
        self,
        reservation: BudgetReservation,
        *,
        outcome: str,
        measurement_source: str,
        actual_amount: Any = None,
        approximate: bool | None = None,
        detail: dict | None = None,
    ) -> BudgetSettlement:
        """Verifier-gated UNKNOWN/RESERVED resolution (one transaction).

        ``confirmed_consumed`` -> COMMITTED, ``confirmed_not_executed`` ->
        RELEASED, ``inconclusive`` -> stays UNKNOWN/RESERVED with an audit
        row. There is no generic UNKNOWN -> RESERVED path anywhere.
        """
        self._validate_reservation(reservation)
        if outcome not in (
            "confirmed_consumed", "confirmed_not_executed", "inconclusive"
        ):
            raise BudgetError(
                "budget_invalid_arguments",
                f"invalid reconcile outcome {outcome!r}",
            )
        if measurement_source not in MEASUREMENT_SOURCES:
            raise BudgetError(
                "budget_invalid_arguments",
                f"invalid measurement_source {measurement_source!r}",
            )
        if measurement_source in ("unknown_keep_estimate", "owner_release"):
            raise BudgetError(
                "budget_invalid_arguments",
                "reconciliation requires a verifier/sweep measurement source",
            )
        tenant_id = validate_tenant_id(reservation.tenant_id)
        denial: _Denial | None = None
        settlement: BudgetSettlement | None = None
        with self._transaction(tenant_id):
            settlement, denial = self._reconcile_locked(
                reservation,
                outcome=outcome,
                measurement_source=measurement_source,
                actual_amount=actual_amount,
                approximate=approximate,
                detail=detail,
            )
        if denial is not None:
            self._audit_denial_and_raise(denial)
        assert settlement is not None
        return settlement

    def _reconcile_locked(
        self,
        reservation: BudgetReservation,
        *,
        outcome: str,
        measurement_source: str,
        actual_amount: Any,
        approximate: bool | None,
        detail: dict | None,
    ) -> tuple[BudgetSettlement | None, _Denial | None]:
        cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
        denial = self._load_and_verify_reservation(cur, reservation)
        if denial is not None:
            return None, denial
        cur.execute(
            f"SELECT * FROM {HARNESS_SCHEMA}.budget_reservations "
            f"WHERE reservation_id = %s FOR UPDATE",
            (reservation.reservation_id,),
        )
        row = cur.fetchone()
        status = row["status"]
        estimated = Decimal(row["estimated_amount"])
        if status in ("COMMITTED", "RELEASED"):
            return self._replay_settlement(cur, row, actual_amount), None
        if outcome == "inconclusive":
            self._audit(
                "budget_reconciled",
                {
                    **self._reservation_payload(row),
                    "measurement_source": measurement_source,
                    "outcome": "inconclusive",
                },
            )
            return BudgetSettlement(
                reservation_id=row["reservation_id"],
                dimension=row["dimension"],
                settled_amount=Decimal(0),
                measurement_source=measurement_source,
                outcome="unknown",
                approximate=False,
                price_version=row["price_version"],
                claim_epoch=int(row["claim_epoch"]),
                status=status,
                token=_SERVER_TOKEN,
            ), None
        if outcome == "confirmed_consumed":
            if actual_amount is None:
                actual = estimated
                approximate = True if approximate is None else approximate
            else:
                actual = _amount(actual_amount)
                approximate = (
                    False if approximate is None else bool(approximate)
                )
            cur.execute(
                f"""
                UPDATE {HARNESS_SCHEMA}.budget_reservations
                SET status = 'COMMITTED', actual_amount = %s,
                    measurement_source = %s, approximate = %s,
                    settled_at = now(), reconciled_at = now(),
                    owner_token = NULL, owner_expires_at = NULL
                WHERE reservation_id = %s AND status IN
                          ('RESERVED', 'UNKNOWN')
                RETURNING *
                """,
                (
                    actual, measurement_source, bool(approximate),
                    reservation.reservation_id,
                ),
            )
            updated = cur.fetchone()
            if updated is None:
                return None, _Denial(
                    "budget_state_conflict",
                    "reconciliation lost the transition race (fail-closed)",
                    dimension=row["dimension"],
                    payload=self._reservation_payload(row),
                )
            self._ledger_delta(
                cur, updated["budget_id"], updated["tenant_budget_id"],
                committed=actual, released=estimated,
            )
            self._insert_usage_locked(
                cur, updated, kind="settlement", actual=actual,
                measurement_source=measurement_source,
                price_version=updated["price_version"],
                approximate=bool(approximate), detail=detail,
            )
            self._audit(
                "budget_reconciled",
                {
                    **self._reservation_payload(updated),
                    "measurement_source": measurement_source,
                    "outcome": "committed",
                    "settled_amount": str(actual),
                    "approximate": bool(approximate),
                },
            )
            return BudgetSettlement(
                reservation_id=updated["reservation_id"],
                dimension=updated["dimension"],
                settled_amount=actual,
                measurement_source=measurement_source,
                outcome="committed",
                approximate=bool(approximate),
                price_version=updated["price_version"],
                claim_epoch=int(updated["claim_epoch"]),
                status="COMMITTED",
                token=_SERVER_TOKEN,
            ), None
        # confirmed_not_executed
        cur.execute(
            f"""
            UPDATE {HARNESS_SCHEMA}.budget_reservations
            SET status = 'RELEASED', measurement_source = %s,
                settled_at = now(), reconciled_at = now(),
                owner_token = NULL, owner_expires_at = NULL
            WHERE reservation_id = %s AND status IN ('RESERVED', 'UNKNOWN')
            RETURNING *
            """,
            (measurement_source, reservation.reservation_id),
        )
        updated = cur.fetchone()
        if updated is None:
            return None, _Denial(
                "budget_state_conflict",
                "reconciliation lost the transition race (fail-closed)",
                dimension=row["dimension"],
                payload=self._reservation_payload(row),
            )
        self._ledger_delta(
            cur, updated["budget_id"], updated["tenant_budget_id"],
            committed=Decimal(0), released=estimated,
        )
        self._insert_usage_locked(
            cur, updated, kind="settlement", actual=None,
            measurement_source=measurement_source,
            price_version=updated["price_version"], approximate=False,
            detail=detail,
        )
        self._audit(
            "budget_reconciled",
            {
                **self._reservation_payload(updated),
                "measurement_source": measurement_source,
                "outcome": "released",
            },
        )
        return BudgetSettlement(
            reservation_id=updated["reservation_id"],
            dimension=updated["dimension"],
            settled_amount=estimated,
            measurement_source=measurement_source,
            outcome="released",
            approximate=False,
            price_version=updated["price_version"],
            claim_epoch=int(updated["claim_epoch"]),
            status="RELEASED",
            token=_SERVER_TOKEN,
        ), None

    def sweep_unknown(
        self,
        *,
        tenant_id: str,
        run_id: str | None = None,
        older_than_seconds: float | None = None,
        limit: int = 100,
    ) -> list[BudgetSettlement]:
        """Conservative sweep: expired UNKNOWN holds commit at estimate.

        Over-charging is safer than refunding an unobservable consumption
        (frozen state machine section 7). One transaction per reservation.
        """
        tenant_id = validate_tenant_id(tenant_id)
        if run_id is not None:
            _require_simple_text(run_id, field_name="run_id")
        cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
        with self._transaction(tenant_id):
            params: list[Any] = [tenant_id]
            query = (
                f"SELECT reservation_id FROM "
                f"{HARNESS_SCHEMA}.budget_reservations "
                f"WHERE tenant_id = %s AND status = 'UNKNOWN' AND ("
                f"owner_expires_at < now()"
            )
            if older_than_seconds is not None:
                query += (
                    " OR created_at <= now()"
                    " - (%s::numeric * interval '1 second')"
                )
                params.append(float(older_than_seconds))
            query += ")"
            if run_id is not None:
                query += " AND run_id = %s"
                params.append(run_id)
            query += " ORDER BY created_at LIMIT %s"
            params.append(int(limit))
            cur.execute(query, params)
            ids = [row["reservation_id"] for row in cur.fetchall()]
        settlements: list[BudgetSettlement] = []
        for reservation_id in ids:
            with self._transaction(tenant_id):
                settlement, denial = self._sweep_one_locked(reservation_id)
            if denial is not None:
                self._audit_denial_and_raise(denial)
            if settlement is not None:
                settlements.append(settlement)
        return settlements

    def _sweep_one_locked(
        self, reservation_id: str
    ) -> tuple[BudgetSettlement | None, _Denial | None]:
        cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
        cur.execute(
            f"SELECT * FROM {HARNESS_SCHEMA}.budget_reservations "
            f"WHERE reservation_id = %s FOR UPDATE",
            (reservation_id,),
        )
        row = cur.fetchone()
        if row is None or row["status"] != "UNKNOWN":
            return None, None
        estimated = Decimal(row["estimated_amount"])
        cur.execute(
            f"""
            UPDATE {HARNESS_SCHEMA}.budget_reservations
            SET status = 'COMMITTED', actual_amount = %s,
                measurement_source = 'sweep_keep_estimate',
                approximate = true, settled_at = now(),
                reconciled_at = now(), owner_token = NULL,
                owner_expires_at = NULL
            WHERE reservation_id = %s AND status = 'UNKNOWN'
            RETURNING *
            """,
            (estimated, reservation_id),
        )
        updated = cur.fetchone()
        if updated is None:
            return None, None
        self._ledger_delta(
            cur, updated["budget_id"], updated["tenant_budget_id"],
            committed=estimated, released=estimated,
        )
        self._insert_usage_locked(
            cur, updated, kind="settlement", actual=estimated,
            measurement_source="sweep_keep_estimate",
            price_version=updated["price_version"], approximate=True,
            detail=None,
        )
        self._audit(
            "budget_swept",
            {
                **self._reservation_payload(updated),
                "measurement_source": "sweep_keep_estimate",
                "outcome": "committed",
                "settled_amount": str(estimated),
            },
        )
        return BudgetSettlement(
            reservation_id=updated["reservation_id"],
            dimension=updated["dimension"],
            settled_amount=estimated,
            measurement_source="sweep_keep_estimate",
            outcome="committed",
            approximate=True,
            price_version=updated["price_version"],
            claim_epoch=int(updated["claim_epoch"]),
            status="COMMITTED",
            token=_SERVER_TOKEN,
        ), None

    def reclaim_expired_leases(
        self,
        *,
        tenant_id: str,
        run_id: str | None = None,
        limit: int = 100,
    ) -> list[str]:
        """Reclaim expired RESERVED leases into verifier-gated UNKNOWN."""
        tenant_id = validate_tenant_id(tenant_id)
        if run_id is not None:
            _require_simple_text(run_id, field_name="run_id")
        reclaimed: list[str] = []
        with self._transaction(tenant_id):
            cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
            query = (
                f"SELECT reservation_id FROM "
                f"{HARNESS_SCHEMA}.budget_reservations "
                f"WHERE tenant_id = %s AND status = 'RESERVED' "
                f"AND owner_expires_at < now()"
            )
            params: list[Any] = [tenant_id]
            if run_id is not None:
                query += " AND run_id = %s"
                params.append(run_id)
            query += " ORDER BY created_at LIMIT %s"
            params.append(int(limit))
            cur.execute(query, params)
            ids = [row["reservation_id"] for row in cur.fetchall()]
            for reservation_id in ids:
                cur.execute(
                    f"SELECT * FROM {HARNESS_SCHEMA}.budget_reservations "
                    f"WHERE reservation_id = %s FOR UPDATE",
                    (reservation_id,),
                )
                row = cur.fetchone()
                if row is None or row["status"] != "RESERVED":
                    continue
                settlement, denial = self._mark_unknown_locked(
                    cur, row, reason="lease_expired", crash_reference=None
                )
                if denial is not None:
                    self._audit_denial_and_raise(denial)
                if settlement is not None:
                    reclaimed.append(reservation_id)
        return reclaimed

    # -- usage observation -------------------------------------------------

    def report_usage(
        self,
        reservation: BudgetReservation,
        *,
        measurement_source: str,
        actual_amount: Any = None,
        estimated_amount: Any = None,
        approximate: bool = False,
        price_version: str | None = None,
        detail: dict | None = None,
        kind: str = "observation",
    ) -> BudgetUsageRecord:
        """Append an idempotent usage observation for a reservation.

        The same ``(reservation_id, kind, measurement_source)`` returns the
        original record; a conflicting payload is rejected and audited
        (``budget_denied`` reason ``budget_usage_conflict``).
        """
        self._validate_reservation(reservation)
        if kind not in ("observation", "settlement"):
            raise BudgetError(
                "budget_invalid_arguments", f"invalid usage kind {kind!r}"
            )
        if measurement_source not in MEASUREMENT_SOURCES:
            raise BudgetError(
                "budget_invalid_arguments",
                f"invalid measurement_source {measurement_source!r}",
            )
        tenant_id = validate_tenant_id(reservation.tenant_id)
        denial: _Denial | None = None
        record: BudgetUsageRecord | None = None
        with self._transaction(tenant_id):
            record, denial = self._report_usage_locked(
                reservation,
                kind=kind,
                measurement_source=measurement_source,
                actual_amount=actual_amount,
                estimated_amount=estimated_amount,
                approximate=approximate,
                price_version=price_version,
                detail=detail,
            )
        if denial is not None:
            self._audit_denial_and_raise(denial)
        assert record is not None
        return record

    def _report_usage_locked(
        self,
        reservation: BudgetReservation,
        *,
        kind: str,
        measurement_source: str,
        actual_amount: Any,
        estimated_amount: Any,
        approximate: bool,
        price_version: str | None,
        detail: dict | None,
    ) -> tuple[BudgetUsageRecord | None, _Denial | None]:
        cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
        denial = self._load_and_verify_reservation(cur, reservation)
        if denial is not None:
            return None, denial
        cur.execute(
            f"SELECT * FROM {HARNESS_SCHEMA}.budget_reservations "
            f"WHERE reservation_id = %s FOR UPDATE",
            (reservation.reservation_id,),
        )
        row = cur.fetchone()
        actual = None if actual_amount is None else _amount(actual_amount)
        estimated = (
            Decimal(row["estimated_amount"])
            if estimated_amount is None
            else _amount(estimated_amount)
        )
        cur.execute(
            f"""
            SELECT * FROM {HARNESS_SCHEMA}.budget_usage_records
            WHERE reservation_id = %s AND kind = %s
              AND measurement_source = %s
            """,
            (reservation.reservation_id, kind, measurement_source),
        )
        existing = cur.fetchone()
        detail_json = _detail_json(detail)
        if existing is not None:
            existing_detail = existing["detail_json"]
            if existing_detail is not None and not isinstance(
                existing_detail, str
            ):
                existing_detail = json.dumps(
                    existing_detail, sort_keys=True, separators=(",", ":")
                )
            same = (
                Decimal(existing["estimated_amount"]) == estimated
                and (
                    (existing["actual_amount"] is None and actual is None)
                    or (
                        existing["actual_amount"] is not None
                        and actual is not None
                        and Decimal(existing["actual_amount"]) == actual
                    )
                )
                and bool(existing["approximate"]) == bool(approximate)
                and (existing["price_version"] or None)
                    == (price_version or None)
                and (existing_detail or None) == (detail_json or None)
            )
            if not same:
                return None, _Denial(
                    "budget_usage_conflict",
                    "usage payload conflicts with the original record "
                    "(fail-closed)",
                    dimension=row["dimension"],
                    payload=self._reservation_payload(row),
                )
            return _usage_from_row(existing), None
        cur.execute(
            f"""
            INSERT INTO {HARNESS_SCHEMA}.budget_usage_records(
                reservation_id, tenant_id, run_id, operation_id, dimension,
                kind, estimated_amount, actual_amount, measurement_source,
                price_version, approximate, detail_json)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            RETURNING *
            """,
            (
                reservation.reservation_id, row["tenant_id"], row["run_id"],
                row["operation_id"], row["dimension"], kind, estimated,
                actual, measurement_source, price_version or None,
                bool(approximate), detail_json,
            ),
        )
        return _usage_from_row(cur.fetchone()), None

    # -- probes ------------------------------------------------------------

    def get_budget_states(
        self,
        *,
        tenant_id: str,
        run_id: str,
        policy_id: str = DEFAULT_POLICY_ID,
        policy_version: str = DEFAULT_POLICY_VERSION,
    ) -> list[BudgetState]:
        """Tenant-scoped projection of run + tenant ledger rows (read-only)."""
        tenant_id = validate_tenant_id(tenant_id)
        _require_simple_text(run_id, field_name="run_id")
        with self._transaction(tenant_id):
            cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
            cur.execute(
                f"""
                SELECT * FROM {HARNESS_SCHEMA}.budget_state
                WHERE tenant_id = %s
                  AND policy_id = %s AND policy_version = %s
                  AND (run_id = %s
                       OR (run_id IS NULL AND scope_type = 'tenant'))
                ORDER BY budget_id
                """,
                (tenant_id, policy_id, policy_version, run_id),
            )
            return [_state_from_row(row) for row in cur.fetchall()]

    def get_reservation(
        self, *, tenant_id: str, reservation_id: str
    ) -> BudgetReservation | None:
        """Tenant-scoped reservation lookup (cross-tenant rows invisible)."""
        tenant_id = validate_tenant_id(tenant_id)
        _require_simple_text(reservation_id, field_name="reservation_id")
        with self._transaction(tenant_id):
            cur = self.conn.cursor(row_factory=psycopg.rows.dict_row)
            cur.execute(
                f"SELECT * FROM {HARNESS_SCHEMA}.budget_reservations "
                f"WHERE reservation_id = %s",
                (reservation_id,),
            )
            row = cur.fetchone()
        return _reservation_from_row(row) if row is not None else None

    # -- internal helpers --------------------------------------------------

    def _validate_context(self, ctx: Any) -> None:
        if not isinstance(ctx, BudgetContext):
            raise BudgetError(
                "budget_invalid_handle",
                "reserve requires a server-constructed BudgetContext",
            )
        _require_server_handle(ctx.token)

    def _validate_reservation(self, reservation: Any) -> None:
        if not isinstance(reservation, BudgetReservation):
            raise BudgetError(
                "budget_invalid_handle",
                "settlement requires a server-constructed BudgetReservation",
            )
        _require_server_handle(reservation.token)

    @staticmethod
    def _load_and_verify_reservation(
        cur, reservation: BudgetReservation
    ) -> _Denial | None:
        cur.execute(
            f"SELECT * FROM {HARNESS_SCHEMA}.budget_reservations "
            f"WHERE reservation_id = %s FOR UPDATE",
            (reservation.reservation_id,),
        )
        row = cur.fetchone()
        if row is None:
            return _Denial(
                "budget_reservation_missing",
                "reservation row not found for this tenant (fail-closed)",
                payload={
                    "tenant_id": reservation.tenant_id,
                    "run_id": reservation.run_id,
                    "reservation_id": reservation.reservation_id,
                },
            )
        if (
            row["tenant_id"] != reservation.tenant_id
            or row["run_id"] != reservation.run_id
            or row["idempotency_key"] != reservation.idempotency_key
            or row["dimension"] != reservation.dimension
            or row["operation_id"] != reservation.operation_id
        ):
            return _Denial(
                "budget_handle_mismatch",
                "reservation handle does not match the stored binding "
                "(fail-closed)",
                payload=self._reservation_payload(row),
            )
        return None

    @staticmethod
    def _reservation_payload(row) -> dict:
        return {
            "tenant_id": row["tenant_id"],
            "run_id": row["run_id"],
            "operation_id": row["operation_id"],
            "reservation_id": row["reservation_id"],
            "budget_id": row["budget_id"],
            "tenant_budget_id": row["tenant_budget_id"],
            "dimension": row["dimension"],
            "tool_id": row["tool_id"],
            "idempotency_key": row["idempotency_key"],
            "estimated_amount": str(Decimal(row["estimated_amount"])),
            "status": row["status"],
            "claim_epoch": int(row["claim_epoch"]),
        }

    def _ledger_delta(
        self,
        cur,
        run_budget_id: str,
        tenant_budget_id: str,
        *,
        committed: Decimal,
        released: Decimal,
    ) -> None:
        """Apply settlement deltas to run + tenant ledger rows.

        Frozen admission accounting: committed consumption adds to
        ``committed_amount``; the reservation hold converts to
        ``released_amount`` so the frozen invariant
        ``reserved + committed - released <= limit`` keeps holding with live
        holds carried only in ``reserved_amount``.
        """
        for budget_id in (run_budget_id, tenant_budget_id):
            cur.execute(
                f"""
                UPDATE {HARNESS_SCHEMA}.budget_state
                SET committed_amount = committed_amount + %s,
                    released_amount = released_amount + %s,
                    updated_at = now()
                WHERE budget_id = %s
                RETURNING budget_id
                """,
                (committed, released, budget_id),
            )
            if cur.fetchone() is None:
                raise BudgetError(
                    "budget_state_missing",
                    "admission ledger row missing during settlement: "
                    f"{budget_id}",
                )

    def _insert_usage_locked(
        self,
        cur,
        row,
        *,
        kind: str,
        actual: Decimal | None,
        measurement_source: str,
        price_version: str | None,
        approximate: bool,
        detail: dict | None,
    ) -> None:
        cur.execute(
            f"""
            INSERT INTO {HARNESS_SCHEMA}.budget_usage_records(
                reservation_id, tenant_id, run_id, operation_id, dimension,
                kind, estimated_amount, actual_amount, measurement_source,
                price_version, approximate, detail_json)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (reservation_id, kind, measurement_source) DO NOTHING
            """,
            (
                row["reservation_id"], row["tenant_id"], row["run_id"],
                row["operation_id"], row["dimension"], kind,
                Decimal(row["estimated_amount"]), actual,
                measurement_source, price_version or None,
                bool(approximate), _detail_json(detail),
            ),
        )


# ---------------------------------------------------------------------------
# Default controller policy set (server catalog seed helper)
# ---------------------------------------------------------------------------


def default_core_policies(
    *,
    policy_id: str = DEFAULT_POLICY_ID,
    policy_version: str = DEFAULT_POLICY_VERSION,
) -> list[BudgetPolicy]:
    """Phase 1 default policy set (server-side; never caller-configurable)."""
    def _policy(
        dimension, scope, limit, estimate=Decimal(0), *, unit=None, kind="fixed"
    ):
        return BudgetPolicy(
            policy_id=policy_id,
            policy_version=policy_version,
            dimension=dimension,
            scope=scope,
            unit=unit or dimension,
            limit_value=Decimal(limit),
            estimate_kind=kind,
            estimate_value=Decimal(estimate),
            token=_SERVER_TOKEN,
        )

    policies: list[BudgetPolicy] = []
    for dimension, run_limit, tenant_limit, estimate in (
        ("token", 200_000, 1_000_000, 512),
        ("model_call", 100, 500, 1),
        ("tool_call", 200, 1_000, 1),
        ("cost", 10_000, 50_000, 1),
        ("subagent", 16, 64, 1),
        ("retry", 5, 25, 1),
    ):
        policies.append(_policy(dimension, "run", run_limit, estimate=estimate))
        policies.append(
            _policy(dimension, "tenant", tenant_limit, estimate=estimate)
        )
    policies.extend([
        _policy("time", "run", 3_600, unit="seconds"),
        _policy("time", "tenant", 14_400, unit="seconds"),
        _policy("concurrency", "run", 8),
        _policy("concurrency", "tenant", 32),
    ])
    return policies
