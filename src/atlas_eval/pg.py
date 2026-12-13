"""PostgreSQL infrastructure for M2 preflight + T3 Phase 1 isolation migration.

DSN comes from the ATLAS_EVAL_PG_DSN environment variable so worker processes
never receive plaintext credentials in argv or evidence files. The harness
lives in its own `atlas_eval` schema, separate from framework-owned storage.

T3 Phase 1 (docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md section 5) adds the
ordered, idempotent migrations M1-M9 on top of the legacy harness schema:

- M1  runs registry columns + historical backfill (never 'unknown' tenant)
- M2  runs composite anchor UNIQUE (run_id, tenant_id)
- M3  runtime_state_bindings + indexes + historical backfill/quarantine
- M4  t1_step_execution / crash_markers tenant column, CHECK, NOT NULL,
      write-time tenant derivation trigger, composite FK, extended UNIQUE
- M5  audit_events tenant/run columns, dual-write trigger, CHECK, NOT NULL,
      quarantine, indexes
- M6  simulated_effect_journal tenant UNIQUE + composite FK to effect_ledger
- M7  effect_ledger binding hardening (composite FK to runs is OPT-IN)
- M8  append-only enforcement (REVOKE UPDATE/DELETE/TRUNCATE is OPT-IN)
- M9  runs immutability trigger (tenant_id / security_fingerprint)

Historical-data policy (contract section 5.1): verifiable ownership is
backfilled in place; indeterminable rows are moved to
``atlas_eval.quarantine_<table>`` (same structure + quarantined_at + reason)
and NEVER defaulted to 'unknown'.

Compatibility mode (default): the composite effect_ledger->runs FK (M7) and
the append-only REVOKE (M8) are NOT applied; if a previous run applied them,
the default mode RESTORES T2 regression compatibility (DROP CONSTRAINT /
GRANT), because the frozen T2 regression suite (W4 section 5.2 R1-R8) writes
synthetic runs and test-cleanup DELETEs that those hardening steps would
break. Enable hardening with
``ensure_harness_schema(conn, strict_registry_anchoring=True)`` or the env
``ATLAS_EVAL_STRICT_REGISTRY_ANCHORING=1``. The rollback boundary is the
contract-sanctioned one: added DDL is DROP-able, REVOKE rolls back via GRANT.
"""

from __future__ import annotations

import hashlib
import threading
import json
import os
import time
from datetime import timezone

DSN_ENV = "ATLAS_EVAL_PG_DSN"
HARNESS_SCHEMA = "atlas_eval"
STRICT_ENV = "ATLAS_EVAL_STRICT_REGISTRY_ANCHORING"
MIGRATION_NAME = "T3_PHASE1_M1_M9"
#: System namespace for the migration report row (NOT a tenant; explicitly
#: not 'unknown' — contract section 5.1 forbids 'unknown' only).
MIGRATION_REPORT_TENANT = "__migration__"
#: Frozen RLS tenant-context GUC (master-frozen RLS design, transaction-level
#: tenant context). Unset context must DENY (current_setting(..., true) NULL).
RLS_TENANT_GUC = "atlas_eval.tenant_id"

APPEND_ONLY_TABLES = ("t1_events", "audit_events", "crash_markers")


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


def _new_stats() -> dict:
    return {"tables": {}, "ddl": [], "strict_registry_anchoring": False}


def _stat(stats: dict, table: str, key: str, value: int) -> None:
    entry = stats["tables"].setdefault(
        table, {"before": 0, "backfilled": 0, "quarantined": 0, "after": 0}
    )
    entry[key] = entry.get(key, 0) + int(value)


def _ddl(stats: dict, description: str) -> None:
    stats["ddl"].append(description)


def _table_oid(cur, table: str):
    cur.execute("SELECT to_regclass(%s)::oid", (f"{HARNESS_SCHEMA}.{table}",))
    return cur.fetchone()[0]


def _table_count(cur, table: str) -> int:
    if _table_oid(cur, table) is None:
        return 0
    cur.execute(f"SELECT COUNT(*) FROM {HARNESS_SCHEMA}.{table}")
    return int(cur.fetchone()[0])


def _has_column(cur, table: str, column: str) -> bool:
    cur.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema=%s AND table_name=%s AND column_name=%s",
        (HARNESS_SCHEMA, table, column),
    )
    return cur.fetchone() is not None


def _column_is_nullable(cur, table: str, column: str) -> bool | None:
    cur.execute(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_schema=%s AND table_name=%s AND column_name=%s",
        (HARNESS_SCHEMA, table, column),
    )
    row = cur.fetchone()
    return None if row is None else row[0] == "YES"


def _has_unique_on(cur, table: str, columns: tuple[str, ...]) -> bool:
    oid = _table_oid(cur, table)
    if oid is None:
        return False
    cur.execute(
        "SELECT attnum, attname FROM pg_attribute "
        "WHERE attrelid=%s AND attnum > 0",
        (oid,),
    )
    attnums = {name: num for num, name in cur.fetchall()}
    if any(column not in attnums for column in columns):
        return False
    wanted = {attnums[column] for column in columns}
    cur.execute(
        "SELECT conkey FROM pg_constraint "
        "WHERE conrelid=%s AND contype IN ('u','p')",
        (oid,),
    )
    for (conkey,) in cur.fetchall():
        if set(conkey) == wanted:
            return True
    return False


def _constraint_exists(cur, table: str, name: str) -> bool:
    oid = _table_oid(cur, table)
    if oid is None:
        return False
    cur.execute(
        "SELECT 1 FROM pg_constraint WHERE conrelid=%s AND conname=%s",
        (oid, name),
    )
    return cur.fetchone() is not None


def _constraint_validated(cur, table: str, name: str) -> bool:
    oid = _table_oid(cur, table)
    cur.execute(
        "SELECT convalidated FROM pg_constraint WHERE conrelid=%s AND conname=%s",
        (oid, name),
    )
    row = cur.fetchone()
    return bool(row[0]) if row else False


def _trigger_exists(cur, table: str, name: str) -> bool:
    oid = _table_oid(cur, table)
    if oid is None:
        return False
    cur.execute(
        "SELECT 1 FROM pg_trigger WHERE tgrelid=%s AND tgname=%s "
        "AND NOT tgisinternal",
        (oid, name),
    )
    return cur.fetchone() is not None


def _function_exists(cur, signature: str) -> bool:
    cur.execute("SELECT to_regprocedure(%s)", (signature,))
    return cur.fetchone()[0] is not None


def _privileges_missing(cur, table: str, privileges: tuple[str, ...]) -> bool:
    """True when the connecting role lacks any of *privileges* on *table*."""
    cur.execute(
        "SELECT to_regclass(%s) IS NOT NULL",
        (f"{HARNESS_SCHEMA}.{table}",),
    )
    if not cur.fetchone()[0]:
        return False
    for privilege in privileges:
        cur.execute(
            "SELECT has_table_privilege(%s, %s, %s)",
            (HARNESS_SCHEMA, f"{HARNESS_SCHEMA}.{table}", privilege),
        )
        if not cur.fetchone()[0]:
            return True
    return False


def _quarantine_columns(cur, table: str) -> list[str]:
    cur.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema=%s AND table_name=%s "
        "AND column_name NOT IN ('quarantined_at','reason') "
        "ORDER BY ordinal_position",
        (HARNESS_SCHEMA, table),
    )
    return [row[0] for row in cur.fetchall()]


_ENSURE_SCHEMA_LOCK = threading.Lock()
_ENSURE_SCHEMA_DONE = False


def ensure_harness_schema_once(conn, *, strict_registry_anchoring: bool | None = None) -> None:
    """Process-wide once-guard around :func:`ensure_harness_schema`.

    T3 Phase 1 (master integration fix): the RLS NO FORCE/FORCE migration
    window takes AccessExclusiveLocks; concurrent formal scenarios calling
    the full migration simultaneously deadlocked. Concurrent callers within
    one process serialize on this lock and skip re-running the migration
    once it has succeeded here. Cross-process invocations remain protected
    by the existing lock_timeout+retry pattern.
    """
    global _ENSURE_SCHEMA_DONE
    with _ENSURE_SCHEMA_LOCK:
        if not _ENSURE_SCHEMA_DONE:
            ensure_harness_schema(conn, strict_registry_anchoring=strict_registry_anchoring)
            _ENSURE_SCHEMA_DONE = True


def ensure_harness_schema(
    conn, *, strict_registry_anchoring: bool | None = None
) -> None:
    """Create/upgrade the harness schema (idempotent, ordered M1-M9).

    ``strict_registry_anchoring`` (or env ATLAS_EVAL_STRICT_REGISTRY_ANCHORING)
    additionally enforces M7 (effect_ledger composite FK to runs, after
    quarantining orphan rows) and M8 (append-only REVOKE). Default mode
    restores T2 regression compatibility instead (see module docstring).
    """
    if strict_registry_anchoring is None:
        strict_registry_anchoring = (
            os.environ.get(STRICT_ENV, "").strip() == "1"
        )
    stats = _new_stats()
    stats["strict_registry_anchoring"] = bool(strict_registry_anchoring)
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
        # Each ALTER is guarded in Python first: a no-op migration run must
        # not take ACCESS EXCLUSIVE locks (repeated ensure_harness_schema
        # calls run concurrently with polling readers / worker bootstraps).
        if not _has_column(cur, "effect_ledger", "resource_id"):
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

    # Migration privilege self-heal: the migration itself needs UPDATE/DELETE
    # for backfill + quarantine; apply contract M8 REVOKE only at the very
    # end (strict mode) so migrations can never be blocked by a previous
    # REVOKE (rollback path: GRANT, contract section 5.1.5).
    _grant_append_only_privileges(conn)
    # Refresh the immutability function BEFORE M1 so the Q3 fingerprint
    # re-backfill is admitted on databases that already carry the trigger.
    _apply_runs_immutability_function(conn)

    # RLS migration prep (frozen RLS design): the table owner is subject to
    # FORCE RLS, so row-touching migrations run inside the sanctioned
    # owner-privilege window: NO FORCE now, re-FORCE after R1-Rn below.
    _rls_unforce_all(conn, stats)
    _m_t5_approval_requests(conn, stats)

    _m1_runs_registry_columns(conn, stats)
    _m2_runs_composite_anchor(conn, stats)
    _m3_runtime_state_bindings(conn, stats)
    _m4_step_execution_and_crash_markers_tenant(conn, stats)
    _m5_audit_events_tenant(conn, stats)
    _m6_simulated_effect_journal_constraints(conn, stats)
    _m7_effect_ledger_binding_hardening(conn, stats, strict_registry_anchoring)
    if strict_registry_anchoring:
        _revoke_append_only_privileges(conn, stats)
    _m9_runs_immutability_trigger(conn, stats)
    # T6 Budget Core (frozen: docs/t6/T6_BUDGET_DATABASE_SCHEMA.md): new
    # tables join the ordered migration BEFORE RLS re-apply so tenant-
    # scoped budget tables receive ENABLE + FORCE RLS automatically.
    from .budget_schema import apply_budget_schema

    apply_budget_schema(conn, stats)
    _check_no_unknown_tenants(conn, stats)
    _apply_rls_policies(conn, stats)
    _write_migration_report(conn, stats)
    conn.commit()


def server_version(conn) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT version()")
        return cur.fetchone()[0]


# ---------------------------------------------------------------------------
# T3 Phase 1 migrations M1-M9 (contract section 5; each step idempotent)
# ---------------------------------------------------------------------------


def _m1_runs_registry_columns(conn, stats: dict) -> None:
    """M1: runs registry columns + historical backfill (never 'unknown')."""
    from .effects.canonical import canonical_payload_hash

    with conn.cursor() as cur:
        if not (
            _has_column(cur, "runs", "principal_id")
            and _has_column(cur, "runs", "security_fingerprint")
            and _has_column(cur, "runs", "auth_level")
        ):
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.runs
                    ADD COLUMN IF NOT EXISTS principal_id         TEXT,
                    ADD COLUMN IF NOT EXISTS principal_type       TEXT,
                    ADD COLUMN IF NOT EXISTS roles                TEXT[],
                    ADD COLUMN IF NOT EXISTS request_id           TEXT,
                    ADD COLUMN IF NOT EXISTS security_fingerprint TEXT,
                    ADD COLUMN IF NOT EXISTS issued_at            TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS auth_level           TEXT NOT NULL
                        DEFAULT 'harness_server_issued'
                """
            )
        _stat(stats, "runs", "before", _table_count(cur, "runs"))

        def _expected_fingerprint(
            tenant_id, principal_id, principal_type, roles, request_id,
            auth_level, moment,
        ):
            return canonical_payload_hash(
                {
                    "tenant_id": tenant_id,
                    "principal_id": principal_id or "controller-legacy",
                    "principal_type": principal_type or "controller",
                    "roles": sorted(roles or ["effect_operator"]),
                    "request_id": request_id if request_id else "",
                    "authentication": auth_level or "harness_server_issued",
                    "issued_at": moment.astimezone(timezone.utc).isoformat(),
                }
            )

        # Pass 1: rows with no fingerprint at all (fresh legacy rows).
        cur.execute(
            f"""
            SELECT run_id, tenant_id, principal_id, principal_type, roles,
                   request_id, issued_at, created_at, auth_level
            FROM {HARNESS_SCHEMA}.runs
            WHERE security_fingerprint IS NULL
            """
        )
        pending = cur.fetchall()
        backfilled = 0
        for (
            run_id, tenant_id, principal_id, principal_type, roles,
            request_id, issued_at, created_at, auth_level,
        ) in pending:
            fingerprint = _expected_fingerprint(
                tenant_id, principal_id, principal_type, roles, request_id,
                auth_level, issued_at or created_at,
            )
            cur.execute(
                f"""
                UPDATE {HARNESS_SCHEMA}.runs
                SET principal_id=COALESCE(principal_id, %s),
                    principal_type=COALESCE(principal_type, %s),
                    roles=COALESCE(roles, %s),
                    issued_at=COALESCE(issued_at, created_at),
                    security_fingerprint=%s
                WHERE run_id=%s AND security_fingerprint IS NULL
                """,
                (
                    "controller-legacy", "controller", ["effect_operator"],
                    fingerprint, run_id,
                ),
            )
            backfilled += cur.rowcount

        # Pass 2 (addendum V1.2 Q3): re-derive EVERY stored fingerprint under
        # the frozen canonical formula and correct drift (e.g. fingerprints
        # left by a pre-contract migration pass). The M9 immutability trigger
        # admits this exact re-derivation via a transaction-scoped migration
        # GUC; runtime tampering stays blocked.
        cur.execute(
            f"""
            SELECT run_id, tenant_id, principal_id, principal_type, roles,
                   request_id, auth_level, security_fingerprint,
                   COALESCE(issued_at, created_at)
            FROM {HARNESS_SCHEMA}.runs
            """
        )
        pending_rows = cur.fetchall()
        rebackfilled = 0
        with conn.transaction():
            cur.execute(
                "SET LOCAL atlas_eval.allow_fingerprint_rebackfill = 'on'"
            )
            for (
                run_id, tenant_id, principal_id, principal_type, roles,
                request_id, auth_level, stored, moment,
            ) in pending_rows:
                expected = _expected_fingerprint(
                    tenant_id, principal_id, principal_type, roles,
                    request_id, auth_level, moment,
                )
                if stored != expected:
                    cur.execute(
                        f"""
                        UPDATE {HARNESS_SCHEMA}.runs
                        SET principal_id=COALESCE(principal_id, %s),
                            principal_type=COALESCE(principal_type, %s),
                            roles=COALESCE(roles, %s),
                            issued_at=COALESCE(issued_at, created_at),
                            security_fingerprint=%s
                        WHERE run_id=%s
                        """,
                        (
                            "controller-legacy", "controller",
                            ["effect_operator"], expected, run_id,
                        ),
                    )
                    rebackfilled += cur.rowcount

        _stat(stats, "runs", "backfilled", backfilled)
        if "rebackfilled" not in stats["tables"].get("runs", {}):
            stats["tables"]["runs"]["rebackfilled"] = 0
        stats["tables"]["runs"]["rebackfilled"] += rebackfilled
        _stat(stats, "runs", "after", _table_count(cur, "runs"))
        if backfilled:
            _ddl(stats, "M1: backfilled runs registry columns")
        if rebackfilled:
            _ddl(stats, "M1: re-backfilled fingerprints under frozen formula")


def _m2_runs_composite_anchor(conn, stats: dict) -> None:
    """M2: runs composite anchor UNIQUE (run_id, tenant_id)."""
    with conn.cursor() as cur:
        if not _has_unique_on(cur, "runs", ("run_id", "tenant_id")):
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.runs
                    ADD CONSTRAINT runs_run_id_tenant_id_key
                    UNIQUE (run_id, tenant_id)
                """
            )
            _ddl(stats, "M2: runs UNIQUE (run_id, tenant_id)")


def _m3_runtime_state_bindings(conn, stats: dict) -> None:
    """M3: runtime_state_bindings table + indexes + historical backfill.

    Backfill derives run_id from the frozen ``t1-/t2-{run_id}`` namespaces
    and joins against runs; ids that cannot be resolved are recorded in
    quarantine_runtime_state_bindings (framework rows themselves are frozen
    read-only; framework schemas are NOT altered).
    """
    with conn.cursor() as cur:
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.runtime_state_bindings(
                id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                run_id         TEXT NOT NULL,
                tenant_id      TEXT NOT NULL,
                resource_type  TEXT NOT NULL,
                external_id    TEXT NOT NULL,
                created_by     TEXT NOT NULL DEFAULT 'controller',
                created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (resource_type, external_id),
                UNIQUE (run_id, resource_type, external_id),
                FOREIGN KEY (run_id, tenant_id)
                    REFERENCES {HARNESS_SCHEMA}.runs(run_id, tenant_id)
            )
            """
        )
        cur.execute(
            f"""CREATE INDEX IF NOT EXISTS idx_bindings_external
                ON {HARNESS_SCHEMA}.runtime_state_bindings(
                    resource_type, external_id)"""
        )
        cur.execute(
            f"""CREATE INDEX IF NOT EXISTS idx_bindings_tenant
                ON {HARNESS_SCHEMA}.runtime_state_bindings(tenant_id)"""
        )
        cur.execute(
            f"""CREATE INDEX IF NOT EXISTS idx_bindings_run
                ON {HARNESS_SCHEMA}.runtime_state_bindings(run_id)"""
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.quarantine_runtime_state_bindings(
                id             BIGINT,
                run_id         TEXT,
                tenant_id      TEXT,
                resource_type  TEXT,
                external_id    TEXT,
                created_by     TEXT,
                created_at     TIMESTAMPTZ,
                quarantined_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                reason         TEXT NOT NULL
            )
            """
        )
        _stat(
            stats, "runtime_state_bindings", "before",
            _table_count(cur, "runtime_state_bindings"),
        )
        backfilled = 0
        quarantined = 0
        for source_table, column, resource_type in (
            ("checkpoints", "thread_id", "langgraph_thread"),
            ("agno_eval.agno_sessions", "session_id", "agno_session"),
        ):
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (source_table,))
            if not cur.fetchone()[0]:
                continue
            cur.execute(
                f"""
                INSERT INTO {HARNESS_SCHEMA}.runtime_state_bindings(
                    run_id, tenant_id, resource_type, external_id, created_by
                )
                SELECT r.run_id, r.tenant_id, %s, d.ext_id, 'migration'
                FROM (
                    SELECT DISTINCT {column} AS ext_id
                    FROM {source_table}
                    WHERE {column} LIKE 't1-%%' OR {column} LIKE 't2-%%'
                ) d
                JOIN {HARNESS_SCHEMA}.runs r
                    ON r.run_id = substr(d.ext_id, 4)
                WHERE substr(d.ext_id, 4) <> ''
                ON CONFLICT (resource_type, external_id) DO NOTHING
                """,
                (resource_type,),
            )
            backfilled += cur.rowcount
            cur.execute(
                f"""
                INSERT INTO {HARNESS_SCHEMA}.quarantine_runtime_state_bindings(
                    resource_type, external_id, reason
                )
                SELECT %s, d.ext_id,
                       'unresolvable historical framework id '
                       '(no t1-/t2- prefix or unregistered run)'
                FROM (SELECT DISTINCT {column} AS ext_id FROM {source_table}) d
                WHERE NOT (
                    (d.ext_id LIKE 't1-%%' OR d.ext_id LIKE 't2-%%')
                    AND substr(d.ext_id, 4) <> ''
                    AND EXISTS (
                        SELECT 1 FROM {HARNESS_SCHEMA}.runs r
                        WHERE r.run_id = substr(d.ext_id, 4)
                    )
                )
                AND NOT EXISTS (
                    SELECT 1 FROM {HARNESS_SCHEMA}.runtime_state_bindings b
                    WHERE b.resource_type = %s AND b.external_id = d.ext_id
                )
                AND NOT EXISTS (
                    SELECT 1 FROM {HARNESS_SCHEMA}.quarantine_runtime_state_bindings q
                    WHERE q.resource_type = %s AND q.external_id = d.ext_id
                )
                """,
                (resource_type, resource_type, resource_type),
            )
            quarantined += cur.rowcount
        # Addendum V1.2 Q5: agno_run / agno_job external ids derived through
        # their session linkage (job.run_id / job.session_id -> agno session
        # with a frozen t1-/t2-{run_id} prefix -> registered run). Framework
        # schemas themselves are NOT altered; unresolvable ids are recorded
        # in quarantine (frozen read-only) and never defaulted to 'unknown'.
        for source_table, id_column, resource_type in (
            ("agno_eval.agno_runs", "run_id", "agno_run"),
            ("agno_eval.agno_jobs", "id", "agno_job"),
        ):
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (source_table,))
            if not cur.fetchone()[0]:
                continue
            cur.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema='agno_eval' AND table_name=%s "
                "AND column_name=%s",
                (source_table.split(".")[-1], id_column),
            )
            if cur.fetchone() is None:
                continue
            cur.execute(
                "SELECT to_regclass('agno_eval.agno_sessions') IS NOT NULL "
                "AND EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema='agno_eval' "
                "AND table_name='agno_sessions' AND column_name='session_id')"
            )
            if not cur.fetchone()[0]:
                continue
            cur.execute(
                f"""
                INSERT INTO {HARNESS_SCHEMA}.runtime_state_bindings(
                    run_id, tenant_id, resource_type, external_id, created_by
                )
                SELECT r.run_id, r.tenant_id, %s, s.{id_column}, 'migration'
                FROM {source_table} s
                JOIN agno_eval.agno_sessions sess
                    ON sess.session_id = s.session_id
                JOIN {HARNESS_SCHEMA}.runs r
                    ON r.run_id = substr(sess.session_id, 4)
                WHERE (sess.session_id LIKE 't1-%%'
                       OR sess.session_id LIKE 't2-%%')
                  AND substr(sess.session_id, 4) <> ''
                ON CONFLICT (resource_type, external_id) DO NOTHING
                """,
                (resource_type,),
            )
            backfilled += cur.rowcount
            cur.execute(
                f"""
                INSERT INTO {HARNESS_SCHEMA}.quarantine_runtime_state_bindings(
                    resource_type, external_id, reason
                )
                SELECT %s, s.{id_column},
                       'unresolvable agno external id (session linkage not '
                       'derivable to a registered run)'
                FROM {source_table} s
                WHERE NOT EXISTS (
                    SELECT 1 FROM {HARNESS_SCHEMA}.runtime_state_bindings b
                    WHERE b.resource_type = %s AND b.external_id = s.{id_column}
                )
                AND NOT EXISTS (
                    SELECT 1 FROM {HARNESS_SCHEMA}.quarantine_runtime_state_bindings q
                    WHERE q.resource_type = %s AND q.external_id = s.{id_column}
                )
                """,
                (resource_type, resource_type, resource_type),
            )
            quarantined += cur.rowcount
        _stat(stats, "runtime_state_bindings", "backfilled", backfilled)
        _stat(stats, "runtime_state_bindings", "quarantined", quarantined)
        _stat(
            stats, "runtime_state_bindings", "after",
            _table_count(cur, "runtime_state_bindings"),
        )
        if backfilled or quarantined:
            _ddl(stats, "M3: backfilled/quarantined historical bindings")


def _m4_step_execution_and_crash_markers_tenant(conn, stats: dict) -> None:
    """M4: t1_step_execution + crash_markers tenant column, CHECK, NOT NULL,
    write-time tenant derivation trigger, composite FK, extended UNIQUE."""
    with conn.cursor() as cur:
        _apply_pg_function(
            cur,
            f"{HARNESS_SCHEMA}.derive_tenant_from_runs()",
            f"""
            CREATE OR REPLACE FUNCTION {HARNESS_SCHEMA}.derive_tenant_from_runs()
            RETURNS trigger AS $fn$
            DECLARE
                registered_tenant TEXT;
                supplied_tenant TEXT;
            BEGIN
                -- Server-side tenant derivation (FC-7): the runs row is the
                -- authoritative registry; workers may never inject a tenant.
                supplied_tenant := NEW.tenant_id;
                SELECT tenant_id INTO registered_tenant
                FROM {HARNESS_SCHEMA}.runs WHERE run_id = NEW.run_id;
                IF registered_tenant IS NULL THEN
                    RAISE EXCEPTION
                        'write refused: run % is not registered in the Run '
                        'Registry (fail-closed, no unknown tenant)',
                        NEW.run_id USING ERRCODE = '23514';
                END IF;
                IF supplied_tenant IS NOT NULL
                   AND supplied_tenant <> registered_tenant THEN
                    RAISE EXCEPTION
                        'write refused: supplied tenant % does not match the '
                        'registry tenant for run % (fail-closed)',
                        supplied_tenant, NEW.run_id
                        USING ERRCODE = '23514';
                END IF;
                NEW.tenant_id := registered_tenant;
                RETURN NEW;
            END
            $fn$ LANGUAGE plpgsql
            """,
        )
        for table in ("t1_step_execution", "crash_markers"):
            if not _has_column(cur, table, "tenant_id"):
                cur.execute(
                    f"ALTER TABLE {HARNESS_SCHEMA}.{table} "
                    f"ADD COLUMN IF NOT EXISTS tenant_id TEXT"
                )
            before = _table_count(cur, table)
            _stat(stats, table, "before", before)
            cur.execute(
                f"""
                UPDATE {HARNESS_SCHEMA}.{table} t
                SET tenant_id = r.tenant_id
                FROM {HARNESS_SCHEMA}.runs r
                WHERE t.run_id = r.run_id AND t.tenant_id IS NULL
                """
            )
            _stat(stats, table, "backfilled", cur.rowcount)
            quarantine_table = f"quarantine_{table}"
            columns = _quarantine_columns(cur, table)
            column_list = ", ".join(columns)
            _create_quarantine_table(cur, table)
            cur.execute(
                f"""
                INSERT INTO {HARNESS_SCHEMA}.{quarantine_table}(
                    {column_list}, quarantined_at, reason
                )
                SELECT {column_list}, now(),
                       'orphan row: (run_id, tenant_id) not registered in runs'
                FROM {HARNESS_SCHEMA}.{table}
                WHERE tenant_id IS NULL
                """
            )
            _stat(stats, table, "quarantined", cur.rowcount)
            cur.execute(
                f"DELETE FROM {HARNESS_SCHEMA}.{table} WHERE tenant_id IS NULL"
            )
            check_name = f"{table}_tenant_check"
            if not _constraint_exists(cur, table, check_name):
                cur.execute(
                    f"ALTER TABLE {HARNESS_SCHEMA}.{table} "
                    f"ADD CONSTRAINT {check_name} "
                    f"CHECK (tenant_id <> '') NOT VALID"
                )
                _ddl(stats, f"M4: {check_name} added (NOT VALID)")
            if not _constraint_validated(cur, table, check_name):
                cur.execute(
                    f"ALTER TABLE {HARNESS_SCHEMA}.{table} "
                    f"VALIDATE CONSTRAINT {check_name}"
                )
            if _column_is_nullable(cur, table, "tenant_id"):
                cur.execute(
                    f"ALTER TABLE {HARNESS_SCHEMA}.{table} "
                    f"ALTER COLUMN tenant_id SET NOT NULL"
                )
                _ddl(stats, f"M4: {table}.tenant_id SET NOT NULL")
            if not _trigger_exists(cur, table, "derive_tenant_from_runs"):
                cur.execute(
                    f"DROP TRIGGER IF EXISTS derive_tenant_from_runs "
                    f"ON {HARNESS_SCHEMA}.{table}"
                )
                cur.execute(
                    f"""
                    CREATE TRIGGER derive_tenant_from_runs
                    BEFORE INSERT ON {HARNESS_SCHEMA}.{table}
                    FOR EACH ROW EXECUTE FUNCTION
                        {HARNESS_SCHEMA}.derive_tenant_from_runs()
                    """
                )
                _ddl(stats, f"M4: {table} tenant derivation trigger")
            fk_name = f"{table}_run_tenant_fk"
            if not _constraint_exists(cur, table, fk_name):
                cur.execute(
                    f"""
                    ALTER TABLE {HARNESS_SCHEMA}.{table}
                    ADD CONSTRAINT {fk_name}
                    FOREIGN KEY (run_id, tenant_id)
                    REFERENCES {HARNESS_SCHEMA}.runs(run_id, tenant_id)
                    NOT VALID
                    """
                )
                _ddl(stats, f"M4: {fk_name} added")
            if not _constraint_validated(cur, table, fk_name):
                cur.execute(
                    f"ALTER TABLE {HARNESS_SCHEMA}.{table} "
                    f"VALIDATE CONSTRAINT {fk_name}"
                )
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table}_tenant "
                f"ON {HARNESS_SCHEMA}.{table}(tenant_id)"
            )
        # t1_step_execution UNIQUE extended to (tenant_id, run_id, step_id,
        # attempt) (W4 section 2.4); the legacy 3-column UNIQUE is replaced.
        if not _has_unique_on(
            cur, "t1_step_execution", ("tenant_id", "run_id", "step_id", "attempt")
        ):
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.t1_step_execution
                DROP CONSTRAINT IF EXISTS
                    t1_step_execution_run_id_step_id_attempt_key
                """
            )
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.t1_step_execution
                ADD CONSTRAINT t1_step_execution_tenant_run_step_attempt_key
                UNIQUE (tenant_id, run_id, step_id, attempt)
                """
            )
            _ddl(stats, "M4: t1_step_execution UNIQUE extended with tenant_id")
        _stat(
            stats, "t1_step_execution", "after",
            _table_count(cur, "t1_step_execution"),
        )
        _stat(stats, "crash_markers", "after", _table_count(cur, "crash_markers"))


def _create_quarantine_table(cur, source_table: str) -> None:
    """Create ``quarantine_<table>`` mirroring the source structure."""
    quarantine = f"quarantine_{source_table}"
    if _table_oid(cur, quarantine) is not None:
        return
    cur.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
        (HARNESS_SCHEMA, source_table),
    )
    definitions = []
    for name, data_type in cur.fetchall():
        definitions.append(f"{name} {data_type}")
    cur.execute(
        f"""
        CREATE TABLE {HARNESS_SCHEMA}.{quarantine_table}(
            {", ".join(definitions)},
            quarantined_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            reason TEXT NOT NULL
        )
        """
    )


def _m5_audit_events_tenant(conn, stats: dict) -> None:
    """M5: audit_events tenant/run columns + dual-write trigger + NOT NULL."""
    with conn.cursor() as cur:
        if not (
            _has_column(cur, "audit_events", "tenant_id")
            and _has_column(cur, "audit_events", "run_id")
        ):
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.audit_events
                    ADD COLUMN IF NOT EXISTS tenant_id TEXT,
                    ADD COLUMN IF NOT EXISTS run_id TEXT
                """
            )
        before = _table_count(cur, "audit_events")
        _stat(stats, "audit_events", "before", before)
        cur.execute(
            f"""
            UPDATE {HARNESS_SCHEMA}.audit_events
            SET tenant_id = payload_json->>'tenant_id'
            WHERE tenant_id IS NULL
              AND COALESCE(payload_json->>'tenant_id','') <> ''
            """
        )
        _stat(stats, "audit_events", "backfilled", cur.rowcount)
        cur.execute(
            f"""
            UPDATE {HARNESS_SCHEMA}.audit_events
            SET run_id = payload_json->>'run_id'
            WHERE run_id IS NULL AND payload_json->>'run_id' IS NOT NULL
            """
        )
        _create_quarantine_table(cur, "audit_events")
        cur.execute(
            f"""
            INSERT INTO {HARNESS_SCHEMA}.quarantine_audit_events(
                id, ts, kind, payload_json, tenant_id, run_id,
                quarantined_at, reason
            )
            SELECT id, ts, kind, payload_json, tenant_id, run_id, now(),
                   'no derivable tenant (payload_json)'
            FROM {HARNESS_SCHEMA}.audit_events
            WHERE COALESCE(tenant_id,'') = ''
            """
        )
        _stat(stats, "audit_events", "quarantined", cur.rowcount)
        cur.execute(
            f"DELETE FROM {HARNESS_SCHEMA}.audit_events "
            f"WHERE COALESCE(tenant_id,'') = ''"
        )
        if not _constraint_exists(cur, "audit_events", "audit_events_tenant_check"):
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.audit_events
                ADD CONSTRAINT audit_events_tenant_check
                CHECK (tenant_id <> '') NOT VALID
                """
            )
            _ddl(stats, "M5: audit_events_tenant_check added (NOT VALID)")
        if not _constraint_validated(cur, "audit_events", "audit_events_tenant_check"):
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.audit_events
                VALIDATE CONSTRAINT audit_events_tenant_check
                """
            )
        if _column_is_nullable(cur, "audit_events", "tenant_id"):
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.audit_events
                ALTER COLUMN tenant_id SET NOT NULL
                """
            )
            _ddl(stats, "M5: audit_events.tenant_id SET NOT NULL")
        _apply_pg_function(
            cur,
            f"{HARNESS_SCHEMA}.audit_events_backfill_tenant()",
            f"""
            CREATE OR REPLACE FUNCTION
                {HARNESS_SCHEMA}.audit_events_backfill_tenant()
            RETURNS trigger AS $fn$
            DECLARE
                payload_tenant TEXT;
                derived_tenant TEXT;
            BEGIN
                IF NEW.tenant_id IS NOT NULL AND NEW.tenant_id <> '' THEN
                    RETURN NEW;
                END IF;
                IF NEW.payload_json IS NOT NULL THEN
                    payload_tenant := NEW.payload_json->>'tenant_id';
                    IF COALESCE(payload_tenant, '') <> '' THEN
                        NEW.tenant_id := payload_tenant;
                        -- Master ruling (sticky audit tenant): the derived
                        -- tenant also becomes the connection default so the
                        -- RLS WITH CHECK passes for audit writes that arrive
                        -- without an explicit tenant context (e.g. the
                        -- harness event connection).
                        PERFORM set_config(
                            '{RLS_TENANT_GUC}', NEW.tenant_id, false);
                        RETURN NEW;
                    END IF;
                    -- Server-side derivation from authoritative rows (FC-7):
                    -- effect_id is a globally unique ledger key, run_id maps
                    -- to the Run Registry. Never trust injected tenants.
                    IF COALESCE(NEW.payload_json->>'effect_id', '') <> '' THEN
                        SELECT l.tenant_id INTO derived_tenant
                        FROM {HARNESS_SCHEMA}.effect_ledger l
                        WHERE l.effect_id = NEW.payload_json->>'effect_id';
                        IF derived_tenant IS NOT NULL THEN
                            NEW.tenant_id := derived_tenant;
                            PERFORM set_config(
                                '{RLS_TENANT_GUC}', NEW.tenant_id, false);
                            RETURN NEW;
                        END IF;
                    END IF;
                    IF COALESCE(NEW.payload_json->>'run_id', '') <> '' THEN
                        SELECT r.tenant_id INTO derived_tenant
                        FROM {HARNESS_SCHEMA}.runs r
                        WHERE r.run_id = NEW.payload_json->>'run_id';
                        IF derived_tenant IS NOT NULL THEN
                            NEW.tenant_id := derived_tenant;
                            PERFORM set_config(
                                '{RLS_TENANT_GUC}', NEW.tenant_id, false);
                        END IF;
                    END IF;
                END IF;
                IF COALESCE(NEW.tenant_id, '') = '' THEN
                    RAISE EXCEPTION
                        'audit_events write refused: no derivable tenant '
                        '(column, payload tenant_id, effect_ledger.effect_id '
                        'or runs.run_id) (fail-closed, no unknown tenant)';
                END IF;
                IF NEW.run_id IS NULL AND NEW.payload_json IS NOT NULL THEN
                    NEW.run_id := NEW.payload_json->>'run_id';
                END IF;
                RETURN NEW;
            END
            $fn$ LANGUAGE plpgsql
            """,
        )
        if not _trigger_exists(cur, "audit_events", "audit_events_backfill_tenant"):
            cur.execute(
                f"""
                CREATE TRIGGER audit_events_backfill_tenant
                BEFORE INSERT ON {HARNESS_SCHEMA}.audit_events
                FOR EACH ROW EXECUTE FUNCTION
                    {HARNESS_SCHEMA}.audit_events_backfill_tenant()
                """
            )
            _ddl(stats, "M5: audit_events dual-write trigger")
        cur.execute(
            f"CREATE INDEX IF NOT EXISTS idx_audit_events_tenant "
            f"ON {HARNESS_SCHEMA}.audit_events(tenant_id)"
        )
        cur.execute(
            f"CREATE INDEX IF NOT EXISTS idx_audit_events_run "
            f"ON {HARNESS_SCHEMA}.audit_events(run_id)"
        )
        _stat(stats, "audit_events", "after", _table_count(cur, "audit_events"))


def _m6_simulated_effect_journal_constraints(conn, stats: dict) -> None:
    """M6: journal tenant cross-check/quarantine + tenant UNIQUE + FK."""
    with conn.cursor() as cur:
        if not _has_column(cur, "simulated_effect_journal", "tenant_id"):
            cur.execute(
                f"ALTER TABLE {HARNESS_SCHEMA}.simulated_effect_journal "
                f"ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            )
        before = _table_count(cur, "simulated_effect_journal")
        _stat(stats, "simulated_effect_journal", "before", before)
        cur.execute(
            f"""
            UPDATE {HARNESS_SCHEMA}.simulated_effect_journal
            SET tenant_id = SPLIT_PART(idempotency_key, ':', 1)
            WHERE tenant_id IS NULL
              AND SPLIT_PART(idempotency_key, ':', 1) <> ''
            """
        )
        _stat(stats, "simulated_effect_journal", "backfilled", cur.rowcount)
        cur.execute(
            f"""
            UPDATE {HARNESS_SCHEMA}.simulated_effect_journal j
            SET tenant_id = l.tenant_id
            FROM {HARNESS_SCHEMA}.effect_ledger l
            WHERE j.tenant_id IS NULL
              AND j.effect_id = l.effect_id
              AND j.idempotency_key = l.idempotency_key
            """
        )
        _create_quarantine_table(cur, "simulated_effect_journal")
        cur.execute(
            f"""
            INSERT INTO {HARNESS_SCHEMA}.quarantine_simulated_effect_journal(
                id, effect_id, tenant_id, idempotency_key, action, payload_hash,
                result_json, claim_epoch, committed_at, quarantined_at, reason
            )
            SELECT id, effect_id, tenant_id, idempotency_key, action,
                   payload_hash, result_json, claim_epoch, committed_at, now(),
                   'tenant mismatch or missing effect_ledger cross-check'
            FROM {HARNESS_SCHEMA}.simulated_effect_journal j
            WHERE COALESCE(j.tenant_id,'') = ''
               OR j.tenant_id IS DISTINCT FROM
                  SPLIT_PART(j.idempotency_key, ':', 1)
               OR NOT EXISTS (
                   SELECT 1 FROM {HARNESS_SCHEMA}.effect_ledger l
                   WHERE l.effect_id = j.effect_id
                     AND l.tenant_id = j.tenant_id
                     AND l.idempotency_key = j.idempotency_key
               )
            """
        )
        _stat(stats, "simulated_effect_journal", "quarantined", cur.rowcount)
        cur.execute(
            f"""
            DELETE FROM {HARNESS_SCHEMA}.simulated_effect_journal j
            WHERE COALESCE(j.tenant_id,'') = ''
               OR j.tenant_id IS DISTINCT FROM
                  SPLIT_PART(j.idempotency_key, ':', 1)
               OR NOT EXISTS (
                   SELECT 1 FROM {HARNESS_SCHEMA}.effect_ledger l
                   WHERE l.effect_id = j.effect_id
                     AND l.tenant_id = j.tenant_id
                     AND l.idempotency_key = j.idempotency_key
               )
            """
        )
        if not _has_unique_on(
            cur,
            "simulated_effect_journal",
            ("tenant_id", "idempotency_key", "claim_epoch"),
        ):
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.simulated_effect_journal
                ADD CONSTRAINT simulated_effect_journal_tenant_key_epoch_key
                UNIQUE (tenant_id, idempotency_key, claim_epoch)
                """
            )
            _ddl(stats, "M6: journal UNIQUE (tenant_id, idempotency_key, claim_epoch)")
        if not _has_unique_on(cur, "effect_ledger", ("effect_id", "tenant_id")):
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.effect_ledger
                ADD CONSTRAINT effect_ledger_effect_id_tenant_id_key
                UNIQUE (effect_id, tenant_id)
                """
            )
            _ddl(stats, "M6: effect_ledger UNIQUE (effect_id, tenant_id)")
        if not _constraint_exists(
            cur, "simulated_effect_journal", "journal_effect_tenant_fk"
        ):
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.simulated_effect_journal
                ADD CONSTRAINT journal_effect_tenant_fk
                FOREIGN KEY (effect_id, tenant_id)
                REFERENCES {HARNESS_SCHEMA}.effect_ledger(effect_id, tenant_id)
                NOT VALID
                """
            )
            _ddl(stats, "M6: journal_effect_tenant_fk added")
        if not _constraint_validated(
            cur, "simulated_effect_journal", "journal_effect_tenant_fk"
        ):
            cur.execute(
                f"""
                ALTER TABLE {HARNESS_SCHEMA}.simulated_effect_journal
                VALIDATE CONSTRAINT journal_effect_tenant_fk
                """
            )
        cur.execute(
            f"CREATE INDEX IF NOT EXISTS idx_journal_key "
            f"ON {HARNESS_SCHEMA}.simulated_effect_journal(idempotency_key)"
        )
        cur.execute(
            f"CREATE INDEX IF NOT EXISTS idx_journal_tenant "
            f"ON {HARNESS_SCHEMA}.simulated_effect_journal(tenant_id)"
        )
        _stat(
            stats, "simulated_effect_journal", "after",
            _table_count(cur, "simulated_effect_journal"),
        )


def _m7_effect_ledger_binding_hardening(
    conn, stats: dict, strict_registry_anchoring: bool
) -> None:
    """M7: effect_ledger binding hardening.

    Strict mode: quarantine effect/journal rows whose (run_id, tenant_id) is
    not registered, then enforce the composite FK to runs. Default mode:
    RESTORE T2 regression compatibility by dropping the FK (the frozen T2
    suite writes synthetic runs such as 'run-1' without registration; W4
    section 5.2 R1-R8 must stay green per contract section 6.5.5).
    """
    with conn.cursor() as cur:
        fk_name = "effect_ledger_run_tenant_fk"
        if not strict_registry_anchoring:
            if _constraint_exists(cur, "effect_ledger", fk_name):
                cur.execute(
                    f"ALTER TABLE {HARNESS_SCHEMA}.effect_ledger "
                    f"DROP CONSTRAINT {fk_name}"
                )
                _ddl(stats, "M7: dropped effect_ledger run FK (T2 compat mode)")
            return
        if _constraint_exists(cur, "effect_ledger", fk_name):
            return
        before = _table_count(cur, "effect_ledger")
        _stat(stats, "effect_ledger", "before", before)
        # Quarantine journal rows that point at orphan ledger rows first
        # (journal_effect_tenant_fk would otherwise block removal).
        _create_quarantine_table(cur, "simulated_effect_journal")
        cur.execute(
            f"""
            INSERT INTO {HARNESS_SCHEMA}.quarantine_simulated_effect_journal(
                id, effect_id, tenant_id, idempotency_key, action, payload_hash,
                result_json, claim_epoch, committed_at, quarantined_at, reason
            )
            SELECT j.id, j.effect_id, j.tenant_id, j.idempotency_key, j.action,
                   j.payload_hash, j.result_json, j.claim_epoch, j.committed_at,
                   now(), 'ledger row quarantined: unregistered run'
            FROM {HARNESS_SCHEMA}.simulated_effect_journal j
            WHERE EXISTS (
                SELECT 1 FROM {HARNESS_SCHEMA}.effect_ledger l
                WHERE l.effect_id = j.effect_id AND l.tenant_id = j.tenant_id
            )
            AND NOT EXISTS (
                SELECT 1 FROM {HARNESS_SCHEMA}.runs r
                WHERE r.run_id = (
                    SELECT l2.run_id FROM {HARNESS_SCHEMA}.effect_ledger l2
                    WHERE l2.effect_id = j.effect_id
                      AND l2.tenant_id = j.tenant_id
                )
            )
            """
        )
        journal_quarantined = cur.rowcount
        cur.execute(
            f"""
            DELETE FROM {HARNESS_SCHEMA}.simulated_effect_journal j
            USING {HARNESS_SCHEMA}.effect_ledger l
            WHERE l.effect_id = j.effect_id AND l.tenant_id = j.tenant_id
              AND NOT EXISTS (
                  SELECT 1 FROM {HARNESS_SCHEMA}.runs r
                  WHERE r.run_id = l.run_id
              )
            """
        )
        _create_quarantine_table(cur, "effect_ledger")
        cur.execute(
            f"""
            INSERT INTO {HARNESS_SCHEMA}.quarantine_effect_ledger(
                effect_id, tenant_id, run_id, operation_id, idempotency_key,
                action, payload_hash, status, result_json, provider_reference,
                created_at, updated_at, resource_id, owner_token,
                owner_expires_at, claim_epoch, quarantined_at, reason
            )
            SELECT effect_id, tenant_id, run_id, operation_id, idempotency_key,
                   action, payload_hash, status, result_json,
                   provider_reference, created_at, updated_at, resource_id,
                   owner_token, owner_expires_at, claim_epoch, now(),
                   'effect row references an unregistered run'
            FROM {HARNESS_SCHEMA}.effect_ledger l
            WHERE NOT EXISTS (
                SELECT 1 FROM {HARNESS_SCHEMA}.runs r
                WHERE r.run_id = l.run_id
            )
            """
        )
        ledger_quarantined = cur.rowcount
        cur.execute(
            f"""
            DELETE FROM {HARNESS_SCHEMA}.effect_ledger l
            WHERE NOT EXISTS (
                SELECT 1 FROM {HARNESS_SCHEMA}.runs r
                WHERE r.run_id = l.run_id
            )
            """
        )
        _stat(stats, "effect_ledger", "quarantined", ledger_quarantined)
        _stat(
            stats, "simulated_effect_journal", "quarantined", journal_quarantined
        )
        cur.execute(
            f"""
            ALTER TABLE {HARNESS_SCHEMA}.effect_ledger
            ADD CONSTRAINT {fk_name}
            FOREIGN KEY (run_id, tenant_id)
            REFERENCES {HARNESS_SCHEMA}.runs(run_id, tenant_id)
            NOT VALID
            """
        )
        cur.execute(
            f"ALTER TABLE {HARNESS_SCHEMA}.effect_ledger "
            f"VALIDATE CONSTRAINT {fk_name}"
        )
        _ddl(stats, "M7: effect_ledger composite FK to runs (strict mode)")
        _stat(stats, "effect_ledger", "after", _table_count(cur, "effect_ledger"))


def _grant_append_only_privileges(conn) -> None:
    """Restore full owner privileges (contract rollback path: GRANT).

    Skipped when the privileges are already present so steady-state schema
    runs stay lock-light (no-op migrations must not deadlock with readers).
    """
    with conn.cursor() as cur:
        for table in APPEND_ONLY_TABLES:
            if _privileges_missing(cur, table, ("UPDATE", "DELETE", "TRUNCATE")):
                cur.execute(
                    f"GRANT UPDATE, DELETE, TRUNCATE "
                    f"ON {HARNESS_SCHEMA}.{table} TO atlas_eval"
                )


def _revoke_append_only_privileges(conn, stats: dict) -> None:
    """M8: append-only enforcement (strict mode only; rollback = GRANT).

    Skipped when the privileges are already revoked (steady-state no-op).
    """
    with conn.cursor() as cur:
        changed = False
        for table in APPEND_ONLY_TABLES:
            if not _privileges_missing(
                cur, table, ("UPDATE", "DELETE", "TRUNCATE")
            ):
                cur.execute(
                    f"""
                    DO $do$
                    BEGIN
                        REVOKE UPDATE, DELETE, TRUNCATE
                            ON {HARNESS_SCHEMA}.{table} FROM atlas_eval;
                    EXCEPTION WHEN undefined_object THEN
                        NULL;  -- role absent: nothing to revoke
                    END
                    $do$;
                    """
                )
                changed = True
        if changed:
            _ddl(stats, "M8: append-only REVOKE applied (strict mode)")


def _execute_ddl_with_lock_retry(cur, ddl: str, *, attempts: int = 6) -> None:
    """Run owner DDL with a short lock timeout + retry.

    Concurrent windows may run ensure_harness_schema against the shared test
    DB; ACCESS EXCLUSIVE DDL can briefly block on their sessions. Retry
    instead of deadlocking the run.
    """
    import psycopg

    for attempt in range(attempts):
        try:
            with cur.connection.transaction():
                cur.execute("SET LOCAL lock_timeout = '3s'")
                cur.execute(ddl)
            return
        except Exception as exc:  # noqa: BLE001 - narrowed below
            if not isinstance(exc, psycopg.errors.LockNotAvailable) or attempt == attempts - 1:
                raise
            time.sleep(1.0 + attempt)


def _tenant_tables(cur) -> list[str]:
    """All atlas_eval tables that carry a tenant_id column (R1 scope)."""
    cur.execute(
        """
        SELECT c.relname FROM pg_class c
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'tenant_id'
        WHERE c.relnamespace = 'atlas_eval'::regnamespace
          AND c.relkind = 'r'
        ORDER BY c.relname
        """
    )
    return [row[0] for row in cur.fetchall()]


def _exempt_tables(cur) -> list[str]:
    """atlas_eval tables WITHOUT tenant_id (no RLS; justification reported)."""
    cur.execute(
        """
        SELECT c.relname FROM pg_class c
        LEFT JOIN pg_attribute a
            ON a.attrelid = c.oid AND a.attname = 'tenant_id'
        WHERE c.relnamespace = 'atlas_eval'::regnamespace
          AND c.relkind = 'r' AND a.attrelid IS NULL
        ORDER BY c.relname
        """
    )
    return [row[0] for row in cur.fetchall()]


def _rls_state(cur, table: str) -> tuple[bool, bool]:
    """(rowsecurity_enabled, forcerowsecurity) for one table."""
    cur.execute(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE oid = to_regclass(%s)::oid",
        (f"{HARNESS_SCHEMA}.{table}",),
    )
    row = cur.fetchone()
    if row is None:
        return (False, False)
    return (bool(row[0]), bool(row[1]))


def _policy_rev(cur, table: str) -> str | None:
    """Stored rev marker of tenant_isolation_<table> (COMMENT-based)."""
    cur.execute(
        """
        SELECT obj_description(p.oid, 'pg_policy') FROM pg_policy p
        WHERE p.polname = %s AND p.polrelid = to_regclass(%s)::oid
        """,
        (f"tenant_isolation_{table}", f"{HARNESS_SCHEMA}.{table}"),
    )
    row = cur.fetchone()
    return row[0] if row else None


def _rls_policy_body(table: str) -> str:
    return (
        f"tenant_id = current_setting('{RLS_TENANT_GUC}', true)"
    )


def set_tenant_context(conn, tenant_id: str, *, local: bool | None = None) -> None:
    """Set the RLS tenant GUC for *conn* (fail-closed tenant validation).

    - in an open transaction (or ``local=True``): ``set_config(..., true)``
      -> transaction-scoped, automatically cleaned up at COMMIT/ROLLBACK
      (no pool-reuse leak).
    - idle connection (or ``local=False``): session-scoped; callers own the
      connection lifetime (EffectService exclusive-connection contract) and
      can clear it with :func:`reset_tenant_context`.
    """
    from .security_context import validate_tenant_id

    tenant_id = validate_tenant_id(tenant_id)
    in_txn = conn.info.transaction_status != 0
    if local is None:
        local = in_txn
    if local and not in_txn:
        # SET LOCAL outside a transaction block would be ignored/warned; the
        # caller asked for transaction scope, so provide one (committed at
        # exit -- the value is cleaned up with it).
        with conn.transaction():
            conn.execute(
                "SELECT set_config(%s, %s, true)",
                (RLS_TENANT_GUC, tenant_id),
            )
        return
    if not in_txn:
        # Session-scope on an idle connection MUST be committed immediately:
        # SET / set_config(is_local=false) is transactional in PostgreSQL and
        # would otherwise revert on a later ROLLBACK (leaving '' = deny-all
        # instead of the intended tenant context).
        with conn.transaction():
            conn.execute(
                "SELECT set_config(%s, %s, false)",
                (RLS_TENANT_GUC, tenant_id),
            )
        return
    conn.execute(
        "SELECT set_config(%s, %s, %s)",
        (RLS_TENANT_GUC, tenant_id, bool(local)),
    )


def reset_tenant_context(conn) -> None:
    """Clear the RLS tenant GUC (session-level RESET)."""
    conn.execute(f"RESET {RLS_TENANT_GUC}")


def _apply_pg_function(cur, signature: str, ddl: str) -> None:
    """CREATE OR REPLACE a trigger function ONLY when its body changed.

    The body between the $fn$ markers is hashed and embedded as a
    ``-- pg_fn_rev:<hash>`` comment inside the stored function, so a
    steady-state migration run issues NO DDL at all: ACCESS EXCLUSIVE locks
    on functions can deadlock with other sessions holding prepared-statement
    dependency locks (observed with psycopg3 auto-prepare + DEALLOCATE ALL).
    """
    start = ddl.index("$fn$") + len("$fn$")
    end = ddl.rindex("$fn$")
    body = ddl[start:end]
    rev = hashlib.sha1(body.strip().encode("utf-8")).hexdigest()[:12]
    marker = f"-- pg_fn_rev:{rev}"
    cur.execute(
        "SELECT prosrc FROM pg_proc WHERE oid = to_regprocedure(%s)",
        (signature,),
    )
    row = cur.fetchone()
    if row is not None and row[0] is not None and marker in row[0]:
        return
    # Concurrent windows may run ensure_harness_schema against the shared
    # test DB; a function refresh can briefly block on their sessions.
    # Retry with a short lock timeout instead of deadlocking the run.
    ddl_text = ddl[:end] + marker + ddl[end:]
    for attempt in range(6):
        try:
            with cur.connection.transaction():
                cur.execute("SET LOCAL lock_timeout = '3s'")
                cur.execute(ddl_text)
            return
        except Exception as exc:  # noqa: BLE001 - narrowed below
            import psycopg

            if not isinstance(
                exc, psycopg.errors.LockNotAvailable
            ) or attempt == 5:
                raise
            time.sleep(1.0 + attempt)


def _apply_runs_immutability_function(conn) -> None:
    """Create/refresh the runs immutability trigger function.

    Refreshed EARLY in every migration run so M1's fingerprint re-backfill
    (addendum V1.2 Q3) is admitted by the current function body even on
    databases where a previous pass already installed the trigger.
    """
    with conn.cursor() as cur:
        _apply_pg_function(
            cur,
            f"{HARNESS_SCHEMA}.reject_run_identity_change()",
            f"""
            CREATE OR REPLACE FUNCTION
                {HARNESS_SCHEMA}.reject_run_identity_change()
            RETURNS trigger AS $fn$
            BEGIN
                IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id THEN
                    RAISE EXCEPTION
                        'atlas_eval.runs.tenant_id is immutable '
                        '(Run Registry binding, contract section 2.2)';
                END IF;
                IF OLD.security_fingerprint IS NOT NULL
                   AND NEW.security_fingerprint
                       IS DISTINCT FROM OLD.security_fingerprint
                   AND COALESCE(current_setting(
                           'atlas_eval.allow_fingerprint_rebackfill', true),
                           '') <> 'on' THEN
                    RAISE EXCEPTION
                        'atlas_eval.runs.security_fingerprint is immutable '
                        '(Run Registry binding, contract section 2.2)';
                END IF;
                RETURN NEW;
            END
            $fn$ LANGUAGE plpgsql
            """,
        )


def _m9_runs_immutability_trigger(conn, stats: dict) -> None:
    """M9: runs immutability trigger (tenant_id / security_fingerprint)."""
    with conn.cursor() as cur:
        existed = _function_exists(
            cur, f"{HARNESS_SCHEMA}.reject_run_identity_change()"
        )
        _apply_runs_immutability_function(conn)
        if not existed:
            _ddl(stats, "M9: reject_run_identity_change function")
        if not _trigger_exists(cur, "runs", "runs_identity_immutable"):
            cur.execute(
                f"""
                CREATE TRIGGER runs_identity_immutable
                BEFORE UPDATE ON {HARNESS_SCHEMA}.runs
                FOR EACH ROW EXECUTE FUNCTION
                    {HARNESS_SCHEMA}.reject_run_identity_change()
                """
            )
            _ddl(stats, "M9: runs_identity_immutable trigger")


def _rls_unforce_all(conn, stats: dict) -> None:
    """RLS prep: NO FORCE every forced tenant table (owner-privilege window).

    Sanctioned migration path (master-frozen RLS design): the table owner is
    subject to FORCE RLS, so row-touching migrations must run un-forced and
    re-force afterwards (_apply_rls_policies). NOT a runtime bypass: the
    window exists only inside ensure_harness_schema (stop-write migration).
    """
    with conn.cursor() as cur:
        unforced = []
        for table in _tenant_tables(cur):
            _, is_forced = _rls_state(cur, table)
            if is_forced:
                _execute_ddl_with_lock_retry(
                    cur,
                    f"ALTER TABLE {HARNESS_SCHEMA}.{table} "
                    f"NO FORCE ROW LEVEL SECURITY",
                )
                unforced.append(table)
    # Not counted as a migration CHANGE: the NO FORCE/FORCE pair restores the
    # exact prior state (sanctioned owner-privilege migration window).
    stats["rls_unforced"] = unforced


def _check_no_unknown_tenants(conn, stats: dict) -> None:
    """Contract 5.1.2: writing tenant_id='unknown' is FORBIDDEN anywhere.

    Verified inside the un-forced migration window (the only scope where the
    owner can see ALL rows); the result is recorded in the migration report
    for audit evidence.
    """
    with conn.cursor() as cur:
        counts = {}
        for table in _tenant_tables(cur):
            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.{table} "
                f"WHERE lower(tenant_id) = 'unknown'"
            )
            n = cur.fetchone()[0]
            if n:
                counts[table] = n
        stats["no_unknown_tenant_rows"] = len(counts) == 0
        stats["unknown_tenant_rows"] = counts


def _apply_rls_policies(conn, stats: dict) -> None:
    """R1-Rn: ENABLE + policy + FORCE RLS on every tenant-scoped table.

    Policy (master-frozen shape): USING (tenant_id =
    current_setting('atlas_eval.tenant_id', true)) WITH CHECK (...).
    Missing/unset context DENIES (NULL predicate). No GUC-based bypass
    policy exists. Exempt tables (no tenant_id) are recorded in the report
    with justification.
    """
    rev = hashlib.sha1(
        b"tenant_isolation_policy_v1:" + RLS_TENANT_GUC.encode("utf-8")
    ).hexdigest()[:12]
    tenant_tables = []
    exempt = {}
    with conn.cursor() as cur:
        tenant_tables = _tenant_tables(cur)
        for table in _exempt_tables(cur):
            exempt[table] = (
                "no tenant_id column; never read for tenant decisions "
                "(system/bootstrap/framework-owned table)"
            )
        for table in tenant_tables:
            enabled, is_forced = _rls_state(cur, table)
            if not enabled:
                _execute_ddl_with_lock_retry(
                    cur,
                    f"ALTER TABLE {HARNESS_SCHEMA}.{table} "
                    f"ENABLE ROW LEVEL SECURITY",
                )
                _ddl(stats, f"R: ENABLE RLS on {table}")
            predicate = _rls_policy_body(table)
            policy_exists = _policy_rev(cur, table) is not None
            stored_rev = _policy_rev(cur, table)
            if not policy_exists or stored_rev != f"pg_policy_rev:{rev}":
                _execute_ddl_with_lock_retry(
                    cur,
                    f"DROP POLICY IF EXISTS tenant_isolation_{table} "
                    f"ON {HARNESS_SCHEMA}.{table}",
                )
                cur.execute(
                    f"""
                    CREATE POLICY tenant_isolation_{table}
                        ON {HARNESS_SCHEMA}.{table}
                        AS PERMISSIVE FOR ALL TO atlas_eval
                        USING ({predicate})
                        WITH CHECK ({predicate})
                    """
                )
                cur.execute(
                    f"COMMENT ON POLICY tenant_isolation_{table} "
                    f"ON {HARNESS_SCHEMA}.{table} "
                    f"IS 'pg_policy_rev:{rev}'"
                )
                _ddl(stats, f"R: policy tenant_isolation_{table} created")
            if not is_forced:
                _execute_ddl_with_lock_retry(
                    cur,
                    f"ALTER TABLE {HARNESS_SCHEMA}.{table} "
                    f"FORCE ROW LEVEL SECURITY",
                )
                if table not in stats.get("rls_unforced", []):
                    _ddl(stats, f"R: FORCE RLS on {table}")
        stats["rls"] = {
            "tenant_tables": sorted(tenant_tables),
            "exempt_tables": exempt,
            "policy_rev": rev,
        }


def _write_migration_report(conn, stats: dict) -> None:
    """Contract section 5.1.3: per-table migration report.

    Written ONLY when the migration actually changed something, so an
    idempotent re-run performs zero changes (section 5.1.4).
    """
    changed = bool(stats["ddl"]) or any(
        entry["backfilled"] or entry["quarantined"]
        for entry in stats["tables"].values()
    )
    if not changed:
        return
    report = {
        "migration": MIGRATION_NAME,
        "strict_registry_anchoring": stats["strict_registry_anchoring"],
        "ddl_applied": stats["ddl"],
        "tables": stats["tables"],
        "no_unknown_tenant_rows": stats.get("no_unknown_tenant_rows"),
        "unknown_tenant_rows": stats.get("unknown_tenant_rows", {}),
        "rls": stats.get("rls"),
    }
    with conn.cursor() as cur:
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {HARNESS_SCHEMA}.migration_report(
                id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                migration TEXT NOT NULL,
                report_json JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        report_json = json.dumps(report, default=str)
        cur.execute(
            f"INSERT INTO {HARNESS_SCHEMA}.migration_report(migration, report_json)"
            f" VALUES (%s, %s)",
            (MIGRATION_NAME, report_json),
        )
        cur.execute(
            "SELECT set_config(%s, %s, true)",
            (RLS_TENANT_GUC, MIGRATION_REPORT_TENANT),
        )
        cur.execute(
            f"""
            INSERT INTO {HARNESS_SCHEMA}.audit_events(
                kind, payload_json, tenant_id, run_id
            ) VALUES ('migration_report', %s, %s, NULL)
            """,
            (report_json, MIGRATION_REPORT_TENANT),
        )
def _m_t5_approval_requests(conn, stats: dict) -> None:
    """T5: approval_requests schema, immutable-binding trigger, and indexes.

    Called before RLS re-application. The table carries tenant_id, so the
    existing frozen RLS sweep makes it a tenant table automatically.
    """
    with conn.cursor() as cur:
        changed = _table_oid(cur, "approval_requests") is None
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS atlas_eval.approval_requests(
                approval_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                requester_principal_id TEXT NOT NULL,
                approver_policy_id TEXT NOT NULL,
                policy_version TEXT NOT NULL,
                resource_type TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                action_type TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                canonical_args_json JSONB NOT NULL,
                payload_hash TEXT NOT NULL,
                args_digest TEXT NOT NULL,
                status TEXT NOT NULL,
                reason TEXT,
                token_digest TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                expires_at TIMESTAMPTZ NOT NULL,
                decided_at TIMESTAMPTZ,
                approver_principal_id TEXT,
                decision_reason TEXT,
                version BIGINT NOT NULL DEFAULT 1,
                correlation_id TEXT,
                consumed_effect_id TEXT,
                consumed_operation_id TEXT,
                consumed_at TIMESTAMPTZ,
                UNIQUE (tenant_id, operation_id)
            )
            """
        )
        cur.execute(
            """
            DO $do$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conname='approval_requests_status_check'
                ) THEN
                    ALTER TABLE atlas_eval.approval_requests
                        ADD CONSTRAINT approval_requests_status_check
                        CHECK (status IN
                            ('PENDING','APPROVED','REJECTED','EXPIRED',
                             'REVOKED','CONSUMED'));
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conname='approval_requests_token_digest_check'
                ) THEN
                    ALTER TABLE atlas_eval.approval_requests
                        ADD CONSTRAINT approval_requests_token_digest_check
                        CHECK (token_digest ~ '^[0-9a-f]{64}$');
                END IF;
            END
            $do$;
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_approval_requests_tenant_status
                ON atlas_eval.approval_requests(tenant_id, status)
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_approval_requests_effect
                ON atlas_eval.approval_requests(consumed_effect_id)
            """
        )
        _apply_pg_function(
            cur,
            "atlas_eval.enforce_approval_requests_update()",
            """
            CREATE OR REPLACE FUNCTION
                atlas_eval.enforce_approval_requests_update()
            RETURNS trigger AS $fn$
            BEGIN
                IF NEW.approval_id IS DISTINCT FROM OLD.approval_id THEN
                    RAISE EXCEPTION 'approval binding is immutable';
                END IF;
                IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id THEN
                    RAISE EXCEPTION 'approval tenant is immutable';
                END IF;
                IF NEW.requester_principal_id
                   IS DISTINCT FROM OLD.requester_principal_id
                OR NEW.approver_policy_id
                   IS DISTINCT FROM OLD.approver_policy_id
                OR NEW.policy_version IS DISTINCT FROM OLD.policy_version
                OR NEW.resource_type IS DISTINCT FROM OLD.resource_type
                OR NEW.resource_id IS DISTINCT FROM OLD.resource_id
                OR NEW.action_type IS DISTINCT FROM OLD.action_type
                OR NEW.operation_id IS DISTINCT FROM OLD.operation_id
                OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
                OR NEW.canonical_args_json
                   IS DISTINCT FROM OLD.canonical_args_json
                OR NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
                OR NEW.args_digest IS DISTINCT FROM OLD.args_digest
                OR NEW.token_digest IS DISTINCT FROM OLD.token_digest
                OR NEW.created_at IS DISTINCT FROM OLD.created_at
                OR NEW.expires_at IS DISTINCT FROM OLD.expires_at THEN
                    RAISE EXCEPTION 'approval binding is immutable';
                END IF;
                IF NEW.version IS DISTINCT FROM OLD.version + 1 THEN
                    RAISE EXCEPTION 'approval version must increment';
                END IF;
                IF OLD.status IN
                    ('REJECTED','EXPIRED','REVOKED','CONSUMED')
                THEN
                    RAISE EXCEPTION 'approval state % is terminal', OLD.status;
                END IF;
                IF NOT (
                    (OLD.status='PENDING' AND NEW.status IN
                        ('APPROVED','REJECTED','EXPIRED','REVOKED'))
                 OR (OLD.status='APPROVED' AND NEW.status IN
                        ('EXPIRED','REVOKED','CONSUMED'))
                ) THEN
                    RAISE EXCEPTION 'illegal approval transition % -> %',
                        OLD.status, NEW.status;
                END IF;
                IF NEW.status IN
                    ('APPROVED','REJECTED','REVOKED','CONSUMED')
                THEN
                    IF NEW.decision_reason IS NULL
                       OR NEW.approver_principal_id IS NULL THEN
                        RAISE EXCEPTION 'approval decision lacks actor/reason';
                    END IF;
                END IF;
                IF NEW.status='EXPIRED' AND NEW.decision_reason IS NULL THEN
                    RAISE EXCEPTION 'approval expiration lacks reason';
                END IF;
                IF OLD.status='PENDING' AND NEW.status='APPROVED'
                   AND NEW.decided_at IS NULL THEN
                    RAISE EXCEPTION 'approval decision lacks decided_at';
                END IF;
                IF NEW.status='CONSUMED' AND (
                    NEW.consumed_effect_id IS NULL
                    OR NEW.consumed_operation_id IS NULL
                    OR NEW.consumed_at IS NULL
                ) THEN
                    RAISE EXCEPTION 'consumed approval lacks effect binding';
                END IF;
                RETURN NEW;
            END
            $fn$ LANGUAGE plpgsql
            """,
        )
        if not _trigger_exists(
            cur, "approval_requests", "approval_requests_lifecycle_immutable"
        ):
            cur.execute(
                """
                CREATE TRIGGER approval_requests_lifecycle_immutable
                BEFORE UPDATE ON atlas_eval.approval_requests
                FOR EACH ROW
                EXECUTE FUNCTION
                    atlas_eval.enforce_approval_requests_update()
                """
            )
            changed = True
        if changed:
            _ddl(stats, "T5: approval_requests schema, trigger, indexes")
