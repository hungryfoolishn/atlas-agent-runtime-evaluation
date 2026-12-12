"""Harness Effect Ledger (PostgreSQL) — storage layer.

FREEZE NOTE (Effect Protocol V1, docs/t2/T2_EFFECT_PROTOCOL_V1.md):

- This class is the ONLY code that touches ``atlas_eval.effect_ledger``.
  It is a pure STORAGE layer: no method ever commits or rolls back the
  connection. Transaction ownership belongs to the caller — production
  paths must go through ``atlas_eval.effects.EffectService`` (which owns
  the three phase transactions); legacy preflight callers commit
  explicitly.
- Status machine: PENDING / COMMITTED / UNKNOWN / REJECTED with claim
  fencing (owner_token + claim_epoch + owner_expires_at).

Legacy single-phase semantics (``commit()``) are preserved for the M2/T2
preflight code paths: same (tenant_id, idempotency_key) + same action +
same payload hash -> REPLAYED; same key but different payload hash ->
CONFLICT; non-committed rows refuse blind retry.
"""

from __future__ import annotations

import json
import uuid

from .pg import RLS_TENANT_GUC, HARNESS_SCHEMA
from .security_context import validate_tenant_id


class TenantMismatch(RuntimeError):
    """A connection already scoped to another tenant refused a re-scope.

    EffectLedger connections are single-tenant by design (sticky RLS
    connection default); a different explicit tenant on the same connection
    must reconnect or explicitly RESET the tenant context first.
    """


class TenantContextMissing(RuntimeError):
    """A tenant-less EffectLedger call ran without any RLS tenant context.

    Fail-closed: pass an explicit tenant_id parameter or set the context via
    atlas_eval.pg.set_tenant_context before calling tenant-less methods.
    """


_EFFECT_COLUMNS = (
    "effect_id, tenant_id, run_id, operation_id, idempotency_key, action, "
    "resource_id, payload_hash, status, result_json, provider_reference, "
    "owner_token, owner_expires_at, claim_epoch, created_at, updated_at"
)


class PayloadConflict(RuntimeError):
    """Same idempotency key committed with a different payload."""


class EffectLedger:
    """Harness Effect Ledger storage layer (FORCE-RLS aware).

    Tenant context (sticky connection default): every tenant-parameterized
    method validates its tenant and installs the RLS context
    (``atlas_eval.tenant_id`` session default, committed immediately) on the
    first call; tenant-less methods (fenced_transition, unfenced_transition,
    find_simulated_effect, insert_audit without a payload tenant) use the
    sticky default and fail closed when none exists. A DIFFERENT explicit
    tenant on an already-scoped connection is refused (TenantMismatch):
    EffectLedger connections are single-tenant.

    POOL-HYGIENE DUTY: the sticky default survives COMMIT and must be
    cleared before a connection returns to a pool:
    ``atlas_eval.pg.reset_tenant_context(conn)`` (EffectService.close
    already does this for service-owned connections).
    """

    def __init__(self, conn) -> None:
        self.conn = conn

    # ------------------------------------------------------------------
    # RLS tenant context (FORCE RLS: every statement is scoped by
    # tenant_id = current_setting('atlas_eval.tenant_id', true))
    # ------------------------------------------------------------------

    def _current_tenant_setting(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT current_setting(%s, true)", (RLS_TENANT_GUC,))
            value = cur.fetchone()[0]
        return value or None

    def _ensure_tenant(self, tenant_id) -> str:
        """Validate an explicit tenant param and set the RLS context.

        First tenant-parameterized call on a connection also installs the
        STICKY session default (committed immediately) so subsequent
        tenant-less calls (fenced_transition, find_simulated_effect,
        insert_audit, ...) stay scoped. A DIFFERENT explicit tenant on an
        already-scoped connection is refused (tenant_mismatch): EffectLedger
        connections are single-tenant; RESET the context first to re-scope.
        """
        tenant_id = validate_tenant_id(tenant_id)
        current = self._current_tenant_setting()
        if current is not None and current != tenant_id:
            raise TenantMismatch(
                f"tenant_mismatch: connection is already scoped to "
                f"{current!r}; refusing {tenant_id!r} "
                "(EffectLedger connections are single-tenant; "
                f"RESET {RLS_TENANT_GUC} to re-scope)"
            )
        if current is None:
            from .pg import set_tenant_context

            set_tenant_context(self.conn, tenant_id, local=False)
        return tenant_id

    def _require_tenant_context(self) -> str:
        """Sticky default for tenant-less calls (fail-closed when unset)."""
        current = self._current_tenant_setting()
        if current is None:
            raise TenantContextMissing(
                "no RLS tenant context on this connection: pass an explicit "
                "tenant_id parameter or set it via "
                "atlas_eval.pg.set_tenant_context"
            )
        return current

    # ------------------------------------------------------------------
    # Legacy single-phase API (signature-compatible; storage-only now)
    # ------------------------------------------------------------------

    def commit(
        self,
        *,
        tenant_id: str,
        run_id: str,
        operation_id: str,
        idempotency_key: str,
        action: str,
        payload_hash: str,
        result: dict,
        provider_reference: str | None = None,
    ) -> tuple[str, dict]:
        """Attempt to commit one business effect (single-phase legacy path).

        Returns (outcome, effect) where outcome is "created" or "replayed".
        Raises PayloadConflict on a payload mismatch for the same key.
        NON-COMMITTING: the caller owns the transaction.
        """
        tenant_id = self._ensure_tenant(tenant_id)
        existing = self._find(tenant_id, idempotency_key)
        if existing is not None:
            self._assert_compatible(existing, action, payload_hash)
            if existing["status"] == "COMMITTED":
                self._audit(
                    "effect_replayed",
                    run_id=run_id,
                    tenant_id=tenant_id,
                    operation_id=operation_id,
                    idempotency_key=idempotency_key,
                )
                return "replayed", existing
            raise RuntimeError(
                f"effect {existing['effect_id']} in non-committed state "
                f"{existing['status']}; manual reconciliation required"
            )

        effect_id = f"fx-{uuid.uuid4().hex[:16]}"
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO {HARNESS_SCHEMA}.effect_ledger(
                    effect_id, tenant_id, run_id, operation_id, idempotency_key,
                    action, payload_hash, status, result_json, provider_reference
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,'COMMITTED',%s,%s)
                ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
                """,
                (
                    effect_id, tenant_id, run_id, operation_id, idempotency_key,
                    action, payload_hash, json.dumps(result), provider_reference,
                ),
            )
            inserted = cur.rowcount == 1
        if inserted:
            self._audit(
                "effect_created",
                run_id=run_id,
                tenant_id=tenant_id,
                operation_id=operation_id,
                idempotency_key=idempotency_key,
            )
            return "created", self._find(tenant_id, idempotency_key)

        # Lost a concurrent race: re-read and apply replay/conflict semantics.
        winner = self._find(tenant_id, idempotency_key)
        self._assert_compatible(winner, action, payload_hash)
        self._audit(
            "effect_replayed",
            run_id=run_id,
            tenant_id=tenant_id,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
        )
        return "replayed", winner

    def lookup_by_operation(self, tenant_id: str, operation_id: str) -> dict | None:
        tenant_id = self._ensure_tenant(tenant_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT effect_id, operation_id, idempotency_key, action, "
                f"payload_hash, status, result_json FROM {HARNESS_SCHEMA}.effect_ledger "
                f"WHERE tenant_id=%s AND operation_id=%s ORDER BY created_at LIMIT 1",
                (tenant_id, operation_id),
            )
            row = cur.fetchone()
        return self._row(row)

    def lookup_by_key(self, tenant_id: str, idempotency_key: str) -> dict | None:
        tenant_id = self._ensure_tenant(tenant_id)
        return self._find(tenant_id, idempotency_key)

    def effects(self, tenant_id: str | None = None) -> list[dict]:
        # Tenant-mandatory (T3-R-009): an unscoped listing is refused.
        if tenant_id is None:
            raise TenantContextMissing(
                "effects() requires an explicit tenant_id "
                "(unscoped effect listings are refused)"
            )
        tenant_id = self._ensure_tenant(tenant_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT effect_id, tenant_id, run_id, operation_id, "
                f"idempotency_key, action, payload_hash, status, result_json "
                f"FROM {HARNESS_SCHEMA}.effect_ledger WHERE tenant_id=%s "
                f"ORDER BY created_at",
                (tenant_id,),
            )
            return [self._row(r) for r in cur.fetchall()]

    def effect_count(self, tenant_id: str | None = None) -> int:
        # Tenant-mandatory (T3-R-009): an unscoped count is refused.
        if tenant_id is None:
            raise TenantContextMissing(
                "effect_count() requires an explicit tenant_id "
                "(unscoped effect counts are refused)"
            )
        tenant_id = self._ensure_tenant(tenant_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT COUNT(*) FROM {HARNESS_SCHEMA}.effect_ledger "
                f"WHERE tenant_id=%s",
                (tenant_id,),
            )
            return int(cur.fetchone()[0])

    # ------------------------------------------------------------------
    # Protocol V1 storage API (used by EffectService)
    # ------------------------------------------------------------------

    def find_full(self, tenant_id: str, idempotency_key: str) -> dict | None:
        tenant_id = self._ensure_tenant(tenant_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {_EFFECT_COLUMNS} FROM {HARNESS_SCHEMA}.effect_ledger "
                f"WHERE tenant_id=%s AND idempotency_key=%s",
                (tenant_id, idempotency_key),
            )
            row = cur.fetchone()
        return self._full_row(row)

    def insert_pending(
        self,
        *,
        effect_id: str,
        tenant_id: str,
        run_id: str,
        operation_id: str | None,
        idempotency_key: str,
        action: str,
        resource_id: str,
        payload_hash: str,
        owner_token: str,
        ttl_seconds: float,
    ) -> bool:
        """Fresh PENDING claim. Returns True when this caller won the key."""
        tenant_id = self._ensure_tenant(tenant_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO {HARNESS_SCHEMA}.effect_ledger(
                    effect_id, tenant_id, run_id, operation_id, idempotency_key,
                    action, resource_id, payload_hash, status, result_json,
                    provider_reference, owner_token, owner_expires_at, claim_epoch
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'PENDING',NULL,NULL,%s,
                        now() + (%s * interval '1 second'), 1)
                ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
                """,
                (
                    effect_id, tenant_id, run_id, operation_id,
                    idempotency_key, action, resource_id, payload_hash,
                    owner_token, float(ttl_seconds),
                ),
            )
            return cur.rowcount == 1

    def try_steal_expired(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        new_owner_token: str,
        ttl_seconds: float,
    ) -> int | None:
        """Steal an EXPIRED PENDING claim. Returns the new claim_epoch."""
        self._ensure_tenant(tenant_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {HARNESS_SCHEMA}.effect_ledger
                SET owner_token=%s,
                    owner_expires_at=now() + (%s * interval '1 second'),
                    claim_epoch=claim_epoch + 1,
                    updated_at=now()
                WHERE tenant_id=%s AND idempotency_key=%s
                  AND status='PENDING'
                  AND owner_expires_at IS NOT NULL
                  AND owner_expires_at < now()
                RETURNING claim_epoch
                """,
                (new_owner_token, float(ttl_seconds), tenant_id, idempotency_key),
            )
            row = cur.fetchone()
        return int(row[0]) if row else None

    def fenced_transition(
        self,
        *,
        effect_id: str,
        from_status: str,
        to_status: str,
        owner_token: str,
        claim_epoch: int,
        result: dict | None = None,
    ) -> int | None:
        """Fenced PENDING -> terminal transition; returns new epoch or None."""
        self._require_tenant_context()
        result_json = json.dumps(result, allow_nan=False) if result is not None else None
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {HARNESS_SCHEMA}.effect_ledger
                SET status=%s, result_json=%s, owner_token=NULL,
                    owner_expires_at=NULL, updated_at=now()
                WHERE effect_id=%s AND status=%s
                  AND owner_token=%s AND claim_epoch=%s
                RETURNING claim_epoch
                """,
                (to_status, result_json, effect_id, from_status,
                 owner_token, int(claim_epoch)),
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
    ) -> int | None:
        """Reconciliation transition (UNKNOWN -> terminal/PENDING).

        No fencing: UNKNOWN rows have no live claim. When targeting PENDING
        a fresh claim (token + TTL) is installed and the epoch advances.
        """
        self._require_tenant_context()
        result_json = json.dumps(result, allow_nan=False) if result is not None else None
        if to_status == "PENDING":
            if new_owner_token is None or ttl_seconds is None:
                raise ValueError("PENDING target requires new_owner_token and ttl_seconds")
            query = f"""
                UPDATE {HARNESS_SCHEMA}.effect_ledger
                SET status='PENDING', result_json=NULL, owner_token=%s,
                    owner_expires_at=now() + (%s * interval '1 second'),
                    claim_epoch=claim_epoch + 1, updated_at=now()
                WHERE effect_id=%s AND status=%s
                RETURNING claim_epoch
            """
            params = (new_owner_token, float(ttl_seconds), effect_id, from_status)
        else:
            query = f"""
                UPDATE {HARNESS_SCHEMA}.effect_ledger
                SET status=%s, result_json=%s, owner_token=NULL,
                    owner_expires_at=NULL, updated_at=now()
                WHERE effect_id=%s AND status=%s
                RETURNING claim_epoch
            """
            params = (to_status, result_json, effect_id, from_status)
        with self.conn.cursor() as cur:
            cur.execute(query, params)
            row = cur.fetchone()
        return int(row[0]) if row else None

    def insert_audit(self, kind: str, payload: dict) -> None:
        # M5 dual-write: tenant_id/run_id columns + payload keys. The tenant
        # comes from the payload (in scope of the audited effect) or from the
        # sticky connection default; an audit row is never written without a
        # tenant (the M5 trigger refuses as fail-closed backstop).
        payload_tenant = payload.get("tenant_id")
        if payload_tenant is not None:
            tenant_id = self._ensure_tenant(payload_tenant)
        else:
            tenant_id = self._require_tenant_context()
        run_id = payload.get("run_id")
        merged = dict(payload)
        merged["tenant_id"] = tenant_id
        if run_id is not None:
            merged.setdefault("run_id", run_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {HARNESS_SCHEMA}.audit_events"
                f"(kind, payload_json, tenant_id, run_id) VALUES (%s,%s,%s,%s)",
                (
                    kind, json.dumps(merged, default=str), tenant_id, run_id,
                ),
            )

    def audit_events(self, tenant_id: str) -> list[dict]:
        tenant_id = self._ensure_tenant(tenant_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT kind, payload_json FROM {HARNESS_SCHEMA}.audit_events "
                f"WHERE payload_json->>'tenant_id'=%s ORDER BY id",
                (tenant_id,),
            )
            rows = cur.fetchall()
        return [{"kind": k, "payload": p} for k, p in rows]

    def record_simulated_effect(
        self,
        *,
        effect_id: str,
        tenant_id: str,
        idempotency_key: str,
        action: str,
        payload_hash: str,
        result: dict,
        claim_epoch: int,
    ) -> None:
        """Append one simulated business-effect journal row.

        NON-COMMITTING by design: the write becomes durable atomically with
        the caller's surrounding phase transaction (T2), so the simulated
        effect and the ledger COMMITTED state share one commit — the outbox
        pattern for the simulated executor.
        """
        tenant_id = self._ensure_tenant(tenant_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO {HARNESS_SCHEMA}.simulated_effect_journal(
                    effect_id, tenant_id, idempotency_key, action,
                    payload_hash, result_json, claim_epoch
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    effect_id, tenant_id, idempotency_key, action,
                    payload_hash, json.dumps(result, allow_nan=False),
                    int(claim_epoch),
                ),
            )

    def find_simulated_effect(self, effect_id: str) -> list[dict]:
        self._require_tenant_context()
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT effect_id, tenant_id, idempotency_key, action, "
                f"payload_hash, result_json, claim_epoch "
                f"FROM {HARNESS_SCHEMA}.simulated_effect_journal "
                f"WHERE effect_id=%s ORDER BY id",
                (effect_id,),
            )
            rows = cur.fetchall()
        return [
            {
                "effect_id": r[0], "tenant_id": r[1], "idempotency_key": r[2],
                "action": r[3], "payload_hash": r[4],
                "result": r[5] if isinstance(r[5], dict) else json.loads(r[5]),
                "claim_epoch": int(r[6]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _find(self, tenant_id: str, idempotency_key: str) -> dict | None:
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT effect_id, tenant_id, run_id, operation_id, "
                f"idempotency_key, action, payload_hash, status, result_json "
                f"FROM {HARNESS_SCHEMA}.effect_ledger WHERE tenant_id=%s AND "
                f"idempotency_key=%s",
                (tenant_id, idempotency_key),
            )
            row = cur.fetchone()
        return self._row(row)

    @staticmethod
    def _row(row) -> dict | None:
        if row is None:
            return None
        result_json = row[8]
        return {
            "effect_id": row[0],
            "tenant_id": row[1],
            "run_id": row[2],
            "operation_id": row[3],
            "idempotency_key": row[4],
            "action": row[5],
            "payload_hash": row[6],
            "status": row[7],
            "result": result_json if isinstance(result_json, dict) else json.loads(result_json or "null"),
        }

    @staticmethod
    def _full_row(row) -> dict | None:
        if row is None:
            return None
        result_json = row[9]
        return {
            "effect_id": row[0],
            "tenant_id": row[1],
            "run_id": row[2],
            "operation_id": row[3],
            "idempotency_key": row[4],
            "action": row[5],
            "resource_id": row[6],
            "payload_hash": row[7],
            "status": row[8],
            "result": result_json if isinstance(result_json, dict) else json.loads(result_json or "null"),
            "provider_reference": row[10],
            "owner_token": row[11],
            "owner_expires_at": row[12],
            "claim_epoch": int(row[13]),
            "created_at": row[14],
            "updated_at": row[15],
        }

    @staticmethod
    def _assert_compatible(effect: dict, action: str, payload_hash: str) -> None:
        if effect["action"] != action or effect["payload_hash"] != payload_hash:
            raise PayloadConflict(
                f"idempotency_key {effect['idempotency_key']} already committed "
                f"as action={effect['action']} payload_hash={effect['payload_hash']}; "
                f"refusing action={action} payload_hash={payload_hash}"
            )

    def _audit(self, kind: str, **payload) -> None:
        self.insert_audit(kind, payload)
