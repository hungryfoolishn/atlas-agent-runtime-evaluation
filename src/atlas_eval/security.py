from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .models import Principal, RunContext
from .store import EvaluationStore


def canonical_payload_hash(payload: dict) -> str:
    """DELEGATE: the frozen Effect Protocol V1 hash (atlas_eval.effects)."""
    from .effects.canonical import canonical_payload_hash as _canonical_hash

    return _canonical_hash(payload)


def authorize_tool(principal: Principal, *, required_role: str, resource_tenant_id: str) -> None:
    if principal.tenant_id != resource_tenant_id:
        raise PermissionError("tenant_scope_denied")
    if required_role not in principal.roles:
        raise PermissionError("role_denied")


@dataclass(frozen=True, slots=True)
class ApprovalGrant:
    approval_id: str
    token: str
    expires_at: datetime


class ApprovalService:
    """Opaque signed approval token; durable record is authoritative for one-time use."""

    def __init__(self, store: EvaluationStore, secret: bytes):
        if len(secret) < 32:
            raise ValueError("approval_secret_must_be_at_least_32_bytes")
        self.store = store
        self.secret = secret

    def issue(
        self, context: RunContext, *, action: str, payload: dict,
        ttl: timedelta = timedelta(minutes=10),
    ) -> ApprovalGrant:
        approval_id = secrets.token_urlsafe(18)
        expires = datetime.now(timezone.utc) + ttl
        payload_hash = canonical_payload_hash(payload)
        claims = {
            "approval_id": approval_id, "run_id": context.run_id,
            "tenant_id": context.principal.tenant_id, "action": action,
            "payload_hash": payload_hash, "expires_at": expires.isoformat(),
        }
        body = json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()
        signature = hmac.new(self.secret, body, hashlib.sha256).hexdigest()
        token = body.hex() + "." + signature
        with self.store._connect() as db:
            db.execute(
                """INSERT INTO approvals
                (approval_id, run_id, tenant_id, action, payload_hash, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (approval_id, context.run_id, context.principal.tenant_id,
                 action, payload_hash, expires.isoformat()),
            )
        return ApprovalGrant(approval_id, token, expires)

    def consume(
        self, token: str, context: RunContext, *, action: str, payload: dict,
    ) -> None:
        try:
            body_hex, signature = token.split(".", 1)
            body = bytes.fromhex(body_hex)
            expected = hmac.new(self.secret, body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError
            claims = json.loads(body)
        except (ValueError, TypeError, json.JSONDecodeError):
            raise PermissionError("invalid_approval_token") from None

        now = datetime.now(timezone.utc)
        if claims.get("run_id") != context.run_id:
            raise PermissionError("approval_run_mismatch")
        if claims.get("tenant_id") != context.principal.tenant_id:
            raise PermissionError("approval_tenant_mismatch")
        if claims.get("action") != action:
            raise PermissionError("approval_action_mismatch")
        if claims.get("payload_hash") != canonical_payload_hash(payload):
            raise PermissionError("approval_payload_mismatch")
        try:
            expiry = datetime.fromisoformat(claims["expires_at"])
        except (KeyError, TypeError, ValueError):
            raise PermissionError("invalid_approval_expiry") from None
        if expiry <= now:
            raise PermissionError("approval_expired")

        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT run_id, tenant_id, action, payload_hash, expires_at, consumed_at
                FROM approvals WHERE approval_id=?""",
                (claims.get("approval_id"),),
            ).fetchone()
            if not row:
                raise PermissionError("approval_not_found")
            if row["consumed_at"] is not None:
                raise PermissionError("approval_already_consumed")
            if (row["run_id"], row["tenant_id"], row["action"], row["payload_hash"]) != (
                context.run_id, context.principal.tenant_id, action,
                canonical_payload_hash(payload)
            ):
                raise PermissionError("approval_record_mismatch")
            if datetime.fromisoformat(row["expires_at"]) <= now:
                raise PermissionError("approval_expired")
            changed = db.execute(
                "UPDATE approvals SET consumed_at=? WHERE approval_id=? AND consumed_at IS NULL",
                (now.isoformat(), claims["approval_id"]),
            ).rowcount
            if changed != 1:
                raise PermissionError("approval_already_consumed")


class BudgetExceeded(RuntimeError):
    pass


class BudgetGuard:
    """Run-scoped counters backed by the durable evaluation store."""

    def __init__(self, store: EvaluationStore):
        self.store = store

    def create(self, context: RunContext, *, max_tool_calls: int, max_tokens: int,
               max_runtime_seconds: float) -> None:
        if min(max_tool_calls, max_tokens) < 0 or max_runtime_seconds <= 0:
            raise ValueError("invalid_budget")
        with self.store._connect() as db:
            db.execute(
                """INSERT INTO run_budgets
                (run_id, tenant_id, max_tool_calls, max_tokens, max_runtime_seconds, started_at)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (context.run_id, context.principal.tenant_id, max_tool_calls,
                 max_tokens, max_runtime_seconds, datetime.now(timezone.utc).isoformat()),
            )

    def charge(self, context: RunContext, *, tool_calls: int = 0, tokens: int = 0) -> None:
        if tool_calls < 0 or tokens < 0:
            raise ValueError("negative_budget_charge")
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM run_budgets WHERE run_id=? AND tenant_id=?",
                (context.run_id, context.principal.tenant_id),
            ).fetchone()
            if not row:
                raise BudgetExceeded("budget_not_found")
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(row["started_at"])).total_seconds()
            new_tools, new_tokens = row["tool_calls"] + tool_calls, row["tokens"] + tokens
            if new_tools > row["max_tool_calls"]:
                raise BudgetExceeded("tool_call_budget_exceeded")
            if new_tokens > row["max_tokens"]:
                raise BudgetExceeded("token_budget_exceeded")
            if elapsed > row["max_runtime_seconds"]:
                raise BudgetExceeded("runtime_budget_exceeded")
            db.execute(
                "UPDATE run_budgets SET tool_calls=?, tokens=? WHERE run_id=?",
                (new_tools, new_tokens, context.run_id),
            )
