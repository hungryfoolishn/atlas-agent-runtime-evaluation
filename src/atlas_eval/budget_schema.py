"""T6 Budget Core PostgreSQL schema (frozen: docs/t6/T6_BUDGET_DATABASE_SCHEMA.md).

Applied as an ordered, idempotent migration step from
``atlas_eval.pg.ensure_harness_schema`` BEFORE ``_apply_rls_policies`` so the
tenant-scoped budget tables automatically join the existing FORCE RLS sweep.

Frozen invariants implemented here:

- ``budget_policies`` is an immutable, platform-managed catalog (no tenant_id
  column; never exposed as tenant-writable state; UPDATE/DELETE rejected).
- ``budget_state`` is the admission ledger per tenant/run scope + dimension.
  Tenant rows have ``run_id IS NULL``; run rows carry the composite
  ``(run_id, tenant_id)`` foreign key to ``atlas_eval.runs`` (T3 identity
  preserved; M2 anchor required).
- ``budget_reservations`` is the authoritative state machine row
  (RESERVED/COMMITTED/RELEASED/UNKNOWN) with tenant-prefixed idempotency
  uniqueness ``(tenant_id, idempotency_key)`` and fenced owner metadata.
- ``budget_usage_records`` is append-only measurement/settlement evidence
  (UPDATE/DELETE rejected by trigger).
- BEFORE INSERT / BEFORE UPDATE triggers enforce the frozen state machine on
  BOTH insert and update (T5 P2-02 hardening: malformed terminal rows are
  rejected at the database layer, not just in the service).
"""

from __future__ import annotations

from .pg import (
    HARNESS_SCHEMA,
    _apply_pg_function,
    _ddl,
    _execute_ddl_with_lock_retry,
    _trigger_exists,
)

_BUDGET_DIMENSIONS = (
    "token",
    "model_call",
    "tool_call",
    "per_tool_call",
    "time",
    "cost",
    "concurrency",
    "subagent",
    "retry",
    "tenant",
)


def apply_budget_schema(conn, stats: dict) -> None:
    """Create/upgrade the T6 budget tables, constraints, triggers, indexes.

    Idempotent: ``CREATE ... IF NOT EXISTS`` everywhere, DO-block guarded
    constraints, and trigger existence checks. Must be called while RLS is
    un-forced (inside ``ensure_harness_schema``) and before RLS re-apply.
    """
    with conn.cursor() as cur:
        _create_budget_policies(cur, stats)
        _create_budget_state(cur, stats)
        _create_budget_reservations(cur, stats)
        _create_budget_usage_records(cur, stats)
        _create_budget_triggers(conn, stats)


def _create_budget_policies(cur, stats: dict) -> None:
    existed = cur.execute(
        "SELECT to_regclass(%s)", (f"{HARNESS_SCHEMA}.budget_policies",)
    ).fetchone()[0] is not None
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.budget_policies(
            policy_id       TEXT NOT NULL,
            policy_version  TEXT NOT NULL,
            dimension       TEXT NOT NULL CHECK (dimension IN
                ('token','model_call','tool_call','per_tool_call','time',
                 'cost','concurrency','subagent','retry','tenant')),
            scope           TEXT NOT NULL CHECK (scope IN
                ('tenant','run','operation')),
            tool_id         TEXT,
            unit            TEXT NOT NULL,
            limit_value     NUMERIC(20,4) NOT NULL CHECK (limit_value >= 0),
            estimate_kind   TEXT NOT NULL CHECK (estimate_kind IN
                ('fixed','floor','provider','executor','derived')),
            estimate_value  NUMERIC(20,4) NOT NULL CHECK (estimate_value >= 0),
            window_seconds  BIGINT CHECK (window_seconds IS NULL
                                          OR window_seconds > 0),
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (policy_id, policy_version, dimension, scope)
        )
        """
    )
    cur.execute(
        f"""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_budget_policy_tool
            ON {HARNESS_SCHEMA}.budget_policies(
                policy_id, policy_version, dimension, scope,
                COALESCE(tool_id, ''))
        """
    )
    _add_named_check(
        cur,
        "budget_policies",
        "budget_policy_tool_required",
        "dimension <> 'per_tool_call' OR tool_id IS NOT NULL",
    )
    if not existed:
        _ddl(stats, "T6: budget_policies table (immutable platform catalog)")


def _create_budget_state(cur, stats: dict) -> None:
    existed = cur.execute(
        "SELECT to_regclass(%s)", (f"{HARNESS_SCHEMA}.budget_state",)
    ).fetchone()[0] is not None
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.budget_state(
            budget_id        TEXT PRIMARY KEY,
            tenant_id        TEXT NOT NULL,
            run_id           TEXT,
            scope_type       TEXT NOT NULL CHECK (scope_type IN
                                 ('tenant','run','operation')),
            dimension        TEXT NOT NULL CHECK (dimension IN
                                 ('token','model_call','tool_call',
                                  'per_tool_call','time','cost',
                                  'concurrency','subagent','retry',
                                  'tenant')),
            tool_id          TEXT,
            policy_id        TEXT NOT NULL,
            policy_version   TEXT NOT NULL,
            limit_value      NUMERIC(20,4) NOT NULL CHECK (limit_value >= 0),
            reserved_amount  NUMERIC(20,4) NOT NULL DEFAULT 0
                                 CHECK (reserved_amount >= 0),
            committed_amount NUMERIC(20,4) NOT NULL DEFAULT 0
                                 CHECK (committed_amount >= 0),
            released_amount  NUMERIC(20,4) NOT NULL DEFAULT 0
                                 CHECK (released_amount >= 0),
            deadline_at      TIMESTAMPTZ,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    # Frozen UNIQUE includes a COALESCE expression; PostgreSQL requires an
    # expression unique INDEX (constraints accept plain columns only).
    cur.execute(
        f"""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_budget_state_scope
            ON {HARNESS_SCHEMA}.budget_state(
                tenant_id, run_id, scope_type, dimension,
                COALESCE(tool_id, ''))
        """
    )
    _add_named_check(
        cur,
        "budget_state",
        "budget_state_scope_run_id_check",
        "(scope_type = 'tenant') = (run_id IS NULL)",
    )
    _add_named_check(
        cur,
        "budget_state",
        "budget_state_tool_required_check",
        "dimension <> 'per_tool_call' OR tool_id IS NOT NULL",
    )
    _add_named_check(
        cur,
        "budget_state",
        "budget_state_time_deadline_check",
        "scope_type <> 'run' OR dimension <> 'time' OR deadline_at IS NOT NULL",
    )
    cur.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_budget_state_tenant
            ON {HARNESS_SCHEMA}.budget_state(tenant_id, dimension, scope_type)
        """
    )
    _add_named_check(
        cur,
        "budget_state",
        "budget_state_tenant_unknown_check",
        "lower(tenant_id) <> 'unknown'",
    )
    if not existed:
        _ddl(stats, "T6: budget_state admission ledger table")
    _add_composite_run_fk(cur, "budget_state", stats, existed)


def _create_budget_reservations(cur, stats: dict) -> None:
    existed = cur.execute(
        "SELECT to_regclass(%s)", (f"{HARNESS_SCHEMA}.budget_reservations",)
    ).fetchone()[0] is not None
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.budget_reservations(
            reservation_id      TEXT PRIMARY KEY,
            budget_id           TEXT NOT NULL REFERENCES
                                    {HARNESS_SCHEMA}.budget_state(budget_id),
            tenant_budget_id    TEXT NOT NULL REFERENCES
                                    {HARNESS_SCHEMA}.budget_state(budget_id),
            tenant_id           TEXT NOT NULL,
            run_id              TEXT NOT NULL,
            operation_id        TEXT NOT NULL,
            idempotency_key     TEXT NOT NULL,
            dimension           TEXT NOT NULL CHECK (dimension IN
                                    ('token','model_call','tool_call',
                                     'per_tool_call','time','cost',
                                     'concurrency','subagent','retry')),
            tool_id             TEXT,
            parent_operation_id TEXT,
            estimated_amount    NUMERIC(20,4) NOT NULL
                                    CHECK (estimated_amount > 0),
            actual_amount       NUMERIC(20,4),
            status              TEXT NOT NULL CHECK (status IN
                                    ('RESERVED','COMMITTED','RELEASED',
                                     'UNKNOWN')),
            owner_token         TEXT,
            claim_epoch         BIGINT NOT NULL DEFAULT 0,
            owner_expires_at    TIMESTAMPTZ,
            policy_id           TEXT NOT NULL,
            policy_version      TEXT NOT NULL,
            price_version       TEXT,
            measurement_source  TEXT,
            approximate         BOOLEAN NOT NULL DEFAULT false,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            settled_at          TIMESTAMPTZ,
            reconciled_at       TIMESTAMPTZ
        )
        """
    )
    cur.execute(
        f"""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_budget_reservation_idem
            ON {HARNESS_SCHEMA}.budget_reservations(
                tenant_id, idempotency_key)
        """
    )
    _add_named_check(
        cur,
        "budget_reservations",
        "budget_reservation_tool_required_check",
        "dimension <> 'per_tool_call' OR tool_id IS NOT NULL",
    )
    _add_named_check(
        cur,
        "budget_reservations",
        "budget_reservation_price_version_check",
        "dimension <> 'cost' OR price_version IS NOT NULL",
    )
    _add_named_check(
        cur,
        "budget_reservations",
        "budget_reservation_parent_required_check",
        "dimension <> 'subagent' OR parent_operation_id IS NOT NULL",
    )
    cur.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_budget_reservations_run
            ON {HARNESS_SCHEMA}.budget_reservations(
                tenant_id, run_id, status)
        """
    )
    cur.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_budget_reservations_budget
            ON {HARNESS_SCHEMA}.budget_reservations(budget_id, status)
        """
    )
    _add_named_check(
        cur,
        "budget_reservations",
        "budget_reservation_tenant_unknown_check",
        "lower(tenant_id) <> 'unknown'",
    )
    if not existed:
        _ddl(stats, "T6: budget_reservations state machine table")
    _add_composite_run_fk(cur, "budget_reservations", stats, existed)


def _create_budget_usage_records(cur, stats: dict) -> None:
    existed = cur.execute(
        "SELECT to_regclass(%s)", (f"{HARNESS_SCHEMA}.budget_usage_records",)
    ).fetchone()[0] is not None
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.budget_usage_records(
            usage_id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            reservation_id     TEXT NOT NULL REFERENCES
                                   {HARNESS_SCHEMA}.budget_reservations(
                                       reservation_id),
            tenant_id          TEXT NOT NULL,
            run_id             TEXT NOT NULL,
            operation_id       TEXT NOT NULL,
            dimension          TEXT NOT NULL,
            kind               TEXT NOT NULL CHECK (kind IN
                                   ('observation','settlement')),
            estimated_amount   NUMERIC(20,4) NOT NULL
                                   CHECK (estimated_amount >= 0),
            actual_amount      NUMERIC(20,4) CHECK (actual_amount >= 0),
            measurement_source TEXT NOT NULL,
            price_version      TEXT,
            approximate        BOOLEAN NOT NULL DEFAULT false,
            detail_json        JSONB,
            recorded_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (reservation_id, kind, measurement_source)
        )
        """
    )
    cur.execute(
        f"""
        CREATE INDEX IF NOT EXISTS idx_budget_usage_records_tenant
            ON {HARNESS_SCHEMA}.budget_usage_records(
                tenant_id, run_id, reservation_id)
        """
    )
    _add_named_check(
        cur,
        "budget_usage_records",
        "budget_usage_tenant_unknown_check",
        "lower(tenant_id) <> 'unknown'",
    )
    if not existed:
        _ddl(stats, "T6: budget_usage_records append-only evidence table")


def _create_budget_triggers(conn, stats: dict) -> None:
    _apply_pg_function(
        conn.cursor(),
        f"{HARNESS_SCHEMA}.enforce_budget_policies_immutable()",
        f"""
        CREATE OR REPLACE FUNCTION
            {HARNESS_SCHEMA}.enforce_budget_policies_immutable()
        RETURNS trigger AS $fn$
        BEGIN
            RAISE EXCEPTION
                'budget_policies is an immutable platform catalog; '
                'publish a new policy_version instead';
        END
        $fn$ LANGUAGE plpgsql
        """,
    )
    with conn.cursor() as cur:
        if not _trigger_exists(cur, "budget_policies", "budget_policies_immutable"):
            cur.execute(
                f"""
                CREATE TRIGGER budget_policies_immutable
                BEFORE UPDATE OR DELETE ON {HARNESS_SCHEMA}.budget_policies
                FOR EACH ROW EXECUTE FUNCTION
                    {HARNESS_SCHEMA}.enforce_budget_policies_immutable()
                """
            )
            _ddl(stats, "T6: budget_policies immutability trigger")

    _apply_pg_function(
        conn.cursor(),
        f"{HARNESS_SCHEMA}.enforce_budget_state_identity()",
        f"""
        CREATE OR REPLACE FUNCTION
            {HARNESS_SCHEMA}.enforce_budget_state_identity()
        RETURNS trigger AS $fn$
        BEGIN
            IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
               OR NEW.run_id IS DISTINCT FROM OLD.run_id
               OR NEW.scope_type IS DISTINCT FROM OLD.scope_type
               OR NEW.dimension IS DISTINCT FROM OLD.dimension
               OR NEW.tool_id IS DISTINCT FROM OLD.tool_id
               OR NEW.policy_id IS DISTINCT FROM OLD.policy_id
               OR NEW.policy_version IS DISTINCT FROM OLD.policy_version
               OR NEW.limit_value IS DISTINCT FROM OLD.limit_value THEN
                RAISE EXCEPTION 'budget_state identity is immutable';
            END IF;
            RETURN NEW;
        END
        $fn$ LANGUAGE plpgsql
        """,
    )
    with conn.cursor() as cur:
        if not _trigger_exists(cur, "budget_state", "budget_state_identity_immutable"):
            cur.execute(
                f"""
                CREATE TRIGGER budget_state_identity_immutable
                BEFORE UPDATE ON {HARNESS_SCHEMA}.budget_state
                FOR EACH ROW EXECUTE FUNCTION
                    {HARNESS_SCHEMA}.enforce_budget_state_identity()
                """
            )
            _ddl(stats, "T6: budget_state identity trigger")

    _apply_pg_function(
        conn.cursor(),
        f"{HARNESS_SCHEMA}.enforce_budget_reservation_insert()",
        f"""
        CREATE OR REPLACE FUNCTION
            {HARNESS_SCHEMA}.enforce_budget_reservation_insert()
        RETURNS trigger AS $fn$
        BEGIN
            IF NEW.status <> 'RESERVED' THEN
                RAISE EXCEPTION
                    'budget_reservations direct insert must create RESERVED '
                    'state only (T5 P2-02 hardening), got %', NEW.status;
            END IF;
            IF NEW.owner_token IS NULL OR NEW.claim_epoch <= 0
               OR NEW.owner_expires_at IS NULL
               OR NEW.owner_expires_at <= now() THEN
                RAISE EXCEPTION
                    'RESERVED budget reservation lacks live owner fencing';
            END IF;
            RETURN NEW;
        END
        $fn$ LANGUAGE plpgsql
        """,
    )
    _apply_pg_function(
        conn.cursor(),
        f"{HARNESS_SCHEMA}.enforce_budget_reservation_update()",
        f"""
        CREATE OR REPLACE FUNCTION
            {HARNESS_SCHEMA}.enforce_budget_reservation_update()
        RETURNS trigger AS $fn$
        BEGIN
            IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
               OR NEW.run_id IS DISTINCT FROM OLD.run_id
               OR NEW.budget_id IS DISTINCT FROM OLD.budget_id
               OR NEW.tenant_budget_id IS DISTINCT FROM OLD.tenant_budget_id
               OR NEW.operation_id IS DISTINCT FROM OLD.operation_id
               OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
               OR NEW.dimension IS DISTINCT FROM OLD.dimension
               OR NEW.tool_id IS DISTINCT FROM OLD.tool_id
               OR NEW.parent_operation_id
                  IS DISTINCT FROM OLD.parent_operation_id
               OR NEW.estimated_amount IS DISTINCT FROM OLD.estimated_amount
               OR NEW.policy_id IS DISTINCT FROM OLD.policy_id
               OR NEW.policy_version IS DISTINCT FROM OLD.policy_version THEN
                RAISE EXCEPTION 'budget reservation binding is immutable';
            END IF;
            IF OLD.status IN ('COMMITTED', 'RELEASED') THEN
                RAISE EXCEPTION
                    'budget reservation state % is terminal', OLD.status;
            END IF;
            IF NOT (
                (OLD.status = 'RESERVED' AND NEW.status IN
                    ('RESERVED', 'COMMITTED', 'RELEASED', 'UNKNOWN'))
             OR (OLD.status = 'UNKNOWN' AND NEW.status IN
                    ('UNKNOWN', 'COMMITTED', 'RELEASED'))
            ) THEN
                RAISE EXCEPTION 'illegal budget transition % -> %',
                    OLD.status, NEW.status;
            END IF;
            IF NEW.status = 'RESERVED' AND (
                NEW.owner_token IS NULL OR NEW.claim_epoch <= 0
                OR NEW.owner_expires_at IS NULL
            ) THEN
                RAISE EXCEPTION
                    'RESERVED budget reservation lacks live owner fencing';
            END IF;
            IF NEW.status = 'COMMITTED' AND (
                NEW.actual_amount IS NULL OR NEW.measurement_source IS NULL
                OR NEW.settled_at IS NULL
            ) THEN
                RAISE EXCEPTION
                    'COMMITTED budget reservation lacks settlement metadata';
            END IF;
            IF NEW.status = 'RELEASED' AND (
                NEW.measurement_source IS NULL OR NEW.settled_at IS NULL
            ) THEN
                RAISE EXCEPTION
                    'RELEASED budget reservation lacks release metadata';
            END IF;
            IF NEW.status = 'UNKNOWN' AND (
                NEW.owner_token IS NOT NULL
                OR (NEW.owner_expires_at IS NULL
                    AND NEW.measurement_source IS NULL)
            ) THEN
                RAISE EXCEPTION
                    'UNKNOWN budget reservation must be verifier/sweep-gated '
                    'without a live owner claim';
            END IF;
            RETURN NEW;
        END
        $fn$ LANGUAGE plpgsql
        """,
    )
    with conn.cursor() as cur:
        if not _trigger_exists(
            cur, "budget_reservations", "budget_reservation_insert_guard"
        ):
            cur.execute(
                f"""
                CREATE TRIGGER budget_reservation_insert_guard
                BEFORE INSERT ON {HARNESS_SCHEMA}.budget_reservations
                FOR EACH ROW EXECUTE FUNCTION
                    {HARNESS_SCHEMA}.enforce_budget_reservation_insert()
                """
            )
            _ddl(stats, "T6: budget_reservations insert guard trigger")
        if not _trigger_exists(
            cur, "budget_reservations", "budget_reservation_state_machine"
        ):
            cur.execute(
                f"""
                CREATE TRIGGER budget_reservation_state_machine
                BEFORE UPDATE ON {HARNESS_SCHEMA}.budget_reservations
                FOR EACH ROW EXECUTE FUNCTION
                    {HARNESS_SCHEMA}.enforce_budget_reservation_update()
                """
            )
            _ddl(stats, "T6: budget_reservations state machine trigger")

    _apply_pg_function(
        conn.cursor(),
        f"{HARNESS_SCHEMA}.enforce_budget_usage_records_append_only()",
        f"""
        CREATE OR REPLACE FUNCTION
            {HARNESS_SCHEMA}.enforce_budget_usage_records_append_only()
        RETURNS trigger AS $fn$
        BEGIN
            RAISE EXCEPTION
                'budget_usage_records is append-only; corrections are new '
                'rows, never rewrites';
        END
        $fn$ LANGUAGE plpgsql
        """,
    )
    with conn.cursor() as cur:
        if not _trigger_exists(
            cur, "budget_usage_records", "budget_usage_records_append_only"
        ):
            cur.execute(
                f"""
                CREATE TRIGGER budget_usage_records_append_only
                BEFORE UPDATE OR DELETE ON {HARNESS_SCHEMA}.budget_usage_records
                FOR EACH ROW EXECUTE FUNCTION
                    {HARNESS_SCHEMA}.enforce_budget_usage_records_append_only()
                """
            )
            _ddl(stats, "T6: budget_usage_records append-only trigger")


def _add_composite_run_fk(cur, table: str, stats: dict, existed: bool) -> None:
    """Composite (run_id, tenant_id) FK to runs for run-scoped child rows."""
    constraint = f"{table}_run_tenant_fk"
    cur.execute(
        """
        SELECT 1 FROM pg_constraint
        WHERE conname = %s AND conrelid = to_regclass(%s)::oid
        """,
        (constraint, f"{HARNESS_SCHEMA}.{table}"),
    )
    if cur.fetchone() is None:
        _execute_ddl_with_lock_retry(
            cur,
            f"""
            ALTER TABLE {HARNESS_SCHEMA}.{table}
                ADD CONSTRAINT {constraint}
                FOREIGN KEY (run_id, tenant_id)
                REFERENCES {HARNESS_SCHEMA}.runs(run_id, tenant_id)
            """,
        )
        if not existed:
            _ddl(stats, f"T6: {table} composite (run_id, tenant_id) FK")


def _add_named_check(cur, table: str, name: str, predicate: str) -> None:
    cur.execute(
        """
        SELECT 1 FROM pg_constraint
        WHERE conname = %s AND conrelid = to_regclass(%s)::oid
        """,
        (name, f"{HARNESS_SCHEMA}.{table}"),
    )
    if cur.fetchone() is None:
        _execute_ddl_with_lock_retry(
            cur,
            f"""
            ALTER TABLE {HARNESS_SCHEMA}.{table}
                ADD CONSTRAINT {name} CHECK ({predicate})
            """,
        )
