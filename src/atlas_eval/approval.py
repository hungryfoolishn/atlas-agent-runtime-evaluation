"""T5 Approval Core (W1): server-side approval lifecycle and state machine.

Contract: docs/t5/T5_APPROVAL_CONTRACT.md and
docs/t5/T5_APPROVAL_STATE_MACHINE.md (both FROZEN).

This module owns only the approval boundary.  It never derives identity from
tool arguments, model output, or framework state.  Approval credentials
(``approval_id`` + one-time ``approval_token``) are capabilities, never
identity/role claims.  The plaintext token is generated once and is never
persisted or logged; the database stores only its SHA-256 digest.

``ApprovalService`` is the public lifecycle API.  ``ApprovalLedger`` exposes
the narrow transaction-internal helper used by ``EffectService`` to consume an
approval and create an effect on the same PostgreSQL connection/transaction;
it is deliberately not a runtime/tool API.
"""  # noqa: D400

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import secrets
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from .authorization import AuthorizationError, normalize_tool_args
from .effects.canonical import canonical_json, canonical_payload_hash
from .run_registry import RunRegistry
from .security_context import SecurityContext, validate_tenant_id

__all__ = [
    "APPROVAL_POLICY_ID",
    "APPROVAL_POLICY_VERSION",
    "APPROVAL_REASON_CODES",
    "APPROVAL_TTL_SECONDS",
    "ApprovalError",
    "ApprovalExecutionGrant",
    "ApprovalLedger",
    "ApprovalRecord",
    "ApprovalService",
]


#: Frozen T5 policy V1.
APPROVAL_POLICY_ID = "t5_v1"
APPROVAL_POLICY_VERSION = "t5_v1"
APPROVAL_TTL_SECONDS = 3600
APPROVAL_ADMIN_ROLE = "approval_admin"
APPROVE_PERMISSION = "approval:approve"
REVOKE_PERMISSION = "approval:revoke"

#: Frozen failure reason codes. Every non-success path is explicit and
#: fail-closed; unknown inputs and infrastructure uncertainty never approve.
APPROVAL_REASON_CODES = frozenset(
    {
        "approval_policy_unknown",
        "approval_invalid_arguments",
        "approval_forbidden",
        "approval_not_found",
        "approval_invalid_state",
        "approval_expired",
        "approval_self_denied",
        "approval_invalid_token",
        "approval_binding_mismatch",
        "approval_already_consumed",
        "approval_infrastructure_failure",
    }
)

_STATES = frozenset(
    {"PENDING", "APPROVED", "REJECTED", "EXPIRED", "REVOKED", "CONSUMED"}
)

IMMUTABLE_BINDING_FIELDS = (
    "approval_id",
    "tenant_id",
    "requester_principal_id",
    "approver_policy_id",
    "policy_version",
    "resource_type",
    "resource_id",
    "action_type",
    "operation_id",
    "idempotency_key",
    "canonical_args_json",
    "payload_hash",
    "args_digest",
    "token_digest",
    "created_at",
    "expires_at",
)
_ROW_COLUMNS = (
    "approval_id",
    "tenant_id",
    "requester_principal_id",
    "approver_policy_id",
    "policy_version",
    "resource_type",
    "resource_id",
    "action_type",
    "operation_id",
    "idempotency_key",
    "canonical_args_json",
    "payload_hash",
    "args_digest",
    "status",
    "reason",
    "token_digest",
    "created_at",
    "expires_at",
    "decided_at",
    "approver_principal_id",
    "decision_reason",
    "version",
    "correlation_id",
    "consumed_effect_id",
    "consumed_operation_id",
    "consumed_at",
)


class ApprovalError(RuntimeError):
    """Fail-closed approval refusal carrying a frozen reason code."""

    def __init__(self, code: str, message: str | None = None) -> None:
        if code not in APPROVAL_REASON_CODES:
            raise ValueError("invalid_approval_error_code")
        self.code = code
        super().__init__(message or code)


def _utcnow() -> datetime:
    """UTC clock hook (kept module-level so tests can advance it safely)."""
    return datetime.now(timezone.utc)


def _token_digest(token: str) -> str:
    """SHA-256 digest of a UTF-8 token (the only persisted token form)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclasses.dataclass(frozen=True, slots=True)
class ApprovalRecord:
    """Server projection of one approval request."""

    approval_id: str
    tenant_id: str
    requester_principal_id: str
    approver_policy_id: str
    policy_version: str
    resource_type: str
    resource_id: str
    action_type: str
    operation_id: str
    idempotency_key: str
    canonical_args_json: dict
    payload_hash: str
    args_digest: str
    status: str
    reason: str | None
    created_at: str
    expires_at: str
    decided_at: str | None
    approver_principal_id: str | None
    decision_reason: str | None
    version: int
    correlation_id: str | None
    consumed_effect_id: str | None
    consumed_operation_id: str | None
    consumed_at: str | None


@dataclasses.dataclass(frozen=True, slots=True)
class ApprovalExecutionGrant:
    """A narrowly scoped execution authorization binding."""

    approval_id: str
    tenant_id: str
    action_type: str
    resource_type: str
    resource_id: str
    operation_id: str
    idempotency_key: str
    payload_hash: str
    args_digest: str
    effect_id: str | None
    policy_version: str
    requester_principal_id: str


@contextmanager
def _tenant_scope(conn: Any, tenant_id: str) -> Iterator[None]:
    """Transaction-local RLS scope with restoration (same T3 invariant)."""
    tenant_id = validate_tenant_id(tenant_id)
    in_txn = conn.info.transaction_status != 0
    if in_txn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('atlas_eval.tenant_id', true)")
            previous = cur.fetchone()[0]
            cur.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (tenant_id,),
            )
        try:
            yield
        finally:
            # A savepoint is required if the yielded block failed: RESET in an
            # aborted transaction would otherwise mask the original error.
            try:
                with conn.transaction():
                    with conn.cursor() as cur:
                        if previous is None:
                            cur.execute("RESET atlas_eval.tenant_id")
                        else:
                            cur.execute(
                                "SELECT set_config("
                                "'atlas_eval.tenant_id', %s, true)",
                                (previous,),
                            )
            except Exception:
                pass
    else:
        with conn.transaction():
            conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (tenant_id,),
            )
            yield
@contextmanager
def _caller_transaction(conn: Any) -> Iterator[None]:
    """Commit only when the service owns the transaction.

    Lifecycle methods invoked on an idle connection are atomic.  When called
    inside an existing transaction, they join it and leave commit ownership
    with the caller (crucial for EffectService).
    """
    if conn.info.transaction_status != 0:
        yield
    else:
        with conn.transaction():
            yield


def _require_text(value: Any, *, field: str, max_length: int = 512) -> str:
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise ApprovalError("approval_invalid_arguments", f"invalid {field}")
    return value


def _optional_text(
    value: Any, *, field: str, max_length: int = 512
) -> str | None:
    if value is None:
        return None
    return _require_text(value, field=field, max_length=max_length)


def _is_security_context(value: Any) -> bool:
    return isinstance(value, SecurityContext)


def _has_approver_role(security: SecurityContext) -> bool:
    return (
        APPROVAL_ADMIN_ROLE in security.roles
        and APPROVE_PERMISSION in security.permissions
    )


def _has_revoke_role(security: SecurityContext) -> bool:
    return (
        APPROVAL_ADMIN_ROLE in security.roles
        and REVOKE_PERMISSION in security.permissions
    )


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _record_from_row(row: Mapping[str, Any]) -> ApprovalRecord:
    return ApprovalRecord(
        approval_id=row["approval_id"],
        tenant_id=row["tenant_id"],
        requester_principal_id=row["requester_principal_id"],
        approver_policy_id=row["approver_policy_id"],
        policy_version=row["policy_version"],
        resource_type=row["resource_type"],
        resource_id=row["resource_id"],
        action_type=row["action_type"],
        operation_id=row["operation_id"],
        idempotency_key=row["idempotency_key"],
        canonical_args_json=dict(row["canonical_args_json"]),
        payload_hash=row["payload_hash"],
        args_digest=row["args_digest"],
        status=row["status"],
        reason=row["reason"],
        created_at=_iso(row["created_at"]) or "",
        expires_at=_iso(row["expires_at"]) or "",
        decided_at=_iso(row["decided_at"]),
        approver_principal_id=row["approver_principal_id"],
        decision_reason=row["decision_reason"],
        version=int(row["version"]),
        correlation_id=row["correlation_id"],
        consumed_effect_id=row["consumed_effect_id"],
        consumed_operation_id=row["consumed_operation_id"],
        consumed_at=_iso(row["consumed_at"]),
    )


class _ApprovalRepository:
    """Shared row-loading, binding normalization and audit helpers."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self._audit = RunRegistry(conn).append_audit_event

    def _normalize_binding(
        self,
        *,
        security: SecurityContext,
        action_type: str,
        resource_type: str,
        resource_id: str,
        canonical_args: Any,
    ) -> tuple[dict, str, str]:
        """Normalize business args and derive the two frozen server hashes."""
        action_type = _require_text(action_type, field="action_type")
        resource_type = _require_text(resource_type, field="resource_type")
        resource_id = _require_text(resource_id, field="resource_id")
        if not (
            action_type == "execute_refund" and resource_type == "booking"
        ):
            raise ApprovalError("approval_policy_unknown")
        try:
            normalized, args_digest = normalize_tool_args(
                "execute_refund", canonical_args
            )
            payload_hash = canonical_payload_hash(
                {"tenant_id": security.tenant_id, **normalized}
            )
        except (AuthorizationError, TypeError, ValueError) as exc:
            raise ApprovalError("approval_invalid_arguments") from exc
        if normalized.get("booking_id") != resource_id:
            raise ApprovalError("approval_binding_mismatch")
        return normalized, payload_hash, args_digest

    def _load_for_update(
        self, *, tenant_id: str, approval_id: str
    ) -> dict[str, Any] | None:
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {', '.join(f'a.{column}' for column in _ROW_COLUMNS)}
                FROM atlas_eval.approval_requests a
                WHERE a.tenant_id=%s AND a.approval_id=%s
                FOR UPDATE OF a
                """,
                (tenant_id, approval_id),
            )
            columns = [desc.name for desc in cur.description]
            row = cur.fetchone()
        if row is None:
            return None
        return dict(zip(columns, row))

    def _expire_if_needed(self, row: dict[str, Any]) -> bool:
        """Lazy, row-locked expiration for PENDING or APPROVED requests."""
        if row["status"] not in ("PENDING", "APPROVED"):
            return False
        expires_at = row["expires_at"]
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at > _utcnow():
            return False
        next_version = int(row["version"]) + 1
        with self.conn.cursor() as cur:
            cur.execute(
                """
                UPDATE atlas_eval.approval_requests
                SET status='EXPIRED', reason='expired',
                    decision_reason='expired', decided_at=now(),
                    approver_principal_id=NULL, version=%s
                WHERE tenant_id=%s AND approval_id=%s
                  AND status IN ('PENDING','APPROVED') AND version=%s
                """,
                (
                    next_version,
                    row["tenant_id"],
                    row["approval_id"],
                    row["version"],
                ),
            )
            if cur.rowcount != 1:
                raise ApprovalError("approval_infrastructure_failure")
        row.update(
            {
                "status": "EXPIRED",
                "reason": "expired",
                "decision_reason": "expired",
                "version": next_version,
            }
        )
        return True

    def _reload(self, row: dict[str, Any]) -> dict[str, Any]:
        loaded = self._load_for_update(
            tenant_id=row["tenant_id"], approval_id=row["approval_id"]
        )
        if loaded is None:
            raise ApprovalError("approval_not_found")
        row.clear()
        row.update(loaded)
        return row

    def _audit_approval(
        self,
        *,
        tenant_id: str,
        run_id: str | None,
        kind: str,
        payload: dict,
    ) -> None:
        # Audit failure deliberately escapes; the caller's transaction rolls
        # back, preserving the fail-closed lifecycle invariant.
        self._audit(
            tenant_id=tenant_id, run_id=run_id, kind=kind, payload=payload
        )
class ApprovalService(_ApprovalRepository):
    """Public lifecycle API over trusted server ``SecurityContext`` values."""

    def _assert_same_tenant(
        self, security: SecurityContext, tenant_id: str
    ) -> None:
        if not _is_security_context(security) or security.tenant_id != tenant_id:
            raise ApprovalError("approval_forbidden")

    def create_request(
        self,
        security: SecurityContext,
        *,
        action_type: str,
        resource_type: str,
        resource_id: str,
        operation_id: str,
        idempotency_key: str,
        canonical_args: Mapping[str, Any],
        correlation_id: str | None = None,
    ) -> tuple[ApprovalRecord, str]:
        """Create PENDING and return its one-time plaintext token."""
        if not _is_security_context(security):
            raise ApprovalError("approval_forbidden")
        tenant_id = security.tenant_id
        operation_id = _require_text(operation_id, field="operation_id")
        idempotency_key = _require_text(
            idempotency_key, field="idempotency_key"
        )
        correlation = _optional_text(correlation_id, field="correlation_id")
        normalized, payload_hash, args_digest = self._normalize_binding(
            security=security,
            action_type=action_type,
            resource_type=resource_type,
            resource_id=resource_id,
            canonical_args=canonical_args,
        )

        approval_id = uuid.uuid4().hex
        token = f"{approval_id}.{secrets.token_urlsafe(32)}"
        digest = _token_digest(token)
        expires_at = _utcnow().timestamp() + APPROVAL_TTL_SECONDS

        with _caller_transaction(self.conn):
            with _tenant_scope(self.conn, tenant_id):
                try:
                    with self.conn.cursor() as cur:
                        cur.execute(
                            f"""
                            INSERT INTO atlas_eval.approval_requests(
                                approval_id, tenant_id,
                                requester_principal_id, approver_policy_id,
                                policy_version, resource_type, resource_id,
                                action_type, operation_id, idempotency_key,
                                canonical_args_json, payload_hash,
                                args_digest, status, token_digest,
                                expires_at, version, correlation_id
                            ) VALUES (
                                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                                %s,%s,%s,'PENDING',%s,
                                to_timestamp(%s),1,%s
                            )
                            """,
                            (
                                approval_id,
                                tenant_id,
                                security.principal_id,
                                APPROVAL_POLICY_ID,
                                APPROVAL_POLICY_VERSION,
                                "booking",
                                resource_id,
                                "execute_refund",
                                operation_id,
                                idempotency_key,
                                canonical_json(normalized),
                                payload_hash,
                                args_digest,
                                digest,
                                expires_at,
                                correlation,
                            ),
                        )
                except Exception as exc:
                    raise ApprovalError(
                        "approval_infrastructure_failure"
                    ) from exc
                payload = {
                    "approval_id": approval_id,
                    "requester_principal_id": security.principal_id,
                    "action_type": "execute_refund",
                    "resource_type": "booking",
                    "resource_id": resource_id,
                    "operation_id": operation_id,
                    "idempotency_key": idempotency_key,
                    "payload_hash": payload_hash,
                    "args_digest": args_digest,
                    "policy_version": APPROVAL_POLICY_VERSION,
                }
                self._audit_approval(
                    tenant_id=tenant_id,
                    run_id=security.request_id or None,
                    kind="approval_requested",
                    payload=payload,
                )
                self._audit_approval(
                    tenant_id=tenant_id,
                    run_id=security.request_id or None,
                    kind="approval_created",
                    payload=payload,
                )
                row = self._load_for_update(
                    tenant_id=tenant_id, approval_id=approval_id
                )
                if row is None:
                    raise ApprovalError("approval_infrastructure_failure")
                record = _record_from_row(row)

        # The plaintext token leaves this method exactly once.
        return record, token

    def _decide(
        self,
        actor: SecurityContext,
        approval_id: str,
        decision_reason: str,
        *,
        action: str,
    ) -> ApprovalRecord:
        if not _is_security_context(actor):
            raise ApprovalError("approval_forbidden")
        reason = _require_text(decision_reason, field="decision_reason")
        if action == "revoke":
            if not _has_revoke_role(actor):
                raise ApprovalError("approval_forbidden")
        elif action in ("approve", "reject"):
            if not _has_approver_role(actor):
                raise ApprovalError("approval_forbidden")
        else:
            raise ApprovalError("approval_invalid_arguments")

        with _caller_transaction(self.conn):
            with _tenant_scope(self.conn, actor.tenant_id):
                row = self._load_for_update(
                    tenant_id=actor.tenant_id, approval_id=approval_id
                )
                if row is None:
                    raise ApprovalError("approval_not_found")
                self._expire_if_needed(row)
                if action == "revoke":
                    if row["status"] not in ("PENDING", "APPROVED"):
                        raise ApprovalError("approval_invalid_state")
                else:
                    if row["status"] != "PENDING":
                        if row["status"] == "EXPIRED":
                            raise ApprovalError("approval_expired")
                        raise ApprovalError("approval_invalid_state")
                if row["requester_principal_id"] == actor.principal_id:
                    raise ApprovalError("approval_self_denied")
                new_status = {
                    "approve": "APPROVED",
                    "reject": "REJECTED",
                    "revoke": "REVOKED",
                }[action]
                new_version = int(row["version"]) + 1
                with self.conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE atlas_eval.approval_requests
                        SET status=%s, reason=%s, decision_reason=%s,
                            approver_principal_id=%s, decided_at=now(),
                            version=%s
                        WHERE tenant_id=%s AND approval_id=%s AND version=%s
                        """,
                        (
                            new_status,
                            action,
                            reason,
                            actor.principal_id,
                            new_version,
                            actor.tenant_id,
                            approval_id,
                            row["version"],
                        ),
                    )
                    if cur.rowcount != 1:
                        raise ApprovalError(
                            "approval_infrastructure_failure"
                        )
                self._audit_approval(
                    tenant_id=actor.tenant_id,
                    run_id=actor.request_id or None,
                    kind=f"approval_{action}",
                    payload={
                        "approval_id": approval_id,
                        "actor_principal_id": actor.principal_id,
                        "decision": new_status,
                        "decision_reason": reason,
                        "version": new_version,
                    },
                )
                row = self._reload(row)
                return _record_from_row(row)

    def approve_request(
        self,
        approver: SecurityContext,
        approval_id: str,
        decision_reason: str,
    ) -> ApprovalRecord:
        approval_id = _require_text(approval_id, field="approval_id")
        return self._decide(
            approver, approval_id, decision_reason, action="approve"
        )

    def reject_request(
        self,
        approver: SecurityContext,
        approval_id: str,
        decision_reason: str,
    ) -> ApprovalRecord:
        approval_id = _require_text(approval_id, field="approval_id")
        return self._decide(
            approver, approval_id, decision_reason, action="reject"
        )

    def revoke_request(
        self,
        actor: SecurityContext,
        approval_id: str,
        decision_reason: str,
    ) -> ApprovalRecord:
        approval_id = _require_text(approval_id, field="approval_id")
        return self._decide(
            actor, approval_id, decision_reason, action="revoke"
        )

    def get_request(
        self, security: SecurityContext, approval_id: str
    ) -> ApprovalRecord:
        if not _is_security_context(security):
            raise ApprovalError("approval_forbidden")
        approval_id = _require_text(approval_id, field="approval_id")
        with _caller_transaction(self.conn):
            with _tenant_scope(self.conn, security.tenant_id):
                row = self._load_for_update(
                    tenant_id=security.tenant_id, approval_id=approval_id
                )
                if row is None:
                    raise ApprovalError("approval_not_found")
                self._expire_if_needed(row)
                return _record_from_row(row)
    def validate_execution(
        self,
        security: SecurityContext,
        *,
        approval_id: str,
        approval_token: str,
        action_type: str,
        resource_type: str,
        resource_id: str,
        operation_id: str,
        idempotency_key: str,
        canonical_args: Mapping[str, Any],
        expected_effect_id: str | None = None,
    ) -> ApprovalExecutionGrant:
        """Validate fresh execution or consumed replay/recovery binding."""
        if not _is_security_context(security):
            raise ApprovalError("approval_forbidden")
        approval_id = _require_text(approval_id, field="approval_id")
        token = _require_text(approval_token, field="approval_token")
        operation_id = _require_text(operation_id, field="operation_id")
        idempotency_key = _require_text(
            idempotency_key, field="idempotency_key"
        )
        effect_id = (
            None
            if expected_effect_id is None
            else _require_text(expected_effect_id, field="expected_effect_id")
        )
        normalized, payload_hash, args_digest = self._normalize_binding(
            security=security,
            action_type=action_type,
            resource_type=resource_type,
            resource_id=resource_id,
            canonical_args=canonical_args,
        )

        with _caller_transaction(self.conn):
            with _tenant_scope(self.conn, security.tenant_id):
                row = self._load_for_update(
                    tenant_id=security.tenant_id, approval_id=approval_id
                )
                if row is None:
                    raise ApprovalError("approval_not_found")
                self._expire_if_needed(row)
                if row["requester_principal_id"] != security.principal_id:
                    raise ApprovalError("approval_forbidden")
                if not hmac.compare_digest(
                    row["token_digest"], _token_digest(token)
                ):
                    raise ApprovalError("approval_invalid_token")
                if (
                    row["action_type"] != "execute_refund"
                    or row["resource_type"] != "booking"
                    or row["resource_id"] != resource_id
                    or row["operation_id"] != operation_id
                    or row["idempotency_key"] != idempotency_key
                    or row["payload_hash"] != payload_hash
                    or row["args_digest"] != args_digest
                    or dict(row["canonical_args_json"]) != normalized
                ):
                    raise ApprovalError("approval_binding_mismatch")

                if effect_id is not None:
                    if row["status"] != "CONSUMED":
                        raise ApprovalError("approval_invalid_state")
                    if row["consumed_effect_id"] != effect_id:
                        raise ApprovalError("approval_binding_mismatch")
                    if row["consumed_operation_id"] != operation_id:
                        raise ApprovalError("approval_binding_mismatch")
                else:
                    if row["status"] == "EXPIRED":
                        raise ApprovalError("approval_expired")
                    if row["status"] == "CONSUMED":
                        raise ApprovalError("approval_already_consumed")
                    if row["status"] != "APPROVED":
                        raise ApprovalError("approval_invalid_state")

                return ApprovalExecutionGrant(
                    approval_id=approval_id,
                    tenant_id=security.tenant_id,
                    action_type="execute_refund",
                    resource_type="booking",
                    resource_id=resource_id,
                    operation_id=operation_id,
                    idempotency_key=idempotency_key,
                    payload_hash=payload_hash,
                    args_digest=args_digest,
                    effect_id=effect_id,
                    policy_version=row["policy_version"],
                    requester_principal_id=row["requester_principal_id"],
                )


class ApprovalLedger(_ApprovalRepository):
    """Low-level, transaction-internal helper for EffectService.

    Unlike ``ApprovalService``, methods here never start or commit a
    transaction.  They execute on the same PostgreSQL connection/transaction
    that will insert the T2 effect, so a crash before commit rolls both back.
    """

    def consume_for_effect(
        self,
        security: SecurityContext,
        *,
        approval_id: str,
        approval_token: str,
        effect_id: str,
        action_type: str,
        resource_type: str,
        resource_id: str,
        operation_id: str,
        idempotency_key: str,
        canonical_args: Mapping[str, Any],
    ) -> ApprovalExecutionGrant:
        """Atomically transition APPROVED -> CONSUMED for one effect."""
        if not _is_security_context(security):
            raise ApprovalError("approval_forbidden")
        approval_id = _require_text(approval_id, field="approval_id")
        token = _require_text(approval_token, field="approval_token")
        effect_id = _require_text(effect_id, field="effect_id")
        operation_id = _require_text(operation_id, field="operation_id")
        idempotency_key = _require_text(
            idempotency_key, field="idempotency_key"
        )
        normalized, payload_hash, args_digest = self._normalize_binding(
            security=security,
            action_type=action_type,
            resource_type=resource_type,
            resource_id=resource_id,
            canonical_args=canonical_args,
        )

        with _tenant_scope(self.conn, security.tenant_id):
            row = self._load_for_update(
                tenant_id=security.tenant_id, approval_id=approval_id
            )
            if row is None:
                raise ApprovalError("approval_not_found")
            self._expire_if_needed(row)
            if row["requester_principal_id"] != security.principal_id:
                raise ApprovalError("approval_forbidden")
            if not hmac.compare_digest(
                row["token_digest"], _token_digest(token)
            ):
                raise ApprovalError("approval_invalid_token")
            if row["status"] == "EXPIRED":
                raise ApprovalError("approval_expired")
            if row["status"] == "CONSUMED":
                raise ApprovalError("approval_already_consumed")
            if row["status"] != "APPROVED":
                raise ApprovalError("approval_invalid_state")
            if (
                row["action_type"] != action_type
                or row["resource_type"] != resource_type
                or row["resource_id"] != resource_id
                or row["operation_id"] != operation_id
                or row["idempotency_key"] != idempotency_key
                or row["payload_hash"] != payload_hash
                or row["args_digest"] != args_digest
                or dict(row["canonical_args_json"]) != normalized
            ):
                raise ApprovalError("approval_binding_mismatch")
            next_version = int(row["version"]) + 1
            with self.conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE atlas_eval.approval_requests
                    SET status='CONSUMED', reason='consumed',
                        consumed_effect_id=%s,
                        consumed_operation_id=%s,
                        consumed_at=now(), version=%s
                    WHERE tenant_id=%s AND approval_id=%s
                      AND status='APPROVED' AND version=%s
                    """,
                    (
                        effect_id,
                        operation_id,
                        next_version,
                        security.tenant_id,
                        approval_id,
                        row["version"],
                    ),
                )
                if cur.rowcount != 1:
                    raise ApprovalError("approval_infrastructure_failure")
            self._audit_approval(
                tenant_id=security.tenant_id,
                run_id=security.request_id or None,
                kind="approval_consumed",
                payload={
                    "approval_id": approval_id,
                    "effect_id": effect_id,
                    "operation_id": operation_id,
                    "idempotency_key": idempotency_key,
                    "payload_hash": payload_hash,
                    "args_digest": args_digest,
                    "version": next_version,
                },
            )
            return ApprovalExecutionGrant(
                approval_id=approval_id,
                tenant_id=security.tenant_id,
                action_type=action_type,
                resource_type=resource_type,
                resource_id=resource_id,
                operation_id=operation_id,
                idempotency_key=idempotency_key,
                payload_hash=payload_hash,
                args_digest=args_digest,
                effect_id=effect_id,
                policy_version=row["policy_version"],
                requester_principal_id=security.principal_id,
            )
