"""PostgreSQL infrastructure for M2 preflight.

DSN comes from the ATLAS_EVAL_PG_DSN environment variable so worker processes
never receive plaintext credentials in argv or evidence files. The harness
lives in its own `atlas_eval` schema, separate from framework-owned storage.
"""

from __future__ import annotations

import os

DSN_ENV = "ATLAS_EVAL_PG_DSN"
HARNESS_SCHEMA = "atlas_eval"


class PgConfigError(RuntimeError):
    pass


def dsn_from_env() -> str:
    dsn = os.environ.get(DSN_ENV, "").strip()
    if not dsn:
        raise PgConfigError(
            f"{DSN_ENV} is not set. Example local test DSN: "
            "postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test"
        )
    return dsn


def connect(dsn: str | None = None):
    if dsn is None:
        dsn = dsn_from_env()
    import psycopg

    return psycopg.connect(dsn)


def ensure_harness_schema(conn) -> None:
    """Create the harness schema: runs, crash markers, effect ledger, audit."""
    with conn.cursor() as cur:
        cur.execute(f"CREATE SCHEMA IF NOT EXISTS {HARNESS_SCHEMA}")
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.runs(
                run_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                candidate TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.crash_markers(
                id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                run_id TEXT NOT NULL,
                worker_id TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                crash_point TEXT NOT NULL,
                operation_id TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.effect_ledger(
                effect_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                action TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                status TEXT NOT NULL,
                result_json JSONB,
                provider_reference TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (tenant_id, idempotency_key)
            )
            """
        )
        # Effect Protocol V1 migration (docs/t2/T2_EFFECT_PROTOCOL_V1.md):
        # state machine columns, simulated-effect journal, status CHECK.
        cur.execute(
            f"""
            ALTER TABLE {HARNESS_SCHEMA}.effect_ledger
                ADD COLUMN IF NOT EXISTS resource_id TEXT NOT NULL DEFAULT '',
                ADD COLUMN IF NOT EXISTS owner_token TEXT,
                ADD COLUMN IF NOT EXISTS owner_expires_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS claim_epoch BIGINT NOT NULL DEFAULT 0
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.simulated_effect_journal(
                id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                effect_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                action TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                result_json JSONB NOT NULL,
                claim_epoch BIGINT NOT NULL DEFAULT 0,
                committed_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        cur.execute(
            f"""
            UPDATE {HARNESS_SCHEMA}.effect_ledger
            SET resource_id = SPLIT_PART(idempotency_key, ':', 3)
            WHERE resource_id = '' AND SPLIT_PART(idempotency_key, ':', 3) <> ''
            """
        )
        cur.execute(
            f"""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conname = 'effect_ledger_status_check'
                ) THEN
                    ALTER TABLE {HARNESS_SCHEMA}.effect_ledger
                        ADD CONSTRAINT effect_ledger_status_check
                        CHECK (status IN
                            ('PENDING','COMMITTED','UNKNOWN','REJECTED'))
                        NOT VALID;
                END IF;
            END
            $$;
            """
        )
        cur.execute(
            f"""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conname = 'effect_ledger_status_check'
                      AND NOT convalidated
                ) THEN
                    ALTER TABLE {HARNESS_SCHEMA}.effect_ledger
                        VALIDATE CONSTRAINT effect_ledger_status_check;
                END IF;
            END
            $$;
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.t1_events(
                id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                run_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                candidate TEXT NOT NULL,
                worker_id TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                step_id TEXT,
                event_type TEXT NOT NULL,
                occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                input_hash TEXT,
                output_hash TEXT,
                checkpoint_ref JSONB,
                metadata JSONB
            )
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.t1_step_execution(
                id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                run_id TEXT NOT NULL,
                step_id TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                worker_id TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                completed_at TIMESTAMPTZ,
                input_hash TEXT,
                output_hash TEXT,
                checkpoint_ref JSONB,
                UNIQUE (run_id, step_id, attempt)
            )
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.audit_events(
                id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                ts TIMESTAMPTZ NOT NULL DEFAULT now(),
                kind TEXT NOT NULL,
                payload_json JSONB
            )
            """
        )
    conn.commit()


def server_version(conn) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT version()")
        return cur.fetchone()[0]
