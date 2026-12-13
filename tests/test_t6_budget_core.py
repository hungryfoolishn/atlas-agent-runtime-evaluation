"""T6 Budget Core tests (Phase 1 W1).

Covers the frozen core controls from docs/t6/T6_BUDGET_TEST_MATRIX.md that
belong to the W1 BudgetService surface: policy/state creation, atomic
reservation (run + tenant scoping), idempotent usage, audit coupling,
UNKNOWN reconciliation, recovery/retry rebinding and fail-closed denials.

All state-machine/concurrency decisions are made ONLY on real PostgreSQL
evidence (ATLAS_EVAL_PG_DSN); the suite skips with an explicit reason when
the local test database is unreachable - a skip is NOT a pass.
"""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from atlas_eval.budget import (
    BudgetContext,
    BudgetError,
    BudgetExhausted,
    BudgetPolicy,
    BudgetService,
    default_core_policies,
    make_reservation_key,
)
from atlas_eval.pg import (
    HARNESS_SCHEMA,
    connect,
    ensure_harness_schema,
)

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")

POLICY_ID = "t6-w1-tests"


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        connect().close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _pg_available(),
    reason=(
        "ATLAS_EVAL_PG_DSN not reachable: T6 budget core tests need real "
        "PostgreSQL"
    ),
)


def _new_tenant() -> str:
    return f"t6test-{uuid.uuid4().hex[:10]}"


def _new_run() -> str:
    return f"t6run-{uuid.uuid4().hex[:10]}"


def _new_version() -> str:
    return f"v-{uuid.uuid4().hex[:10]}"


def _register_run(conn, tenant_id: str, run_id: str) -> None:
    with conn.transaction():
        conn.execute(
            "SELECT set_config('atlas_eval.tenant_id', %s, true)", (tenant_id,)
        )
        conn.execute(
            f"INSERT INTO {HARNESS_SCHEMA}.runs"
            f"(run_id, tenant_id, candidate, status) "
            f"VALUES (%s, %s, 'langgraph', 'running')",
            (run_id, tenant_id),
        )


class Env:
    """Fresh tenant/run/policy/context bundle for one test.

    ``run_limits`` / ``tenant_limits`` keys are a dimension string or a
    ``(dimension, tool_id)`` tuple (for ``per_tool_call`` policies).
    """

    def __init__(self, conn, run_limits: dict, tenant_limits: dict) -> None:
        self.conn = conn
        self.tenant = _new_tenant()
        self.run = _new_run()
        self.version = _new_version()
        self.svc = BudgetService(conn)
        policies: list[BudgetPolicy] = []
        for key, limit in run_limits.items():
            dimension, tool = key if isinstance(key, tuple) else (key, None)
            policies.append(self._policy(dimension, "run", limit, tool=tool))
        for key, limit in tenant_limits.items():
            dimension, tool = key if isinstance(key, tuple) else (key, None)
            policies.append(self._policy(dimension, "tenant", limit, tool=tool))
        self.svc.ensure_policies(policies)
        _register_run(conn, self.tenant, self.run)
        self.ctx: BudgetContext = self.svc.create_budget_context(
            tenant_id=self.tenant,
            run_id=self.run,
            policy_id=POLICY_ID,
            policy_version=self.version,
            principal_id="controller",
        )

    def _policy(self, dimension, scope, limit, *, tool=None) -> BudgetPolicy:
        return BudgetPolicy(
            policy_id=POLICY_ID,
            policy_version=self.version,
            dimension=dimension,
            scope=scope,
            unit=dimension,
            limit_value=Decimal(limit),
            estimate_kind="fixed",
            estimate_value=Decimal(1),
            tool_id=tool,
            token=object(),
        )

    def reserve(self, dimension, op, key, *, owner="owner", estimated=None,
                tool_id=None, price_version=None, parent=None,
                owner_ttl_seconds=None):
        return self.svc.reserve(
            self.ctx,
            dimension=dimension,
            operation_id=op,
            idempotency_key=key,
            owner_token=owner,
            principal_id="worker",
            tool_id=tool_id,
            parent_operation_id=parent,
            estimated_amount=estimated,
            price_version=price_version,
            owner_ttl_seconds=owner_ttl_seconds,
        )

    def audit_count(self, kind: str, reason: str | None = None) -> int:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            if reason is None:
                cur.execute(
                    f"SELECT count(*) FROM {HARNESS_SCHEMA}.audit_events "
                    f"WHERE tenant_id = %s AND kind = %s",
                    (self.tenant, kind),
                )
            else:
                cur.execute(
                    f"SELECT count(*) FROM {HARNESS_SCHEMA}.audit_events "
                    f"WHERE tenant_id = %s AND kind = %s "
                    f"AND payload_json->>'reason' = %s",
                    (self.tenant, kind, reason),
                )
            return int(cur.fetchone()[0])

    def reservation_count(self, dimension: str | None = None) -> int:
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (self.tenant,),
            )
            cur = self.conn.cursor()
            if dimension is None:
                cur.execute(
                    f"SELECT count(*) FROM {HARNESS_SCHEMA}.budget_reservations "
                    f"WHERE tenant_id = %s AND run_id = %s",
                    (self.tenant, self.run),
                )
            else:
                cur.execute(
                    f"SELECT count(*) FROM {HARNESS_SCHEMA}.budget_reservations "
                    f"WHERE tenant_id = %s AND run_id = %s AND dimension = %s",
                    (self.tenant, self.run, dimension),
                )
            return int(cur.fetchone()[0])

    def state(self, dimension: str, scope: str = "run"):
        states = self.svc.get_budget_states(
            tenant_id=self.tenant,
            run_id=self.run,
            policy_id=POLICY_ID,
            policy_version=self.version,
        )
        matches = [
            s for s in states
            if s.dimension == dimension and s.scope_type == scope
        ]
        assert matches, f"missing {scope} state for {dimension}"
        return matches[0]


@pytest.fixture(scope="module")
def _schema():
    conn = connect()
    ensure_harness_schema(conn)
    conn.close()


@pytest.fixture()
def conn(_schema):
    c = connect()
    yield c
    if c.info.transaction_status != 0:
        c.rollback()
    c.close()


@pytest.fixture()
def env(conn):
    return Env(
        conn,
        run_limits={"token": 10, "model_call": 5, "tool_call": 5},
        tenant_limits={"token": 100, "model_call": 50, "tool_call": 50},
    )
from atlas_eval.budget import _SERVER_TOKEN  # noqa: E402  (private ctor token)


def _fix_env_tokens():
    pass


# monkeypatch Env._policy to use the server token (module-level fix)
_orig_policy = Env._policy


def _policy_with_token(self, dimension, scope, limit, *, tool=None):
    policy = BudgetPolicy(
        policy_id=POLICY_ID,
        policy_version=self.version,
        dimension=dimension,
        scope=scope,
        unit=dimension,
        limit_value=Decimal(limit),
        estimate_kind="fixed",
        estimate_value=Decimal(1),
        tool_id=tool,
        token=_SERVER_TOKEN,
    )
    return policy


Env._policy = _policy_with_token


# ---------------------------------------------------------------------------
# schema probes (T6-R19)
# ---------------------------------------------------------------------------


def test_budget_tables_are_force_rls(conn):
    cur = conn.cursor()
    cur.execute(
        """
        SELECT relname, relrowsecurity, relforcerowsecurity
        FROM pg_class
        WHERE oid IN (
            to_regclass('atlas_eval.budget_state'),
            to_regclass('atlas_eval.budget_reservations'),
            to_regclass('atlas_eval.budget_usage_records'))
        """
    )
    rows = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
    assert set(rows) == {
        "budget_state", "budget_reservations", "budget_usage_records"
    }
    for enabled, forced in rows.values():
        assert enabled is True and forced is True


def test_policies_are_immutable_catalog(conn, env):
    cur = conn.cursor()
    cur.execute(
        f"SELECT count(*) FROM {HARNESS_SCHEMA}.budget_policies "
        f"WHERE policy_id = %s",
        (POLICY_ID,),
    )
    assert int(cur.fetchone()[0]) > 0
    with pytest.raises(Exception) as excinfo:
        cur.execute(
            f"UPDATE {HARNESS_SCHEMA}.budget_policies "
            f"SET limit_value = 999999 WHERE policy_id = %s",
            (POLICY_ID,),
        )
    conn.rollback()
    assert "immutable" in str(excinfo.value)


def test_terminal_insert_and_illegal_transition_rejected(conn, env):
    res = env.reserve("model_call", "op-terminal", "k-terminal", estimated=1)
    cur = conn.cursor()
    conn.execute(
        "SELECT set_config('atlas_eval.tenant_id', %s, true)", (env.tenant,)
    )
    with pytest.raises(Exception) as excinfo:
        cur.execute(
            f"""
            INSERT INTO {HARNESS_SCHEMA}.budget_reservations(
                reservation_id, budget_id, tenant_budget_id, tenant_id,
                run_id, operation_id, idempotency_key, dimension,
                estimated_amount, status, owner_token, claim_epoch,
                owner_expires_at, policy_id, policy_version)
            VALUES ('br-bad-terminal', %s, %s, %s, %s, 'op', 'k-bad',
                    'model_call', 1, 'COMMITTED', 'tok', 1, now(), %s, %s)
            """,
            (
                res.budget_id, res.tenant_budget_id, env.tenant, env.run,
                res.policy_id, res.policy_version,
            ),
        )
    conn.rollback()
    assert "RESERVED" in str(excinfo.value)
    # COMMITTED -> RELEASED refund is forbidden by the state machine trigger.
    committed = env.svc.settle(
        res, measurement_source="executor_report", actual_amount=1
    )
    assert committed.status == "COMMITTED"
    with pytest.raises(Exception) as excinfo2:
        with conn.transaction():
            conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (env.tenant,),
            )
            cur.execute(
                f"""
                UPDATE {HARNESS_SCHEMA}.budget_reservations
                SET status = 'RELEASED',
                    measurement_source = 'owner_release',
                    settled_at = now()
                WHERE reservation_id = %s AND status = 'COMMITTED'
                """,
                (res.reservation_id,),
            )
    conn.rollback()
    assert "terminal" in str(excinfo2.value)


def test_unknown_tenant_is_rejected(conn):
    # The service rejects the 'unknown' tenant before any SQL runs...
    from atlas_eval.security_context import SecurityContextError

    with pytest.raises(SecurityContextError):
        BudgetService(conn).create_budget_context(
            tenant_id="unknown", run_id=_new_run(),
            policy_id=POLICY_ID, policy_version=_new_version(),
            principal_id="controller",
        )
    # ...and the database layer refuses 'unknown' tenant rows outright.
    cur = conn.cursor()
    with pytest.raises(Exception) as excinfo:
        with conn.transaction():
            # RLS context 'unknown' would admit the row predicate-wise; the
            # database CHECK constraint is the hard refusal.
            conn.execute(
                "SELECT set_config('atlas_eval.tenant_id', 'unknown', true)"
            )
            cur.execute(
                f"""
                INSERT INTO {HARNESS_SCHEMA}.budget_state(
                    budget_id, tenant_id, scope_type, dimension, policy_id,
                    policy_version, limit_value)
                VALUES ('bt-bad-unknown', 'unknown', 'tenant', 'token',
                        'p', 'v', 1)
                """
            )
    conn.rollback()
    assert "unknown" in str(excinfo.value)


# ---------------------------------------------------------------------------
# lifecycle: policy/state creation, reservation, settlement, release
# ---------------------------------------------------------------------------


def test_context_creation_is_idempotent_and_tenant_scoped(env):
    ctx = env.svc.create_budget_context(
        tenant_id=env.tenant,
        run_id=env.run,
        policy_id=POLICY_ID,
        policy_version=env.version,
        principal_id="controller",
    )
    assert ctx.budget_id == env.ctx.budget_id
    assert ctx.run_states[("token", None)].budget_id == (
        env.ctx.run_states[("token", None)].budget_id
    )
    tenant_row = env.state("token", scope="tenant")
    run_row = env.state("token", scope="run")
    assert tenant_row.run_id is None
    assert run_row.run_id == env.run
    assert tenant_row.limit_value == Decimal(100)
    assert run_row.limit_value == Decimal(10)
    # Recovery re-resolution returns the same server-issued context.
    recovered = env.svc.resolve_budget_context(
        tenant_id=env.tenant,
        run_id=env.run,
        policy_id=POLICY_ID,
        policy_version=env.version,
    )
    assert recovered.run_states[("token", None)].budget_id == (
        ctx.run_states[("token", None)].budget_id
    )
    assert recovered.tenant_states[("token", None)].budget_id == (
        ctx.tenant_states[("token", None)].budget_id
    )


def test_reserve_settle_release_and_ledger_accounting(env):
    res = env.reserve("model_call", "op-1", "step-1", estimated=2)
    assert res.status == "RESERVED"
    assert res.claim_epoch == 1
    assert res.owner_expires_at is not None
    run_row = env.state("model_call", scope="run")
    assert run_row.reserved_amount == Decimal(2)
    tenant_row = env.state("model_call", scope="tenant")
    assert tenant_row.reserved_amount == Decimal(2)
    # Idempotent reserve returns the SAME reservation (no second hold).
    replay = env.reserve("model_call", "op-1", "step-1", estimated=2)
    assert replay.reservation_id == res.reservation_id
    assert env.state("model_call", scope="run").reserved_amount == Decimal(2)
    # Fenced settlement converts the hold into consumption.
    settlement = env.svc.settle(
        res, measurement_source="provider_report", actual_amount=3,
        detail={"prompt_tokens": 2, "completion_tokens": 1},
    )
    assert settlement.outcome == "committed"
    assert settlement.settled_amount == Decimal(3)
    assert settlement.status == "COMMITTED"
    run_row = env.state("model_call", scope="run")
    assert run_row.committed_amount == Decimal(3)
    assert run_row.released_amount == Decimal(2)  # settled hold converted
    assert run_row.reserved_amount == Decimal(2)  # no new live holds
    assert run_row.used_amount == Decimal(3)
    assert env.audit_count("budget_reserved") >= 1
    assert env.audit_count("budget_settled") >= 1
    # Idempotent settle returns the original result.
    replayed = env.svc.settle(
        res, measurement_source="provider_report", actual_amount=3
    )
    assert replayed.reservation_id == res.reservation_id
    assert replayed.outcome == "committed"
    # Release path: hold refunded, no consumption recorded.
    rel_res = env.reserve("tool_call", "op-2", "tool-1", estimated=1)
    released = env.svc.release(rel_res, reason="refused_before_dispatch")
    assert released.outcome == "released"
    assert released.status == "RELEASED"
    tool_run = env.state("tool_call", scope="run")
    assert tool_run.committed_amount == Decimal(0)
    assert tool_run.used_amount == Decimal(0)
    assert env.audit_count("budget_released") >= 1


def test_budget_exhaustion_is_fail_closed_and_audited(env):
    res = env.reserve("token", "op-1", "tok-1", estimated=10)
    env.svc.settle(res, measurement_source="executor_report", actual_amount=10)
    with pytest.raises(BudgetExhausted) as excinfo:
        env.reserve("token", "op-2", "tok-2", estimated=1)
    assert excinfo.value.code == "TOKEN_BUDGET_EXHAUSTED"
    assert excinfo.value.dimension == "token"
    # The denial is audited and created no reservation row.
    assert env.audit_count("budget_denied", "TOKEN_BUDGET_EXHAUSTED") >= 1
    assert env.reservation_count("token") == 1
    # Denial does not create any effect row.
    cur = conn_cursor(env)
    cur.execute(
        f"SELECT count(*) FROM {HARNESS_SCHEMA}.effect_ledger "
        f"WHERE tenant_id = %s AND operation_id = 'op-2'",
        (env.tenant,),
    )
    assert int(cur.fetchone()[0]) == 0


def conn_cursor(env):
    return env.conn.cursor()


def test_time_budget_deadline_denies_new_reservations(conn):
    env = Env(
        conn,
        run_limits={"time": 0, "token": 100},
        tenant_limits={"time": 0, "token": 100},
    )
    with pytest.raises(BudgetExhausted) as excinfo:
        env.reserve("token", "op-1", "tok-1", estimated=1)
    assert excinfo.value.code == "TIME_BUDGET_EXHAUSTED"
    assert env.audit_count("budget_denied", "TIME_BUDGET_EXHAUSTED") >= 1


def test_concurrency_budget_denies_beyond_live_leases(conn):
    env = Env(
        conn,
        run_limits={"concurrency": 2, "model_call": 10},
        tenant_limits={"concurrency": 10, "model_call": 10},
    )
    env.reserve("model_call", "op-1", "mc-1", estimated=1)
    env.reserve("model_call", "op-2", "mc-2", estimated=1)
    with pytest.raises(BudgetExhausted) as excinfo:
        env.reserve("model_call", "op-3", "mc-3", estimated=1)
    assert excinfo.value.code == "CONCURRENCY_BUDGET_EXHAUSTED"
    assert env.reservation_count("model_call") == 2


def test_per_tool_call_requires_tool_id_and_scopes_per_tool(conn):
    tool = "execute_refund"
    env = Env(
        conn,
        run_limits={("per_tool_call", tool): 1, "tool_call": 10},
        tenant_limits={("per_tool_call", tool): 10, "tool_call": 10},
    )
    with pytest.raises(BudgetError):
        env.svc.reserve(
            env.ctx,
            dimension="per_tool_call",
            operation_id="op-1",
            idempotency_key="pt-1",
            owner_token="owner",
            principal_id="worker",
        )
    res = env.reserve("per_tool_call", "op-1", "pt-1", tool_id=tool,
                      estimated=1)
    assert res.tool_id == tool
    with pytest.raises(BudgetExhausted) as excinfo:
        env.reserve("per_tool_call", "op-2", "pt-2", tool_id=tool,
                    estimated=1)
    assert excinfo.value.code == "PER_TOOL_CALL_BUDGET_EXHAUSTED"
    # Unrelated generic tool_call budget still admits reservations.
    generic = env.reserve("tool_call", "op-3", "tc-1", estimated=1)
    assert generic.status == "RESERVED"
# ---------------------------------------------------------------------------
# atomic concurrent reservation (T6-G / T6-R08)
# ---------------------------------------------------------------------------


def test_atomic_concurrent_reservation_never_overruns(conn):
    run_limits = {"token": 4}
    tenant_limits = {"token": 100}
    tenant = _new_tenant()
    run = _new_run()
    version = _new_version()
    boot = connect()
    boot_svc = BudgetService(boot)
    boot_svc.ensure_policies([
        BudgetPolicy(
            policy_id=POLICY_ID, policy_version=version, dimension="token",
            scope="run", unit="token", limit_value=Decimal(4),
            estimate_kind="fixed", estimate_value=Decimal(1),
            token=_SERVER_TOKEN,
        ),
        BudgetPolicy(
            policy_id=POLICY_ID, policy_version=version, dimension="token",
            scope="tenant", unit="token", limit_value=Decimal(100),
            estimate_kind="fixed", estimate_value=Decimal(1),
            token=_SERVER_TOKEN,
        ),
    ])
    _register_run(boot, tenant, run)
    ctx = boot_svc.create_budget_context(
        tenant_id=tenant, run_id=run, policy_id=POLICY_ID,
        policy_version=version, principal_id="controller",
    )
    boot.close()

    def _worker(i: int):
        worker_conn = connect()
        try:
            svc = BudgetService(worker_conn)
            return svc.reserve(
                ctx, dimension="token",
                operation_id=f"op-{i}", idempotency_key=f"tok-{i}",
                owner_token=f"owner-{i}", principal_id="worker",
                estimated_amount=1,
            )
        except BudgetExhausted:
            return None
        finally:
            worker_conn.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(8)))
    winners = [r for r in results if r is not None]
    losers = [r for r in results if r is None]
    assert len(winners) == 4
    assert len(losers) == 4
    assert len({r.reservation_id for r in winners}) == 4
    # Ledger exactly matches the winners; no partial writes survived.
    check = connect()
    try:
        svc = BudgetService(check)
        states = svc.get_budget_states(
            tenant_id=tenant, run_id=run, policy_id=POLICY_ID,
            policy_version=version,
        )
        run_row = next(
            s for s in states
            if s.dimension == "token" and s.scope_type == "run"
        )
        tenant_row = next(
            s for s in states
            if s.dimension == "token" and s.scope_type == "tenant"
        )
        assert run_row.reserved_amount == Decimal(4)
        assert tenant_row.reserved_amount == Decimal(4)
        cur = check.cursor()
        cur.execute(
            "SELECT set_config('atlas_eval.tenant_id', %s, true)", (tenant,)
        )
        cur.execute(
            f"SELECT count(*) FROM {HARNESS_SCHEMA}.budget_reservations "
            f"WHERE tenant_id = %s AND run_id = %s",
            (tenant, run),
        )
        assert int(cur.fetchone()[0]) == 4
        cur.execute(
            f"SELECT count(*) FROM {HARNESS_SCHEMA}.audit_events "
            f"WHERE tenant_id = %s AND kind = 'budget_denied' "
            f"AND payload_json->>'reason' = 'TOKEN_BUDGET_EXHAUSTED'",
            (tenant,),
        )
        assert int(cur.fetchone()[0]) == 4
    finally:
        check.close()


def test_same_tenant_two_runs_share_tenant_budget(conn):
    tenant = _new_tenant()
    version = _new_version()
    boot = connect()
    svc = BudgetService(boot)
    svc.ensure_policies([
        BudgetPolicy(
            policy_id=POLICY_ID, policy_version=version, dimension="token",
            scope="run", unit="token", limit_value=Decimal(10),
            estimate_kind="fixed", estimate_value=Decimal(1),
            token=_SERVER_TOKEN,
        ),
        BudgetPolicy(
            policy_id=POLICY_ID, policy_version=version, dimension="token",
            scope="tenant", unit="token", limit_value=Decimal(10),
            estimate_kind="fixed", estimate_value=Decimal(1),
            token=_SERVER_TOKEN,
        ),
    ])
    run_a, run_b = _new_run(), _new_run()
    _register_run(boot, tenant, run_a)
    _register_run(boot, tenant, run_b)
    ctx_a = svc.create_budget_context(
        tenant_id=tenant, run_id=run_a, policy_id=POLICY_ID,
        policy_version=version, principal_id="controller",
    )
    ctx_b = svc.create_budget_context(
        tenant_id=tenant, run_id=run_b, policy_id=POLICY_ID,
        policy_version=version, principal_id="controller",
    )
    assert (
        ctx_a.tenant_states[("token", None)].budget_id
        == ctx_b.tenant_states[("token", None)].budget_id
    )
    res_a = svc.reserve(
        ctx_a, dimension="token", operation_id="op-a", idempotency_key="a1",
        owner_token="owner-a", principal_id="worker", estimated_amount=10,
    )
    svc.settle(res_a, measurement_source="executor_report", actual_amount=10)
    with pytest.raises(BudgetExhausted) as excinfo:
        svc.reserve(
            ctx_b, dimension="token", operation_id="op-b",
            idempotency_key="b1", owner_token="owner-b",
            principal_id="worker", estimated_amount=1,
        )
    assert excinfo.value.code == "TOKEN_BUDGET_EXHAUSTED"
    cur = boot.cursor()
    cur.execute(
        "SELECT set_config('atlas_eval.tenant_id', %s, true)", (tenant,)
    )
    cur.execute(
        f"SELECT count(*) FROM {HARNESS_SCHEMA}.budget_reservations "
        f"WHERE tenant_id = %s AND run_id = %s",
        (tenant, run_b),
    )
    assert int(cur.fetchone()[0]) == 0
    boot.close()


# ---------------------------------------------------------------------------
# idempotent usage + conflicting payload rejection
# ---------------------------------------------------------------------------


def test_usage_records_are_idempotent_and_conflicts_rejected(env):
    res = env.reserve("model_call", "op-1", "mc-1", estimated=2)
    detail = {"prompt_tokens": 1, "completion_tokens": 1}
    first = env.svc.report_usage(
        res, measurement_source="provider_report", actual_amount=2,
        detail=detail,
    )
    replay = env.svc.report_usage(
        res, measurement_source="provider_report", actual_amount=2,
        detail=detail,
    )
    assert replay.usage_id == first.usage_id
    with pytest.raises(BudgetError) as excinfo:
        env.svc.report_usage(
            res, measurement_source="provider_report", actual_amount=9,
            detail=detail,
        )
    assert excinfo.value.code == "budget_usage_conflict"
    assert env.audit_count("budget_denied", "budget_usage_conflict") >= 1
    # Conflicting settlement payload is rejected too.
    env.svc.settle(res, measurement_source="executor_report", actual_amount=2)
    with pytest.raises(BudgetError) as excinfo2:
        env.svc.settle(
            res, measurement_source="executor_report", actual_amount=7
        )
    assert excinfo2.value.code == "budget_usage_conflict"
    assert env.state("model_call", scope="run").committed_amount == Decimal(2)


def test_audit_failure_rolls_back_state_mutation(env):
    res_key = "audit-boom"
    original_audit = env.svc._audit
    seen = []

    def boom(kind, payload):
        if kind == "budget_reserved":
            raise RuntimeError("audit insert failed")
        return original_audit(kind, payload)

    env.svc._audit = boom
    try:
        with pytest.raises(RuntimeError, match="audit insert failed"):
            env.reserve("model_call", "op-audit", res_key, estimated=1)
    finally:
        env.svc._audit = original_audit
    # No reservation row and no ledger mutation survived the audit failure.
    assert env.reservation_count("model_call") == 0
    assert env.state("model_call", scope="run").reserved_amount == Decimal(0)
    assert env.state("model_call", scope="tenant").reserved_amount == Decimal(0)
    assert env.audit_count("budget_reserved") == 0
    seen.append(True)  # noqa: F841 (keeps linters calm about the list)


# ---------------------------------------------------------------------------
# UNKNOWN reconciliation (T6-M / T6-L)
# ---------------------------------------------------------------------------


def test_unknown_reconciliation_paths(env):
    # confirmed consumed
    res = env.reserve("model_call", "op-1", "mc-1", estimated=2)
    unknown = env.svc.mark_unknown(res, reason="stream_interrupted")
    assert unknown.outcome == "unknown"
    assert unknown.status == "UNKNOWN"
    # unknown is NOT silently zero-settled or refunded
    assert env.state("model_call", scope="run").used_amount == Decimal(2)
    assert env.audit_count("budget_reconciled") >= 1
    settled = env.svc.reconcile(
        res, outcome="confirmed_consumed",
        measurement_source="journal_verifier", actual_amount=2,
    )
    assert settled.outcome == "committed"
    assert settled.status == "COMMITTED"
    assert env.state("model_call", scope="run").committed_amount == Decimal(2)
    # confirmed not executed releases
    res2 = env.reserve("model_call", "op-2", "mc-2", estimated=1)
    env.svc.mark_unknown(res2, reason="lost_response")
    released = env.svc.reconcile(
        res2, outcome="confirmed_not_executed",
        measurement_source="journal_verifier",
    )
    assert released.outcome == "released"
    assert released.status == "RELEASED"
    # inconclusive stays UNKNOWN (verifier-gated, no blind transition)
    res3 = env.reserve("model_call", "op-3", "mc-3", estimated=1)
    env.svc.mark_unknown(res3, reason="dispatch_uncertain")
    inconclusive = env.svc.reconcile(
        res3, outcome="inconclusive",
        measurement_source="journal_verifier",
    )
    assert inconclusive.outcome == "unknown"
    row = env.svc.get_reservation(
        tenant_id=env.tenant, reservation_id=res3.reservation_id
    )
    assert row.status == "UNKNOWN"


def test_unknown_replay_never_creates_new_reservation(env):
    res = env.reserve("model_call", "op-1", "mc-1", estimated=1)
    env.svc.mark_unknown(res, reason="stream_interrupted")
    with pytest.raises(BudgetExhausted) as excinfo:
        env.reserve("model_call", "op-1", "mc-1", estimated=1)
    assert excinfo.value.code == "BUDGET_RECONCILIATION_REQUIRED"
    assert env.reservation_count("model_call") == 1
    with pytest.raises(BudgetExhausted):
        env.svc.settle(res, measurement_source="provider_report",
                       actual_amount=1)


def test_conservative_sweep_commits_expired_unknown_at_estimate(env):
    res = env.reserve("model_call", "op-1", "mc-1", estimated=2)
    env.svc.mark_unknown(res, reason="stream_interrupted")
    settled = env.svc.sweep_unknown(
        tenant_id=env.tenant, run_id=env.run, older_than_seconds=0
    )
    assert len(settled) == 1
    assert settled[0].measurement_source == "sweep_keep_estimate"
    assert settled[0].approximate is True
    assert settled[0].settled_amount == Decimal(2)
    assert env.audit_count("budget_swept") >= 1
    row = env.svc.get_reservation(
        tenant_id=env.tenant, reservation_id=res.reservation_id
    )
    assert row.status == "COMMITTED"
    assert row.actual_amount == Decimal(2)
    # The swept hold can never be silently refunded afterwards.
    with pytest.raises(BudgetError):
        env.svc.release(row, reason="late_refund_attempt")


def test_expired_lease_reclaim_goes_through_unknown(env):
    res = env.reserve("model_call", "op-1", "mc-1", estimated=1)
    cur = env.conn.cursor()
    with env.conn.transaction():
        env.conn.execute(
            "SELECT set_config('atlas_eval.tenant_id', %s, true)",
            (env.tenant,),
        )
        cur.execute(
            f"""UPDATE {HARNESS_SCHEMA}.budget_reservations
            SET owner_expires_at = now() - interval '1 second'
            WHERE reservation_id = %s""",
            (res.reservation_id,),
        )
    with pytest.raises(BudgetExhausted) as excinfo:
        env.svc.settle(res, measurement_source="provider_report",
                       actual_amount=1)
    assert excinfo.value.code == "BUDGET_RECONCILIATION_REQUIRED"
    reclaimed = env.svc.reclaim_expired_leases(
        tenant_id=env.tenant, run_id=env.run
    )
    assert reclaimed == [res.reservation_id]
    row = env.svc.get_reservation(
        tenant_id=env.tenant, reservation_id=res.reservation_id
    )
    assert row.status == "UNKNOWN"
    assert row.owner_token is None
    assert row.claim_epoch == 2  # reclaim fencing epoch incremented


# ---------------------------------------------------------------------------
# recovery / retry (T6-J / T6-K)
# ---------------------------------------------------------------------------


def test_recovery_reuses_same_run_budget_and_never_resets(env):
    res = env.reserve("model_call", "op-1", "step-1", estimated=2)
    env.svc.settle(res, measurement_source="executor_report", actual_amount=2)
    # A "new job id / new attempt" re-resolves the SAME (tenant_id, run_id)
    # budget: same state rows, same consumed amounts, no reset.
    recovered = env.svc.resolve_budget_context(
        tenant_id=env.tenant, run_id=env.run, policy_id=POLICY_ID,
        policy_version=env.version,
    )
    assert recovered.run_states[("model_call", None)].budget_id == (
        env.ctx.run_states[("model_call", None)].budget_id
    )
    states = env.svc.get_budget_states(
        tenant_id=env.tenant, run_id=env.run, policy_id=POLICY_ID,
        policy_version=env.version,
    )
    run_state = next(
        s for s in states
        if s.dimension == "model_call" and s.scope_type == "run"
    )
    assert run_state.committed_amount == Decimal(2)
    # Replay of the original logical call matches the original reservation.
    replay = env.svc.reserve(
        recovered, dimension="model_call", operation_id="op-1",
        idempotency_key="step-1", owner_token="other-owner",
        principal_id="worker", estimated_amount=2,
    )
    assert replay.reservation_id == res.reservation_id


def test_retry_requires_previous_attempt_settled(conn):
    env = Env(
        conn,
        run_limits={"retry": 2, "model_call": 10},
        tenant_limits={"retry": 10, "model_call": 10},
    )
    attempt1 = env.reserve("retry", "op-1", "attempt-1", estimated=1)
    with pytest.raises(BudgetExhausted) as excinfo:
        env.reserve("retry", "op-1", "attempt-2", estimated=1)
    assert excinfo.value.code == "RETRY_BUDGET_EXHAUSTED"
    env.svc.settle(attempt1, measurement_source="executor_report",
                   actual_amount=1)
    attempt2 = env.reserve("retry", "op-1", "attempt-2", estimated=1)
    assert attempt2.reservation_id != attempt1.reservation_id
    with pytest.raises(BudgetExhausted) as excinfo2:
        env.reserve("retry", "op-1", "attempt-3", estimated=1)
    assert excinfo2.value.code == "RETRY_BUDGET_EXHAUSTED"


# ---------------------------------------------------------------------------
# fail-closed: missing tenant/principal/budget + cross-tenant denial
# ---------------------------------------------------------------------------


def test_missing_principal_and_budget_fail_closed(env):
    with pytest.raises(BudgetError):
        env.svc.reserve(
            env.ctx, dimension="model_call", operation_id="op-1",
            idempotency_key="k1", owner_token="owner",
            principal_id=None, estimated_amount=1,
        )
    # Budget scope missing (run never registered) -> context rejected.
    with pytest.raises(BudgetError) as excinfo:
        env.svc.create_budget_context(
            tenant_id=env.tenant, run_id=_new_run(),
            policy_id=POLICY_ID, policy_version=env.version,
            principal_id="controller",
        )
    assert excinfo.value.code == "budget_context_rejected"
    assert env.audit_count("budget_context_rejected") >= 1
    # Policy missing in the context -> reservation refused.
    with pytest.raises(BudgetError):
        env.svc.reserve(
            env.ctx, dimension="cost", operation_id="op-1",
            idempotency_key="k2", owner_token="owner",
            principal_id="worker", estimated_amount=1,
            price_version="price-v1",
        )


def test_cost_reservation_requires_frozen_price_version(conn):
    env = Env(
        conn,
        run_limits={"cost": 100},
        tenant_limits={"cost": 100},
    )
    with pytest.raises(BudgetError):
        env.svc.reserve(
            env.ctx, dimension="cost", operation_id="op-1",
            idempotency_key="c1", owner_token="owner",
            principal_id="worker", estimated_amount=1,
        )
    res = env.reserve("cost", "op-1", "c1", estimated=1,
                      price_version="price-v1")
    assert res.price_version == "price-v1"
    settled = env.svc.settle(
        res, measurement_source="executor_report", actual_amount=3
    )
    assert settled.price_version == "price-v1"


def test_cross_tenant_access_denied(env):
    other = _new_tenant()
    # Foreign tenant sees neither the budget context nor the reservation.
    assert env.svc.get_budget_context(
        tenant_id=other, run_id=env.run, policy_id=POLICY_ID,
        policy_version=env.version,
    ) is None
    assert env.svc.get_reservation(
        tenant_id=other, reservation_id="br-none"
    ) is None
    with pytest.raises(BudgetError) as excinfo:
        env.svc.resolve_budget_context(
            tenant_id=other, run_id=env.run, policy_id=POLICY_ID,
            policy_version=env.version,
        )
    assert excinfo.value.code == "budget_context_rejected"
    cur = env.conn.cursor()
    with env.conn.transaction():
        env.conn.execute(
            "SELECT set_config('atlas_eval.tenant_id', %s, true)", (other,)
        )
        cur.execute(
            f"SELECT count(*) FROM {HARNESS_SCHEMA}.budget_state "
            f"WHERE tenant_id = %s",
            (env.tenant,),
        )
        assert int(cur.fetchone()[0]) == 0
        cur.execute(
            f"SELECT count(*) FROM {HARNESS_SCHEMA}.budget_reservations "
            f"WHERE tenant_id = %s",
            (env.tenant,),
        )
        assert int(cur.fetchone()[0]) == 0


def test_default_policy_set_smoke(conn):
    version = _new_version()
    svc = BudgetService(conn)
    svc.ensure_policies(
        default_core_policies(policy_id=POLICY_ID, policy_version=version)
    )
    tenant, run = _new_tenant(), _new_run()
    _register_run(conn, tenant, run)
    ctx = svc.create_budget_context(
        tenant_id=tenant, run_id=run, policy_id=POLICY_ID,
        policy_version=version, principal_id="controller",
    )
    for dimension in (
        "token", "model_call", "tool_call", "time", "cost", "concurrency",
        "subagent", "retry",
    ):
        assert ctx.run_state(dimension) is not None
        assert ctx.tenant_state(dimension) is not None
    assert ctx.deadline_at is not None
    assert make_reservation_key(
        tenant_id=tenant, run_id=run, dimension="model_call",
        operation_id="op", logical_key="step-1",
    ).startswith(f"t6bud:{tenant}:")
