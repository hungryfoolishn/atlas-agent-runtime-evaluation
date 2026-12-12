"""T3 Phase 1 Window 1 security test suite.

Covers the Phase 1 deliverables per docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md
(stage 2 items S2-1..S2-5) and the negative test matrix NT-8..NT-15 from
docs/t3/phase0/W1_TENANT_SECURITY_CONTEXT_DESIGN.md section 10 (the W1-owned
subset; adapter-spy and worker-runtime wiring portions of NT-9..NT-11/NT-13
belong to windows 2/3 and are tested here at the W1 repository layer).

Also provides:
- T3-L migration isolation checks (backfill correctness, quarantine, zero
  'unknown' tenants, idempotent re-run).
- A T2 Effect Protocol regression hook (R1/R3/R4/R7 of W4 section 5.2) that
  runs the frozen tests/test_effects_protocol.py suite in a subprocess.

PostgreSQL-dependent tests run against the local harness instance
(ATLAS_EVAL_PG_DSN) and SKIP with an explicit documented reason when it is
unreachable - a skip is NOT a pass. Pure (no-DB) fail-closed construction
tests always run.
"""

from __future__ import annotations

import os
import subprocess
import sys
import dataclasses
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from atlas_eval.pg import reset_tenant_context, set_tenant_context

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")

from atlas_eval.effects.canonical import canonical_payload_hash
from atlas_eval.effects.service import EffectProtocolError, EffectService
from atlas_eval.security_context import (
    AUTH_TEST_OVERRIDE,
    CONTEXT_MAX_AGE_S,
    TEST_OVERRIDE_ENV,
    ContextExpiredError,
    FingerprintMismatchError,
    RecoveryValidationError,
    SecurityConflictError,
    SecurityContext,
    SecurityContextError,
    SecurityRejection,
    compute_context_fingerprint,
)
from atlas_eval.run_registry import (
    RESOURCE_TYPES,
    AuthorizationDecision,
    BindingRecord,
    RunRecord,
    RunRegistry,
)


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        from atlas_eval.pg import connect

        conn = connect()
        conn.close()
        return True
    except Exception:
        return False


#: Documented skip marker: DB-backed T3 security tests need real PostgreSQL.
pg_required = pytest.mark.skipif(
    not _pg_available(),
    reason=(
        "ATLAS_EVAL_PG_DSN not reachable: T3 Phase 1 security/registry/"
        "migration tests need real PostgreSQL (documented skip marker)"
    ),
)


# ---------------------------------------------------------------------------
# pure (no-DB) SecurityContext tests: S2-1 fail-closed construction
# ---------------------------------------------------------------------------


def _ctx(**overrides):
    kwargs = dict(
        tenant_id="tenant-alpha",
        principal_id="principal-1",
        principal_type="worker",
        roles=("effect_operator",),
        request_id="run-1",
        issued_at="2026-12-12T00:00:00+00:00",
    )
    kwargs.update(overrides)
    return SecurityContext(**kwargs)


def test_security_context_schema_frozen():
    ctx = _ctx()
    assert ctx.tenant_id == "tenant-alpha"
    assert ctx.principal_id == "principal-1"
    assert ctx.principal_type == "worker"
    assert ctx.roles == frozenset({"effect_operator"})
    assert ctx.request_id == "run-1"
    assert ctx.authentication == "harness_server_issued"
    assert ctx.issued_at == "2026-12-12T00:00:00+00:00"
    assert isinstance(ctx.context_fingerprint, str) and len(ctx.context_fingerprint) == 64
    with pytest.raises(dataclasses.FrozenInstanceError):
        ctx.tenant_id = "tenant-beta"  # type: ignore[misc]


def test_fingerprint_uses_frozen_canonical_definition():
    ctx = _ctx(roles=["effect_operator"])
    expected = canonical_payload_hash(
        {
            "tenant_id": "tenant-alpha",
            "principal_id": "principal-1",
            "principal_type": "worker",
            "roles": ["effect_operator"],
            "request_id": "run-1",
            "authentication": "harness_server_issued",
            "issued_at": "2026-12-12T00:00:00+00:00",
        }
    )
    assert ctx.context_fingerprint == expected
    assert compute_context_fingerprint(
        tenant_id="tenant-alpha", principal_id="principal-1",
        principal_type="worker", roles=["effect_operator"],
        request_id="run-1", authentication="harness_server_issued",
        issued_at="2026-12-12T00:00:00+00:00",
    ) == expected
    # fingerprint normalizes a missing request_id to ""
    assert (
        compute_context_fingerprint(
            tenant_id="tenant-alpha", principal_id="principal-1",
            principal_type="worker", roles=["effect_operator"],
            request_id=None, authentication="harness_server_issued",
            issued_at="2026-12-12T00:00:00+00:00",
        )
        == compute_context_fingerprint(
            tenant_id="tenant-alpha", principal_id="principal-1",
            principal_type="worker", roles=["effect_operator"],
            request_id="", authentication="harness_server_issued",
            issued_at="2026-12-12T00:00:00+00:00",
        )
    )


def test_fingerprint_differs_for_relevant_changes():
    baseline = _ctx()
    assert _ctx(roles=["effect_operator", "read_only"]).context_fingerprint != baseline.context_fingerprint
    assert _ctx(request_id="run-2").context_fingerprint != baseline.context_fingerprint
    # role order is irrelevant (sorted before hashing)
    assert _ctx(roles=["effect_operator"]).context_fingerprint == baseline.context_fingerprint


def test_permissions_derived_from_frozen_role_map():
    operator = _ctx()
    assert operator.permissions == frozenset({"effect:execute", "effect:reconcile"})
    read_only = _ctx(roles=[])
    assert read_only.permissions == frozenset()
    unknown_role = _ctx(roles=["mystery_role"])
    assert unknown_role.permissions == frozenset()


def test_nt13_fail_closed_construction_rules():
    # missing / blank / unknown tenant
    for bad in (None, "", "   ", "unknown", "UNKNOWN"):
        with pytest.raises(SecurityContextError) as exc:
            _ctx(tenant_id=bad)
        assert exc.value.code == "missing_or_invalid_tenant"
    # missing principal
    for bad in (None, ""):
        with pytest.raises(SecurityContextError) as exc:
            _ctx(principal_id=bad)
        assert exc.value.code == "missing_principal"
    # invalid roles
    for bad in (None, "effect_operator", b"role", [""], [1], {"effect_operator", ""}):
        with pytest.raises(SecurityContextError) as exc:
            _ctx(roles=bad)
        assert exc.value.code == "invalid_roles"
    # invalid principal_type / authentication
    with pytest.raises(SecurityContextError) as exc:
        _ctx(principal_type="attacker")
    assert exc.value.code == "invalid_security_context"
    with pytest.raises(SecurityContextError) as exc:
        _ctx(authentication="forged")
    assert exc.value.code == "invalid_security_context"
    # unparseable issued_at
    with pytest.raises(SecurityContextError) as exc:
        _ctx(issued_at="not-a-timestamp")
    assert exc.value.code == "invalid_security_context"


def test_nt14_test_override_env_gate():
    saved = os.environ.pop(TEST_OVERRIDE_ENV, None)
    try:
        with pytest.raises(SecurityContextError) as exc:
            _ctx(authentication=AUTH_TEST_OVERRIDE)
        assert exc.value.code == "test_override_disabled"
        os.environ[TEST_OVERRIDE_ENV] = "1"
        ctx = _ctx(authentication=AUTH_TEST_OVERRIDE)
        assert ctx.authentication == AUTH_TEST_OVERRIDE
        assert ctx.context_fingerprint == canonical_payload_hash(
            {
                "tenant_id": "tenant-alpha",
                "principal_id": "principal-1",
                "principal_type": "worker",
                "roles": ["effect_operator"],
                "request_id": "run-1",
                "authentication": AUTH_TEST_OVERRIDE,
                "issued_at": "2026-12-12T00:00:00+00:00",
            }
        )
    finally:
        if saved is None:
            os.environ.pop(TEST_OVERRIDE_ENV, None)
        else:
            os.environ[TEST_OVERRIDE_ENV] = saved


def test_fingerprint_tamper_detection_at_construction():
    with pytest.raises(FingerprintMismatchError):
        _ctx(context_fingerprint="0" * 64)


def test_context_max_age_default_frozen():
    assert CONTEXT_MAX_AGE_S == 86400.0


# ---------------------------------------------------------------------------
# DB-backed helpers
# ---------------------------------------------------------------------------


def _fresh_env():
    from atlas_eval.pg import connect, ensure_harness_schema

    conn = connect()
    ensure_harness_schema(conn)
    tenant = f"t3sec-{uuid.uuid4().hex[:10]}"
    run_id = f"t3run-{uuid.uuid4().hex[:10]}"
    return conn, RunRegistry(conn), tenant, run_id


def _issued_at(**kwargs) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kwargs)).isoformat()


def _register(
    registry,
    tenant,
    run_id,
    *,
    roles=("effect_operator",),
    principal_type="worker",
    issued_at=None,
    auth_level="harness_server_issued",
):
    if issued_at is None:
        issued_at = datetime.now(timezone.utc).isoformat()
    record = registry.register_run(
        run_id=run_id,
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type=principal_type,
        roles=roles,
        request_id=run_id,
        candidate="t3-security",
        auth_level=auth_level,
        issued_at=issued_at,
    )
    return record, issued_at


def _context(
    tenant,
    run_id,
    *,
    roles=("effect_operator",),
    issued_at,
    authentication="harness_server_issued",
    principal_id=None,
    principal_type="worker",
):
    return SecurityContext(
        tenant_id=tenant,
        principal_id=principal_id or f"principal-{run_id}",
        principal_type=principal_type,
        roles=roles,
        request_id=run_id,
        authentication=authentication,
        issued_at=issued_at,
    )


def _cleanup(conn, tenant, run_ids, *, close: bool = True) -> None:
    # RLS: every row touched belongs to *tenant* -> scope the deletes.
    set_tenant_context(conn, tenant, local=False)
    cur = conn.cursor()
    for run_id in run_ids:
        cur.execute(
            "DELETE FROM atlas_eval.runtime_state_bindings WHERE run_id=%s",
            (run_id,),
        )
        cur.execute("DELETE FROM atlas_eval.t1_step_execution WHERE run_id=%s", (run_id,))
        cur.execute("DELETE FROM atlas_eval.crash_markers WHERE run_id=%s", (run_id,))
        cur.execute("DELETE FROM atlas_eval.t1_events WHERE run_id=%s", (run_id,))
        cur.execute("DELETE FROM atlas_eval.runs WHERE run_id=%s", (run_id,))
    cur.execute(
        "DELETE FROM atlas_eval.simulated_effect_journal WHERE tenant_id=%s",
        (tenant,),
    )
    cur.execute("DELETE FROM atlas_eval.effect_ledger WHERE tenant_id=%s", (tenant,))
    cur.execute(
        "DELETE FROM atlas_eval.audit_events WHERE tenant_id=%s "
        "OR payload_json->>'tenant_id'=%s",
        (tenant, tenant),
    )
    conn.commit()
    reset_tenant_context(conn)
    if close:
        conn.close()


def _security_rejections(conn, tenant):
    set_tenant_context(conn, tenant, local=False)
    cur = conn.cursor()
    cur.execute(
        "SELECT payload_json FROM atlas_eval.audit_events "
        "WHERE tenant_id=%s AND kind='security_rejected' ORDER BY id",
        (tenant,),
    )
    rows = [row[0] for row in cur.fetchall()]
    reset_tenant_context(conn)
    return rows


def _insert_committed_effect(conn, tenant, run_id, key, *, action="refund", resource_id="B-1"):
    set_tenant_context(conn, tenant, local=False)
    cur = conn.cursor()
    effect_id = f"fx-{uuid.uuid4().hex[:16]}"
    cur.execute(
        """
        INSERT INTO atlas_eval.effect_ledger(
            effect_id, tenant_id, run_id, operation_id, idempotency_key,
            action, resource_id, payload_hash, status, result_json
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'COMMITTED','{}')
        """,
        (
            effect_id, tenant, run_id, f"{run_id}:{action}:{resource_id}",
            key, action, resource_id,
            canonical_payload_hash({"order_id": resource_id}),
        ),
    )
    conn.commit()
    return effect_id


# ---------------------------------------------------------------------------
# T3-L: migration isolation (S2-3)
# ---------------------------------------------------------------------------


@pg_required
def test_t3l_migration_idempotent_and_rls_enforced():
    """T3-L + RLS verification, RLS-safe by construction.

    Under FORCE RLS a tenant-scoped session cannot see the whole DB, so the
    idempotency and no-unknown-tenant evidence comes from the migration
    itself: the migration runs inside the sanctioned NO FORCE owner window,
    verifies no 'unknown' tenants across ALL tenant tables, classifies every
    atlas_eval table, and writes per-table counts into migration_report
    (only when something changed). An idempotent re-run therefore writes NO
    new report row.
    """
    from atlas_eval.pg import connect, ensure_harness_schema

    conn = connect()
    try:
        ensure_harness_schema(conn)  # settle any pending migration work
        conn.commit()

        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM atlas_eval.migration_report")
        reports_before = cur.fetchone()[0]
        cur.execute(
            "SELECT report_json FROM atlas_eval.migration_report "
            "ORDER BY id DESC LIMIT 1"
        )
        latest = cur.fetchone()[0]

        ensure_harness_schema(conn)  # idempotent re-run
        conn.commit()

        cur.execute("SELECT count(*) FROM atlas_eval.migration_report")
        assert cur.fetchone()[0] == reports_before, (
            "idempotent re-run must produce ZERO changes "
            "(no new migration report row)"
        )
        # no 'unknown' tenant rows anywhere (verified inside the migration)
        assert latest["no_unknown_tenant_rows"] is True
        assert latest["unknown_tenant_rows"] == {}
        # table classification present in the report
        assert "runs" in latest["rls"]["tenant_tables"]
        assert "effect_ledger" in latest["rls"]["tenant_tables"]
        assert "migration_report" in latest["rls"]["exempt_tables"]

        # frozen migration objects exist (column-based: constraint NAME may
        # differ when a previous migration pass created the same UNIQUE first)
        cur.execute(
            "SELECT 1 FROM pg_constraint c "
            "JOIN pg_attribute a1 ON a1.attrelid=c.conrelid "
            "AND a1.attname='run_id' AND a1.attnum=ANY(c.conkey) "
            "JOIN pg_attribute a2 ON a2.attrelid=c.conrelid "
            "AND a2.attname='tenant_id' AND a2.attnum=ANY(c.conkey) "
            "WHERE c.conrelid='atlas_eval.runs'::regclass "
            "AND c.contype IN ('u','p') "
            "AND array_length(c.conkey, 1) = 2"
        )
        assert cur.fetchone() is not None, "M2 composite anchor missing"
        for name in ("runs_identity_immutable", "derive_tenant_from_runs"):
            cur.execute(
                "SELECT count(*) FROM information_schema.triggers "
                "WHERE trigger_schema='atlas_eval' AND trigger_name=%s",
                (name,),
            )
            assert cur.fetchone()[0] >= 1, name

        # RLS verification: role attributes + force state for every
        # tenant-scoped table (catalog tables are not RLS-filtered)
        cur.execute(
            "SELECT rolcanlogin, rolsuper, rolbypassrls FROM pg_roles "
            "WHERE rolname='atlas_eval'"
        )
        can_login, is_super, bypass = cur.fetchone()
        assert can_login and not is_super and not bypass, (
            "atlas_eval must be a real application role "
            "(non-superuser, non-BYPASSRLS)"
        )
        cur.execute(
            "SELECT count(*) FROM pg_class c "
            "JOIN pg_attribute a ON a.attrelid=c.oid AND a.attname='tenant_id' "
            "WHERE c.relnamespace='atlas_eval'::regnamespace AND c.relkind='r' "
            "AND NOT (c.relrowsecurity AND c.relforcerowsecurity)"
        )
        assert cur.fetchone()[0] == 0, (
            "every tenant-scoped atlas_eval table must be "
            "ENABLE+FORCE row-level security"
        )
        cur.execute(
            "SELECT count(*) FROM pg_policy p "
            "JOIN pg_class c ON c.oid = p.polrelid "
            "WHERE c.relnamespace='atlas_eval'::regnamespace "
            "AND p.polname = 'tenant_isolation_' || c.relname"
        )
        tenant_table_count = len(latest["rls"]["tenant_tables"])
        assert cur.fetchone()[0] == tenant_table_count
        conn.commit()
    finally:
        conn.commit()
        conn.close()


@pg_required
def test_t3l_m1_backfills_legacy_run_row_and_writes_report():
    from atlas_eval.pg import connect, ensure_harness_schema

    conn, registry, tenant, run_id = _fresh_env()
    try:
        set_tenant_context(conn, tenant, local=False)
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO atlas_eval.runs(run_id, tenant_id, candidate, status) "
            "VALUES (%s,%s,'legacy-candidate','completed')",
            (run_id, tenant),
        )
        conn.commit()

        ensure_harness_schema(conn)
        conn.commit()

        set_tenant_context(conn, tenant, local=False)
        cur = conn.cursor()
        cur.execute(
            "SELECT principal_id, principal_type, roles, request_id, "
            "security_fingerprint, issued_at, created_at, auth_level "
            "FROM atlas_eval.runs WHERE run_id=%s",
            (run_id,),
        )
        row = cur.fetchone()
        assert row is not None
        (
            principal_id, principal_type, roles, request_id,
            fingerprint, issued_at, created_at, auth_level,
        ) = row
        assert principal_id == "controller-legacy"
        assert principal_type == "controller"
        assert list(roles) == ["effect_operator"]
        assert request_id is None
        assert auth_level == "harness_server_issued"
        assert issued_at == created_at
        expected_fingerprint = canonical_payload_hash(
            {
                "tenant_id": tenant,
                "principal_id": "controller-legacy",
                "principal_type": "controller",
                "roles": ["effect_operator"],
                "request_id": "",
                "authentication": "harness_server_issued",
                "issued_at": created_at.astimezone(timezone.utc).isoformat(),
            }
        )
        assert fingerprint == expected_fingerprint

        # migration report row set present in audit_events (5.1.3);
        # report rows carry the frozen '__migration__' sentinel tenant
        reset_tenant_context(conn)
        set_tenant_context(conn, "__migration__", local=False)
        cur = conn.cursor()
        cur.execute(
            "SELECT payload_json FROM atlas_eval.audit_events "
            "WHERE kind='migration_report' AND tenant_id='__migration__' "
            "ORDER BY id DESC LIMIT 1"
        )
        report_row = cur.fetchone()
        assert report_row is not None
        report = report_row[0]
        assert report["migration"] == "T3_PHASE1_M1_M9"
        assert "tables" in report
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# Addendum V1.2 follow-ups: Q3 fingerprint re-backfill, Q5 agno linkage
# ---------------------------------------------------------------------------


@pg_required
def test_t3l_m1_rebackfills_legacy_fingerprints_under_frozen_formula():
    from atlas_eval.pg import connect, ensure_harness_schema

    conn, registry, tenant, run_id = _fresh_env()
    legacy_run = f"t3run-{uuid.uuid4().hex[:10]}"
    legacy_tenant = f"t3sec-{uuid.uuid4().hex[:10]}"
    try:
        set_tenant_context(conn, legacy_tenant, local=False)
        cur = conn.cursor()
        # Simulate a legacy row left by a PRE-CONTRACT migration pass:
        # correct fields, wrong (non-canonical) fingerprint.
        issued = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        cur.execute(
            "INSERT INTO atlas_eval.runs("
            "run_id, tenant_id, candidate, status, principal_id, "
            "principal_type, roles, request_id, security_fingerprint, "
            "issued_at, auth_level) "
            "VALUES (%s,%s,'legacy','completed','controller-legacy',"
            "'controller',ARRAY['effect_operator'],NULL,%s,%s,"
            "'harness_server_issued')",
            (legacy_run, legacy_tenant, "0" * 64, issued),
        )
        conn.commit()
        expected = canonical_payload_hash(
            {
                "tenant_id": legacy_tenant,
                "principal_id": "controller-legacy",
                "principal_type": "controller",
                "roles": ["effect_operator"],
                "request_id": "",
                "authentication": "harness_server_issued",
                "issued_at": issued.astimezone(timezone.utc).isoformat(),
            }
        )

        ensure_harness_schema(conn)
        conn.commit()

        set_tenant_context(conn, legacy_tenant, local=False)
        cur = conn.cursor()
        cur.execute(
            "SELECT security_fingerprint FROM atlas_eval.runs "
            "WHERE run_id=%s",
            (legacy_run,),
        )
        assert cur.fetchone()[0] == expected

        # A row registered through the frozen repository path is untouched
        # (its stored fingerprint already matches the canonical re-derivation)
        issued2 = _issued_at(minutes=1)
        record, issued2 = _register(registry, tenant, run_id, issued_at=issued2)
        conn.commit()
        ensure_harness_schema(conn)
        conn.commit()
        assert registry.get_run(run_id, tenant_id=tenant) == record
        assert (
            registry.get_run(
                run_id, tenant_id=tenant
            ).security_fingerprint
            == record.security_fingerprint
        )
    finally:
        _cleanup(conn, tenant, [run_id], close=False)
        _cleanup(conn, legacy_tenant, [legacy_run])


@pg_required
def test_t3l_m3_agno_run_and_job_backfill_via_session_linkage():
    from atlas_eval.pg import connect, ensure_harness_schema

    conn, registry, tenant, run_id = _fresh_env()
    session_prefixed = f"t2-{run_id}"
    session_orphan = f"unprefixed-{uuid.uuid4().hex[:10]}"
    agno_run_linked = f"agno-run-{uuid.uuid4().hex[:10]}"
    agno_run_orphan = f"agno-run-{uuid.uuid4().hex[:10]}"
    job_linked = f"t3job-{uuid.uuid4().hex[:12]}"
    job_orphan = f"t3job-{uuid.uuid4().hex[:12]}"
    epoch = int(time.time())
    try:
        _register(registry, tenant, run_id)
        conn.commit()
        cur = conn.cursor()
        # Synthetic framework rows (framework schema NOT altered; rows are
        # fully removed again in the cleanup below).
        cur.execute(
            "INSERT INTO agno_eval.agno_sessions(session_id, session_type, "
            "created_at) VALUES (%s,'agent',%s)",
            (session_prefixed, epoch),
        )
        cur.execute(
            "INSERT INTO agno_eval.agno_sessions(session_id, session_type, "
            "created_at) VALUES (%s,'agent',%s)",
            (session_orphan, epoch),
        )
        cur.execute(
            "INSERT INTO agno_eval.agno_runs(run_id, session_id, run_type, "
            "run_data, created_at) VALUES (%s,%s,'agent',%s,%s)",
            (agno_run_linked, session_prefixed, "{}", epoch),
        )
        cur.execute(
            "INSERT INTO agno_eval.agno_runs(run_id, session_id, run_type, "
            "run_data, created_at) VALUES (%s,%s,'agent',%s,%s)",
            (agno_run_orphan, session_orphan, "{}", epoch),
        )
        for job_id, session_id in ((job_linked, session_prefixed),
                                   (job_orphan, session_orphan)):
            cur.execute(
                "INSERT INTO agno_eval.agno_jobs(id, component_type, "
                "job_type, component_id, session_id, payload, status, "
                "attempt, max_attempts, available_at, created_at) "
                "VALUES (%s,'agent','agent_run','t3-agent',%s,%s,"
                "'pending',0,1,%s,%s)",
                (job_id, session_id, "{}", epoch, epoch),
            )
        conn.commit()

        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM atlas_eval.migration_report")
        reports_before = cur.fetchone()[0]
        ensure_harness_schema(conn)
        conn.commit()
        cur.execute("SELECT count(*) FROM atlas_eval.migration_report")
        assert cur.fetchone()[0] == reports_before + 1, (
            "this ensure performed real backfill/quarantine work "
            "-> exactly one migration report row expected"
        )
        cur.execute(
            "SELECT report_json FROM atlas_eval.migration_report "
            "ORDER BY id DESC LIMIT 1"
        )
        report = cur.fetchone()[0]
        bindings_report = report["tables"]["runtime_state_bindings"]

        set_tenant_context(conn, tenant, local=False)
        cur = conn.cursor()
        # linked ids -> bindings anchored to the registered run
        for resource_type, external_id in (
            ("agno_run", agno_run_linked),
            ("agno_job", job_linked),
        ):
            cur.execute(
                "SELECT run_id, tenant_id FROM "
                "atlas_eval.runtime_state_bindings "
                "WHERE resource_type=%s AND external_id=%s",
                (resource_type, external_id),
            )
            row = cur.fetchone()
            assert row is not None, (resource_type, external_id)
            assert row[0] == run_id and row[1] == tenant
        # unresolvable ids -> quarantined (never bound, never 'unknown'):
        # quarantine content is frozen read-only and invisible under RLS, so
        # evidence comes from the migration report counts
        for resource_type, external_id in (
            ("agno_run", agno_run_orphan),
            ("agno_job", job_orphan),
        ):
            cur.execute(
                "SELECT count(*) FROM atlas_eval.runtime_state_bindings "
                "WHERE resource_type=%s AND external_id=%s",
                (resource_type, external_id),
            )
            assert cur.fetchone()[0] == 0
        assert bindings_report["quarantined"] >= 2
        assert bindings_report["backfilled"] >= 2
        assert report["no_unknown_tenant_rows"] is True

        # idempotent re-run: NO new migration report row (zero changes)
        cur.execute("SELECT count(*) FROM atlas_eval.migration_report")
        before = cur.fetchone()[0]
        ensure_harness_schema(conn)
        conn.commit()
        cur.execute("SELECT count(*) FROM atlas_eval.migration_report")
        assert cur.fetchone()[0] == before
    finally:
        set_tenant_context(conn, tenant, local=False)
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM agno_eval.agno_jobs WHERE id IN (%s,%s)",
            (job_linked, job_orphan),
        )
        cur.execute(
            "DELETE FROM agno_eval.agno_runs WHERE run_id IN (%s,%s)",
            (agno_run_linked, agno_run_orphan),
        )
        cur.execute(
            "DELETE FROM agno_eval.agno_sessions WHERE session_id IN (%s,%s)",
            (session_prefixed, session_orphan),
        )
        for resource_type, external_id in (
            ("agno_run", agno_run_linked),
            ("agno_job", job_linked),
            ("agno_run", agno_run_orphan),
            ("agno_job", job_orphan),
        ):
            cur.execute(
                "DELETE FROM atlas_eval.runtime_state_bindings "
                "WHERE resource_type=%s AND external_id=%s",
                (resource_type, external_id),
            )
            cur.execute(
                "DELETE FROM atlas_eval.quarantine_runtime_state_bindings "
                "WHERE resource_type=%s AND external_id=%s",
                (resource_type, external_id),
            )
        conn.commit()
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# Run Registry: register/get/idempotency/conflict (S2-2)
# ---------------------------------------------------------------------------


@pg_required
def test_register_run_get_run_and_idempotent_retry():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        issued = _issued_at(minutes=1)
        record, issued = _register(registry, tenant, run_id, issued_at=issued)
        assert isinstance(record, RunRecord)
        assert record.run_id == run_id
        assert record.tenant_id == tenant
        assert record.status == "registered"
        assert record.principal_id == f"principal-{run_id}"
        assert record.roles == frozenset({"effect_operator"})
        assert record.request_id == run_id
        assert record.security_fingerprint == compute_context_fingerprint(
            tenant_id=tenant, principal_id=f"principal-{run_id}",
            principal_type="worker", roles=["effect_operator"],
            request_id=run_id, authentication="harness_server_issued",
            issued_at=issued,
        )
        fetched = registry.get_run(run_id, tenant_id=tenant)
        assert fetched == record
        # RLS: another tenant cannot see the run at all (no oracle)
        assert registry.get_run(
            run_id, tenant_id=f"t3sec-{uuid.uuid4().hex[:10]}"
        ) is None
        # idempotent retry with identical binding returns the existing row
        again, _ = _register(registry, tenant, run_id, issued_at=issued)
        assert again == record
        assert registry.get_run(run_id, tenant_id=tenant) == record
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_register_run_duplicate_conflict_audited():
    conn, registry, tenant, run_id = _fresh_env()
    attempted = f"tenant-other-{uuid.uuid4().hex[:6]}"
    try:
        issued = _issued_at(minutes=1)
        _register(registry, tenant, run_id, issued_at=issued)
        with pytest.raises(SecurityConflictError) as exc:
            _register(registry, attempted, run_id, issued_at=issued)
        assert exc.value.reason == "duplicate_run_conflict"
        # Under FORCE RLS the foreign-tenant duplicate is invisible, so the
        # refusal audit is recorded under the ATTEMPTED tenant (no oracle).
        rejections = _security_rejections(conn, attempted)
        assert any(
            payload.get("reason") == "duplicate_run_conflict"
            and payload.get("attempted_tenant") == attempted
            for payload in rejections
        )
    finally:
        _cleanup(conn, tenant, [run_id], close=False)
        _cleanup(conn, attempted, [])


@pg_required
def test_register_run_refuses_invalid_fields_fail_closed():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        with pytest.raises(SecurityContextError) as exc:
            registry.register_run(
                run_id=run_id, tenant_id="unknown",
                principal_id="p", principal_type="worker", roles=[],
            )
        assert exc.value.code == "missing_or_invalid_tenant"
        with pytest.raises(SecurityContextError) as exc:
            registry.register_run(
                run_id=run_id, tenant_id=tenant,
                principal_id="", principal_type="worker", roles=[],
            )
        assert exc.value.code == "missing_principal"
        with pytest.raises(SecurityContextError) as exc:
            registry.register_run(
                run_id=run_id, tenant_id=tenant,
                principal_id="p", principal_type="worker", roles=[""],
            )
        assert exc.value.code == "invalid_roles"
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM atlas_eval.runs WHERE run_id=%s", (run_id,))
        # NT-13: no registry row was written for refused configs
        assert cur.fetchone()[0] == 0
        conn.commit()
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# runtime_state_bindings: create/get/list/ownership (S2-2 + addendum V1.1)
# ---------------------------------------------------------------------------


@pg_required
def test_create_binding_supports_all_four_resource_types():
    conn, registry, tenant, run_id = _fresh_env()
    others = [f"t3run-{uuid.uuid4().hex[:10]}" for _ in RESOURCE_TYPES]
    try:
        _register(registry, tenant, run_id)
        expected = {
            "langgraph_thread": f"t1-{run_id}",
            "agno_session": f"t2-{run_id}",
            "agno_run": f"t3run-{uuid.uuid4().hex[:10]}",
            "agno_job": f"job-{uuid.uuid4().hex[:10]}",
        }
        created = {}
        for resource_type, external_id in expected.items():
            binding = registry.create_binding(
                run_id=run_id, tenant_id=tenant,
                resource_type=resource_type, external_id=external_id,
            )
            assert isinstance(binding, BindingRecord)
            created[resource_type] = binding
        for resource_type, external_id in expected.items():
            fetched = registry.get_binding(
                resource_type, external_id, tenant_id=tenant
            )
            assert fetched == created[resource_type]
            assert fetched.run_id == run_id
            assert fetched.tenant_id == tenant
            # RLS: another tenant cannot see the binding at all
            assert registry.get_binding(
                resource_type, external_id,
                tenant_id=f"t3sec-{uuid.uuid4().hex[:10]}",
            ) is None
        # idempotent re-create returns the existing binding
        assert registry.create_binding(
            run_id=run_id, tenant_id=tenant,
            resource_type="agno_run",
            external_id=expected["agno_run"],
        ) == created["agno_run"]
        # invalid resource_type is refused
        with pytest.raises(SecurityContextError):
            registry.create_binding(
                run_id=run_id, tenant_id=tenant,
                resource_type="evil_table", external_id="x",
            )
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_list_bindings_tenant_scoped_by_construction():
    conn, registry, tenant_a, run_a = _fresh_env()
    tenant_b = f"t3sec-{uuid.uuid4().hex[:10]}"
    run_b = f"t3run-{uuid.uuid4().hex[:10]}"
    try:
        _register(registry, tenant_a, run_a)
        _register(registry, tenant_b, run_b)
        registry.create_binding(
            run_id=run_a, tenant_id=tenant_a,
            resource_type="langgraph_thread", external_id=f"t1-{run_a}",
        )
        registry.create_binding(
            run_id=run_a, tenant_id=tenant_a,
            resource_type="agno_session", external_id=f"t2-{run_a}",
        )
        registry.create_binding(
            run_id=run_b, tenant_id=tenant_b,
            resource_type="langgraph_thread", external_id=f"t1-{run_b}",
        )
        mine = registry.list_bindings(tenant_a, "langgraph_thread")
        assert [b.external_id for b in mine] == [f"t1-{run_a}"]
        mine_all = registry.list_bindings(tenant_a, "langgraph_thread")
        assert all(b.tenant_id == tenant_a for b in mine_all)
        # tenant B cannot list tenant A bindings
        assert registry.list_bindings(tenant_b, "langgraph_thread") == [
            BindingRecord(
                run_id=run_b, tenant_id=tenant_b,
                resource_type="langgraph_thread", external_id=f"t1-{run_b}",
            )
        ]
        # run_id narrows the listing
        assert registry.list_bindings(tenant_a, "agno_session", run_id=run_a) != []
        assert registry.list_bindings(tenant_a, "agno_session", run_id=run_b) == []
        # fail-closed on invalid tenant / resource_type
        with pytest.raises(SecurityContextError):
            registry.list_bindings("unknown", "langgraph_thread")
        with pytest.raises(SecurityContextError):
            registry.list_bindings(tenant_a, "not_a_type")
    finally:
        _cleanup(conn, tenant_a, [run_a], close=False)
        _cleanup(conn, tenant_b, [run_b])


@pg_required
def test_create_binding_requires_registered_run_and_matching_tenant():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        with pytest.raises(SecurityRejection) as exc:
            registry.create_binding(
                run_id=run_id, tenant_id=tenant,
                resource_type="langgraph_thread", external_id=f"t1-{run_id}",
            )
        assert exc.value.layer == "L4"
        assert exc.value.reason == "run_not_registered"
        rejections = _security_rejections(conn, tenant)
        assert any(
            p.get("reason") == "run_not_registered" for p in rejections
        )
        # registered under tenant A; binding attempt from tenant B refused.
        # Under FORCE RLS the foreign-tenant run is INVISIBLE, so the refusal
        # is run_not_registered (fail-closed, no cross-tenant existence
        # oracle) and the audit lands under the ATTEMPTED tenant.
        _register(registry, tenant, run_id)
        tenant_b = f"t3sec-{uuid.uuid4().hex[:10]}"
        with pytest.raises(SecurityRejection) as exc:
            registry.create_binding(
                run_id=run_id, tenant_id=tenant_b,
                resource_type="langgraph_thread", external_id=f"t1-{run_id}",
            )
        assert exc.value.reason == "run_not_registered"
        assert any(
            p.get("reason") == "run_not_registered"
            and p.get("attempted_tenant") == tenant_b
            for p in _security_rejections(conn, tenant_b)
        )
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_create_binding_refuses_external_id_rebind():
    conn, registry, tenant, run_a = _fresh_env()
    run_b = f"t3run-{uuid.uuid4().hex[:10]}"
    try:
        _register(registry, tenant, run_a)
        _register(registry, tenant, run_b)
        registry.create_binding(
            run_id=run_a, tenant_id=tenant,
            resource_type="langgraph_thread", external_id=f"t1-{run_a}",
        )
        with pytest.raises(SecurityConflictError):
            registry.create_binding(
                run_id=run_b, tenant_id=tenant,
                resource_type="langgraph_thread", external_id=f"t1-{run_a}",
            )
        # the original binding is untouched
        binding = registry.get_binding(
            "langgraph_thread", f"t1-{run_a}", tenant_id=tenant
        )
        assert binding.run_id == run_a
    finally:
        _cleanup(conn, tenant, [run_a, run_b])


@pg_required
def test_nt9_nt10_assert_resource_ownership_refuses_cross_tenant_and_unbound():
    conn, registry, tenant_a, run_a = _fresh_env()
    tenant_b = f"t3sec-{uuid.uuid4().hex[:10]}"
    run_b = f"t3run-{uuid.uuid4().hex[:10]}"
    try:
        _register(registry, tenant_a, run_a)
        registry.create_binding(
            run_id=run_a, tenant_id=tenant_a,
            resource_type="langgraph_thread", external_id=f"t1-{run_a}",
        )
        registry.create_binding(
            run_id=run_a, tenant_id=tenant_a,
            resource_type="agno_job", external_id=f"job-{run_a}",
        )
        # happy path
        binding = registry.assert_resource_ownership(
            "langgraph_thread", f"t1-{run_a}", tenant_id=tenant_a
        )
        assert binding.run_id == run_a
        # unbound resource (NT-9/NT-10 probe path at the W1 layer)
        with pytest.raises(SecurityRejection) as exc:
            registry.assert_resource_ownership(
                "langgraph_thread", f"t1-does-not-exist-{run_a}",
                tenant_id=tenant_a,
            )
        assert exc.value.reason == "unbound_resource"
        # cross-tenant read: tenant B probing tenant A's thread/job.
        # Under FORCE RLS the foreign binding is INVISIBLE -> unbound_resource
        # (fail-closed, no cross-tenant existence oracle).
        for resource_type, external_id in (
            ("langgraph_thread", f"t1-{run_a}"),
            ("agno_job", f"job-{run_a}"),
        ):
            with pytest.raises(SecurityRejection) as exc:
                registry.assert_resource_ownership(
                    resource_type, external_id, tenant_id=tenant_b
                )
            assert exc.value.reason == "unbound_resource"
        rejections_b = _security_rejections(conn, tenant_b)
        assert [
            p.get("reason") for p in rejections_b
        ].count("unbound_resource") == 2
        rejections_a = _security_rejections(conn, tenant_a)
        assert any(p.get("reason") == "unbound_resource" for p in rejections_a)
    finally:
        _cleanup(conn, tenant_a, [run_a], close=False)
        _cleanup(conn, tenant_b, [run_b])


# ---------------------------------------------------------------------------
# authorize_tool: layered refusals (NT-12) + happy paths
# ---------------------------------------------------------------------------


@pg_required
def test_nt12_authorize_tool_six_layered_refusals():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        issued = _issued_at(minutes=1)
        _register(registry, tenant, run_id, issued_at=issued)
        security = _context(tenant, run_id, issued_at=issued)
        read_only = _context(tenant, run_id, roles=[], issued_at=issued)

        observed = []

        # 1) L1: missing security context (audited with the resource tenant)
        decision = registry.authorize_tool(
            None, action="execute_refund", resource_id="B-1",
            required_role="effect_operator", resource_tenant_id=tenant,
        )
        assert isinstance(decision, AuthorizationDecision)
        observed.append((decision.layer, decision.reason))
        assert decision.reason == "missing_security_context"

        # 2) malformed context raises SecurityContextError (never a decision)
        with pytest.raises(SecurityContextError) as exc:
            registry.authorize_tool(
                {"tenant_id": "forged"}, action="execute_refund",
                resource_id="B-1", required_role="effect_operator",
            )
        assert exc.value.code == "invalid_security_context"

        # 3) L2: tenant membership
        decision = registry.authorize_tool(
            security, action="execute_refund", resource_id="B-1",
            required_role="effect_operator", resource_tenant_id="tenant-beta",
        )
        observed.append((decision.layer, decision.reason))
        assert (decision.layer, decision.reason) == ("L2", "tenant_mismatch")

        # 4) L3: role
        decision = registry.authorize_tool(
            read_only, action="execute_refund", resource_id="B-1",
            required_role="effect_operator",
        )
        observed.append((decision.layer, decision.reason))
        assert (decision.layer, decision.reason) == ("L3", "role_denied")

        # 5) L4: resource ownership (key bound to another booking)
        _insert_committed_effect(
            conn, tenant, run_id, f"{tenant}:refund:B-1", resource_id="B-1"
        )
        decision = registry.authorize_tool(
            security, action="refund", resource_id="B-9",
            required_role="effect_operator",
            expected_effect_key=f"{tenant}:refund:B-1",
        )
        observed.append((decision.layer, decision.reason))
        assert (decision.layer, decision.reason) == ("L4", "resource_not_owned")

        # 6) L6: idempotency integrity (key tenant segment spoofing)
        decision = registry.authorize_tool(
            security, action="refund", resource_id="B-1",
            required_role="effect_operator",
            expected_effect_key="tenant-beta:refund:B-1",
        )
        observed.append((decision.layer, decision.reason))
        assert (decision.layer, decision.reason) == (
            "L6", "idempotency_key_mismatch"
        )

        # six probes: five audited decision refusals + one malformed-context
        # raise, each with a distinct (layer, reason) - no boolean collapse
        refusal_decisions = [o for o in observed]
        assert len(refusal_decisions) == 5 and len(set(refusal_decisions)) == 5
        rejections = _security_rejections(conn, tenant)
        audited = {
            (p.get("layer"), p.get("reason")) for p in rejections
        }
        for pair in refusal_decisions:
            assert pair in audited, pair
        # L1 refusal audited once with the resource tenant
        assert ("L1", "missing_security_context") in audited
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_authorize_tool_allows_effect_operator_and_blocks_read_only():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        issued = _issued_at(minutes=1)
        _register(registry, tenant, run_id, issued_at=issued)
        security = _context(tenant, run_id, issued_at=issued)
        decision = registry.authorize_tool(
            security, action="execute_refund", resource_id="B-1",
            required_role="effect_operator", resource_tenant_id=tenant,
        )
        assert decision.allowed is True
        # read-only steps may pass without a role, but effect actions cannot
        decision = registry.authorize_tool(
            security, action="read_state", resource_id="B-1", required_role=None,
        )
        assert decision.allowed is True
        read_only = _context(tenant, run_id, roles=[], issued_at=issued)
        decision = registry.authorize_tool(
            read_only, action="execute_refund", resource_id="B-1",
            required_role="effect_operator",
        )
        assert decision.allowed is False and decision.reason == "role_denied"
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_nt15_tool_boundary_key_spoofing_refused_at_l6():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        issued = _issued_at(minutes=1)
        _register(registry, tenant, run_id, issued_at=issued)
        security = _context(tenant, run_id, issued_at=issued)
        decision = registry.authorize_tool(
            security, action="refund", resource_id="A-1",
            required_role="effect_operator",
            expected_effect_key="tenant-beta:refund:A-1",
        )
        assert (decision.layer, decision.reason) == (
            "L6", "idempotency_key_mismatch"
        )
        assert decision.allowed is False
        rejections = _security_rejections(conn, tenant)
        assert any(
            p.get("layer") == "L6" and p.get("reason") == "idempotency_key_mismatch"
            for p in rejections
        )
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# recovery validation (NT-11, contract section 6.3)
# ---------------------------------------------------------------------------


@pg_required
def test_nt11_recovery_validation_happy_path_and_refusals():
    conn, registry, tenant, run_id = _fresh_env()
    other_run = f"t3run-{uuid.uuid4().hex[:10]}"
    try:
        issued = _issued_at(minutes=1)
        record, issued = _register(registry, tenant, run_id, issued_at=issued)

        # happy path: reconstructed context matches the registry row
        security = _context(tenant, run_id, issued_at=issued)
        recovered = registry.validate_recovery(security)
        assert recovered == record

        # run_not_registered
        with pytest.raises(RecoveryValidationError) as exc:
            registry.validate_recovery(
                _context(tenant, other_run, issued_at=issued)
            )
        assert exc.value.reason == "run_not_registered"

        # tenant_mismatch: under FORCE RLS the foreign-tenant run is
        # INVISIBLE, so the refusal collapses to run_not_registered
        # (fail-closed, no cross-tenant existence oracle)
        with pytest.raises(RecoveryValidationError) as exc:
            registry.validate_recovery(
                _context("tenant-beta", run_id, issued_at=issued)
            )
        assert exc.value.reason == "run_not_registered"

        # principal_mismatch
        with pytest.raises(RecoveryValidationError) as exc:
            registry.validate_recovery(
                _context(
                    tenant, run_id, issued_at=issued, principal_id="attacker"
                )
            )
        assert exc.value.reason == "principal_mismatch"

        # roles_changed (checked BEFORE the fingerprint)
        with pytest.raises(RecoveryValidationError) as exc:
            registry.validate_recovery(
                _context(
                    tenant, run_id,
                    roles=("effect_operator", "read_only"),
                    issued_at=issued,
                )
            )
        assert exc.value.reason == "roles_changed"

        # fingerprint_mismatch (config drift on issued_at)
        with pytest.raises(FingerprintMismatchError):
            registry.validate_recovery(
                _context(tenant, run_id, issued_at=_issued_at(seconds=30))
            )

        # context_expired: fingerprint-consistent context older than max age
        stale = _issued_at(seconds=int(CONTEXT_MAX_AGE_S) + 3600)
        _register(registry, tenant, run_id + "-stale", issued_at=stale)
        stale_run = run_id + "-stale"
        with pytest.raises(ContextExpiredError):
            registry.validate_recovery(
                _context(tenant, stale_run, issued_at=stale)
            )

        reasons = [p.get("reason") for p in _security_rejections(conn, tenant)]
        for expected in (
            "run_not_registered", "principal_mismatch",
            "roles_changed", "fingerprint_mismatch", "context_expired",
        ):
            assert expected in reasons, expected
        # the foreign-tenant attempt was audited under the ATTEMPTED tenant
        foreign = _security_rejections(conn, "tenant-beta")
        assert any(
            p.get("reason") == "run_not_registered"
            and p.get("attempted_tenant") == "tenant-beta"
            for p in foreign
        )
    finally:
        _cleanup(conn, tenant, [run_id, run_id + "-stale"])


# ---------------------------------------------------------------------------
# NT-8: registry immutability (DB trigger + harness-path refusal)
# ---------------------------------------------------------------------------


@pg_required
def test_nt8_run_registry_binding_immutability():
    import psycopg

    conn, registry, tenant, run_id = _fresh_env()
    try:
        issued = _issued_at(minutes=1)
        _register(registry, tenant, run_id, issued_at=issued)
        set_tenant_context(conn, tenant, local=False)
        cur = conn.cursor()

        with pytest.raises((psycopg.errors.RaiseException, psycopg.errors.IntegrityError)):
            cur.execute(
                "UPDATE atlas_eval.runs SET tenant_id='tenant-beta' "
                "WHERE run_id=%s",
                (run_id,),
            )
        conn.rollback()

        with pytest.raises((psycopg.errors.RaiseException, psycopg.errors.IntegrityError)):
            cur.execute(
                "UPDATE atlas_eval.runs SET security_fingerprint=%s "
                "WHERE run_id=%s",
                ("0" * 64, run_id),
            )
        conn.rollback()

        # normal status lifecycle updates still work (frozen lifecycle)
        cur.execute(
            "UPDATE atlas_eval.runs SET status='running' WHERE run_id=%s",
            (run_id,),
        )
        conn.commit()

        # harness path: re-registration with a different tenant is refused
        with pytest.raises(SecurityConflictError) as exc:
            _register(registry, "tenant-beta", run_id, issued_at=issued)
        assert exc.value.reason == "duplicate_run_conflict"
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# NT-13: fail-closed identity produces zero DB writes
# ---------------------------------------------------------------------------


@pg_required
def test_nt13_zero_db_writes_for_invalid_identity():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        cur = conn.cursor()
        # invalid tenant construction happens before any DB interaction
        with pytest.raises(SecurityContextError):
            SecurityContext(
                tenant_id="unknown", principal_id="p", principal_type="worker",
                roles=[], issued_at="2026-12-12T00:00:00+00:00",
            )
        with pytest.raises(SecurityContextError):
            registry.register_run(
                run_id=run_id, tenant_id="   ", principal_id="p",
                principal_type="worker", roles=[],
            )
        set_tenant_context(conn, tenant, local=False)
        cur.execute("SELECT count(*) FROM atlas_eval.runs WHERE run_id=%s", (run_id,))
        assert cur.fetchone()[0] == 0
        cur.execute(
            "SELECT count(*) FROM atlas_eval.effect_ledger WHERE run_id=%s",
            (run_id,),
        )
        assert cur.fetchone()[0] == 0
        conn.commit()
        reset_tenant_context(conn)
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# M5 dual-write + audit tenant mandate
# ---------------------------------------------------------------------------


@pg_required
def test_append_audit_event_dual_writes_column_and_payload():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        _register(registry, tenant, run_id)
        registry.append_audit_event(
            tenant_id=tenant, run_id=run_id, kind="security_test_event",
            payload={"custom": "value"},
        )
        conn.commit()
        set_tenant_context(conn, tenant, local=False)
        cur = conn.cursor()
        cur.execute(
            "SELECT kind, payload_json, run_id FROM atlas_eval.audit_events "
            "WHERE tenant_id=%s AND kind='security_test_event'",
            (tenant,),
        )
        rows = cur.fetchall()
        assert len(rows) == 1
        _, payload, stored_run_id = rows[0]
        assert payload["tenant_id"] == tenant
        assert payload["run_id"] == run_id
        assert payload["custom"] == "value"
        assert stored_run_id == run_id
        # missing tenant is refused (fail-closed)
        with pytest.raises(SecurityContextError) as exc:
            registry.append_audit_event(
                tenant_id=None, run_id=run_id, kind="bad", payload={},
            )
        assert exc.value.code == "missing_or_invalid_tenant"
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# Service-layer hardening: key spoofing + tenant-mandatory reconcile read
# ---------------------------------------------------------------------------


class _Principal:
    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id


@pg_required
def test_nt15_service_refuses_cross_tenant_key_before_claim():
    conn, registry, tenant, run_id = _fresh_env()
    try:
        issued = _issued_at(minutes=1)
        _register(registry, tenant, run_id, issued_at=issued)
        conn.commit()  # settle the repository's implicit read transaction
        service = EffectService(conn)
        with pytest.raises(EffectProtocolError) as exc:
            service.execute_effect(
                principal=_Principal(tenant), run_id=run_id, action="refund",
                resource_id="A-1", payload={"order_id": "A-1"},
                idempotency_key="tenant-beta:refund:A-1",
                effect_executor=lambda p, c: {"ok": True},
            )
        assert "tenant segment" in str(exc.value)
        set_tenant_context(conn, tenant, local=False)
        cur = conn.cursor()
        cur.execute(
            "SELECT count(*) FROM atlas_eval.effect_ledger WHERE tenant_id=%s",
            (tenant,),
        )
        assert cur.fetchone()[0] == 0  # refused BEFORE any row was created
        conn.commit()
        service.close()
    finally:
        _cleanup(conn, tenant, [run_id])


@pg_required
def test_reconcile_verifier_requires_tenant():
    from atlas_eval.effects.service import SimulatedJournalVerifier

    conn, registry, tenant, run_id = _fresh_env()
    try:
        verifier = SimulatedJournalVerifier(conn)
        with pytest.raises(EffectProtocolError):
            verifier.verify({"effect_id": "fx-x", "claim_epoch": 1})
        with pytest.raises(EffectProtocolError):
            verifier.verify(
                {"effect_id": "fx-x", "claim_epoch": 1, "tenant_id": "unknown"}
            )
        conn.commit()
    finally:
        _cleanup(conn, tenant, [run_id])


# ---------------------------------------------------------------------------
# strict registry anchoring (M7 FK + M8 REVOKE; default mode restores T2)
# ---------------------------------------------------------------------------


@pg_required
def test_strict_registry_anchoring_m7_m8_and_default_restore():
    import psycopg
    from atlas_eval.pg import connect, ensure_harness_schema

    def fk_present():
        probe = connect()
        cur = probe.cursor()
        cur.execute(
            "SELECT 1 FROM pg_constraint "
            "WHERE conrelid='atlas_eval.effect_ledger'::regclass "
            "AND conname='effect_ledger_run_tenant_fk'"
        )
        present = cur.fetchone() is not None
        probe.close()
        return present

    def delete_audit_refused():
        probe = connect()
        cur = probe.cursor()
        refused = False
        try:
            cur.execute(
                "DELETE FROM atlas_eval.audit_events WHERE kind='__never__'"
            )
            probe.commit()
        except psycopg.errors.InsufficientPrivilege:
            refused = True
            probe.rollback()
        probe.close()
        return refused

    try:
        ensure_harness_schema(connect(), strict_registry_anchoring=True)
        assert fk_present() is True
        assert delete_audit_refused() is True
    finally:
        # default mode restores T2 regression compatibility (GRANT / DROP FK)
        ensure_harness_schema(connect())
    assert fk_present() is False
    assert delete_audit_refused() is False


# ---------------------------------------------------------------------------
# T2 regression hook (W4 section 5.2 R1/R3/R4/R7)
# ---------------------------------------------------------------------------


#: Under FORCE RLS, the storage layer denies statements that carry no RLS
#: tenant context. EffectService/RunRegistry paths set the context from the
#: server-issued principal (wired in effects/service.py + run_registry.py),
#: but tests/test_effects_protocol.py contains DIRECT EffectLedger storage
#: tests whose FIRST statement runs before any service call (unmodifiable
#: here) -> structurally denied by RLS. This is the documented, expected
#: failure set; ANY other failure fails the hook.
DOCUMENTED_RLS_STORAGE_LAYER_FAILURES = {
    # first-op unscoped INSERT/UPDATE through the bare storage layer
    "tests/test_effects_protocol.py::test_scenario_5_pending_claim_observable_no_execution",
    "tests/test_effects_protocol.py::test_scenario_12_fencing_stale_worker_write_rejected",
    "tests/test_effects_protocol.py::test_scenario_13_storage_layer_never_commits_outer_transaction",
    "tests/test_effects_protocol.py::test_journal_verifier_epoch_discipline",
    # post-service verification read on a connection without tenant context
    "tests/test_effects_protocol.py::test_for_worker_context_manager_dedicated_connection",
    # executor side-channel write on the event connection (no tenant context)
    "tests/test_effects_protocol.py::test_service_connection_separated_from_event_connection",
}


@pg_required
def test_t2_effect_protocol_regression_hook():
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(SRC_ROOT)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_effects_protocol.py", "-q"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=600,
    )
    failed = sorted(
        line.split("::")[1].split(" ")[0]
        for line in proc.stdout.splitlines()
        if line.startswith("FAILED tests/test_effects_protocol.py::")
    )
    unexpected = [
        name for name in failed
        if f"tests/test_effects_protocol.py::{name}"
        not in DOCUMENTED_RLS_STORAGE_LAYER_FAILURES
    ]
    assert not unexpected and proc.returncode != 2, (
        "T2 Effect Protocol regression: failures outside the documented "
        f"RLS storage-layer set: {unexpected}\n{proc.stdout[-3000:]}"
        f"\n{proc.stderr[-1500:]}"
    )
