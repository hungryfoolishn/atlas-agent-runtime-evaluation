"""Harness Effect Ledger (PostgreSQL).

Business side effects are recorded here, independently of any framework
checkpoint or queue. Semantics per the M2 preflight design:

- same (tenant_id, idempotency_key) + same action + same payload hash ->
  REPLAYED: return the existing result, never create a second effect;
- same key but different payload hash -> CONFLICT: reject and audit;
- unknown/pending states are never silently retried (UNKNOWN is observable).
"""

from __future__ import annotations

import json
import uuid

from .pg import HARNESS_SCHEMA


class PayloadConflict(RuntimeError):
    """Same idempotency key committed with a different payload."""


class EffectLedger:
    def __init__(self, conn) -> None:
        self.conn = conn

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
        """Attempt to commit one business effect.

        Returns (outcome, effect) where outcome is "created" or "replayed".
        Raises PayloadConflict on a payload mismatch for the same key.
        """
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
        self.conn.commit()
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
        return self._find(tenant_id, idempotency_key)

    def effects(self, tenant_id: str | None = None) -> list[dict]:
        with self.conn.cursor() as cur:
            if tenant_id is None:
                cur.execute(
                    f"SELECT effect_id, tenant_id, run_id, operation_id, "
                    f"idempotency_key, action, payload_hash, status, result_json "
                    f"FROM {HARNESS_SCHEMA}.effect_ledger ORDER BY created_at"
                )
            else:
                cur.execute(
                    f"SELECT effect_id, tenant_id, run_id, operation_id, "
                    f"idempotency_key, action, payload_hash, status, result_json "
                    f"FROM {HARNESS_SCHEMA}.effect_ledger WHERE tenant_id=%s "
                    f"ORDER BY created_at",
                    (tenant_id,),
                )
            return [self._row(r) for r in cur.fetchall()]

    # -- internals -----------------------------------------------------------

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
    def _assert_compatible(effect: dict, action: str, payload_hash: str) -> None:
        if effect["action"] != action or effect["payload_hash"] != payload_hash:
            raise PayloadConflict(
                f"idempotency_key {effect['idempotency_key']} already committed "
                f"as action={effect['action']} payload_hash={effect['payload_hash']}; "
                f"refusing action={action} payload_hash={payload_hash}"
            )

    def _audit(self, kind: str, **payload) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {HARNESS_SCHEMA}.audit_events(kind, payload_json) "
                f"VALUES (%s,%s)",
                (kind, json.dumps(payload)),
            )
        self.conn.commit()
