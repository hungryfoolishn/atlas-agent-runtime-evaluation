"""T6FP-W1 independent audit probes (audit-only; no runtime code changes).

These probes exercise edge cases around the W1 budget core on real
PostgreSQL and assert *observed* behaviour so the audit report can cite a
reproduction. They are not part of the formal regression matrix.
"""

from __future__ import annotations

import os
import threading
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
    _SERVER_TOKEN,
)
from atlas_eval.pg import (
    HARNESS_SCHEMA,
    connect,
)

DSN = os.environ.get("ATLAS_EVAL_PG_DSN", "")

pytestmark = pytest.mark.skipif(
    not DSN,
    reason="ATLAS_EVAL_PG_DSN required: T6FP-W1 audit probes use real PostgreSQL",
)

POLICY_ID = "t6fp-w1-probes"


def _new_tenant() -> str:
    return f"t6fpw1-{uuid.uuid4().hex[:10]}"


def _new_run() -> str:
    return f"t6fpw1run-{uuid.uuid4().hex[:10]}"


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


class ProbeEnv:
    """Fresh tenant/run/policy/context bundle for one audit probe."""

    def __init__(self, conn, run_limits: dict, tenant_limits: dict) -> None:
        self.conn = conn
        self.tenant = _new_tenant()
        self.run = _new_run()
        self.version = _new_version()
        self.svc = BudgetService(conn)
        policies = []
        for scope, limits in (("run", run_limits), ("tenant", tenant_limits)):
            for key, limit in limits.items():
                dimension, tool = (
                    key if isinstance(key, tuple) else (key, None)
                )
                policies.append(
                    BudgetPolicy(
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
                )
        self.svc.ensure_policies(policies)
        _register_run(conn, self.tenant, self.run)
        self.ctx: BudgetContext = self.svc.create_budget_context(
            tenant_id=self.tenant,
            run_id=self.run,
            policy_id=POLICY_ID,
            policy_version=self.version,
            principal_id="controller",
        )


def _used(state) -> Decimal:
    return (
        Decimal(state.reserved_amount)
        + Decimal(state.committed_amount)
        - Decimal(state.released_amount)
    )


def test_probe_rls_default_deny_and_cross_tenant_invisibility():
    boot = connect()
    try:
        env = ProbeEnv(
            boot,
            run_limits={"token": 100},
            tenant_limits={"token": 100},
        )
        res = env.svc.reserve(
            env.ctx, dimension="token", operation_id="op-1",
            idempotency_key="k1", owner_token="owner-1",
            principal_id="worker", estimated_amount=1,
        )
        # Fresh connection with NO tenant GUC: FORCE RLS predicate is NULL
        # -> deny-all (fail closed) on every budget table.
        anon = connect()
        try:
            cur = anon.cursor()
            for table in (
                "budget_state", "budget_reservations",
                "budget_usage_records",
            ):
                cur.execute(
                    f"SELECT count(*) FROM {HARNESS_SCHEMA}.{table}"
                )
                assert int(cur.fetchone()[0]) == 0, table
            cur.execute(
                """
                SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
                FROM pg_class c
                WHERE c.oid = ANY(%s::regclass[])
                """,
                (
                    [
                        f"atlas_eval.{t}"
                        for t in (
                            "budget_policies", "budget_state",
                            "budget_reservations", "budget_usage_records",
                        )
                    ],
                ),
            )
            rows = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
            assert rows["budget_state"] == (True, True)
            assert rows["budget_reservations"] == (True, True)
            assert rows["budget_usage_records"] == (True, True)
        finally:
            anon.close()
        # Service-level cross-tenant lookup returns None (RLS + scoping).
        other_boot = connect()
        try:
            other_env = ProbeEnv(
                other_boot,
                run_limits={"token": 100},
                tenant_limits={"token": 100},
            )
            other_env.svc.reserve(
                other_env.ctx, dimension="token", operation_id="op-1",
                idempotency_key="k1", owner_token="owner-1",
                principal_id="worker", estimated_amount=1,
            )
            assert other_env.svc.get_reservation(
                tenant_id=other_env.tenant,
                reservation_id=res.reservation_id,
            ) is None
            assert other_env.svc.get_budget_states(
                tenant_id=other_env.tenant, run_id=other_env.run,
                policy_id=POLICY_ID, policy_version=other_env.version,
            )
            # Tenant A's rows are invisible from tenant B's service context.
            states_b = other_env.svc.get_budget_states(
                tenant_id=other_env.tenant, run_id=env.run,
                policy_id=POLICY_ID, policy_version=env.version,
            )
            assert states_b == []
        finally:
            other_boot.close()
    finally:
        boot.close()


def test_probe_per_tool_call_second_tool_policy_conflict():
    conn = connect()
    try:
        env = ProbeEnv(
            conn,
            run_limits={("per_tool_call", "tool-a"): 5},
            tenant_limits={("per_tool_call", "tool-a"): 5},
        )
        # Publishing a second per-tool policy under the SAME policy version
        # hits the PRIMARY KEY (policy_id, policy_version, dimension, scope),
        # so ON CONFLICT skips the row and ensure_policies raises conflict.
        second = BudgetPolicy(
            policy_id=POLICY_ID,
            policy_version=env.version,
            dimension="per_tool_call",
            scope="run",
            unit="per_tool_call",
            limit_value=Decimal(5),
            estimate_kind="fixed",
            estimate_value=Decimal(1),
            tool_id="tool-b",
            token=_SERVER_TOKEN,
        )
        with pytest.raises(BudgetError) as excinfo:
            env.svc.ensure_policies([second])
        assert excinfo.value.code == "budget_policy_conflict"
        cur = conn.cursor()
        cur.execute(
            "SELECT set_config('atlas_eval.tenant_id', %s, true)",
            (env.tenant,),
        )
        cur.execute(
            f"SELECT count(*) FROM {HARNESS_SCHEMA}.budget_policies "
            f"WHERE policy_id = %s AND policy_version = %s "
            f"AND dimension = 'per_tool_call' AND scope = 'run'",
            (POLICY_ID, env.version),
        )
        assert int(cur.fetchone()[0]) == 1
    finally:
        if conn.info.transaction_status != 0:
            conn.rollback()


def test_probe_cross_dimension_concurrency_count_race():
    """Concurrency counters are checked without locking the concurrency
    ledger row, so reservations of *different* dimensions race the count
    (same-dimension reservations serialize on their own ledger rows)."""
    boot = connect()
    try:
        env = ProbeEnv(
            boot,
            run_limits={"concurrency": 1, "token": 10, "tool_call": 10},
            tenant_limits={"concurrency": 10, "token": 10, "tool_call": 10},
        )
        observed_two_winner_rounds = 0
        rounds = 0
        for _ in range(8):
            rounds += 1
            barrier = threading.Barrier(2, timeout=10)

            def _worker(dim: str):
                c = connect()
                try:
                    svc = BudgetService(c)
                    barrier.wait()
                    return svc.reserve(
                        env.ctx, dimension=dim,
                        operation_id=f"op-{dim}-{uuid.uuid4().hex[:6]}",
                        idempotency_key=f"k-{dim}-{uuid.uuid4().hex[:6]}",
                        owner_token=f"owner-{dim}",
                        principal_id="worker",
                        estimated_amount=1,
                    )
                except BudgetError:
                    return None
                finally:
                    c.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [
                    pool.submit(_worker, "token"),
                    pool.submit(_worker, "tool_call"),
                ]
                results = [f.result() for f in futures]
            winners = [r for r in results if r is not None]
            if len(winners) == 2:
                observed_two_winner_rounds += 1
                break
        # At least one round must show both reservations admitted although
        # the run-scope concurrency limit is 1.
        assert observed_two_winner_rounds >= 1, (
            "concurrency race not reproduced in "
            f"{rounds} rounds (re-run to confirm)"
        )
        # Post-state: two live reservations vs concurrency limit 1.
        with boot.transaction():
            boot.execute(
                "SELECT set_config('atlas_eval.tenant_id', %s, true)",
                (env.tenant,),
            )
            cur = boot.cursor()
            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.budget_reservations "
                f"WHERE tenant_id = %s AND run_id = %s "
                f"AND status IN ('RESERVED','UNKNOWN')",
                (env.tenant, env.run),
            )
            assert int(cur.fetchone()[0]) == 2
    finally:
        boot.close()


def test_probe_settlement_above_estimate_pushes_ledger_over_limit():
    """The frozen admission invariant is only guarded at reserve time;
    settle/reconcile deltas are unguarded, so actual > estimated can push
    budget_state used beyond limit_value silently."""
    conn = connect()
    try:
        env = ProbeEnv(
            conn, run_limits={"token": 10}, tenant_limits={"token": 10}
        )
        res = env.svc.reserve(
            env.ctx, dimension="token", operation_id="op-1",
            idempotency_key="k1", owner_token="owner-1",
            principal_id="worker", estimated_amount=1,
        )
        # No exception: settlement records the true consumption even though
        # it exceeds the limit the estimate was guarded against.
        env.svc.settle(
            res, measurement_source="provider_report", actual_amount=100
        )
        states = env.svc.get_budget_states(
            tenant_id=env.tenant, run_id=env.run,
            policy_id=POLICY_ID, policy_version=env.version,
        )
        run_row = next(
            s for s in states
            if s.dimension == "token" and s.scope_type == "run"
        )
        assert _used(run_row) == Decimal(100)
        assert Decimal(run_row.limit_value) == Decimal(10)
        # Future admission is denied (fail-closed), but the ledger itself
        # now exceeds its limit with no DB-level constraint or audit.
        with pytest.raises(BudgetExhausted):
            env.svc.reserve(
                env.ctx, dimension="token", operation_id="op-2",
                idempotency_key="k2", owner_token="owner-2",
                principal_id="worker", estimated_amount=1,
            )
        # Same class via reconciliation path (fresh env so the ledger is
        # not already exhausted).
        env2 = ProbeEnv(
            conn, run_limits={"token": 10}, tenant_limits={"token": 10}
        )
        res2 = env2.svc.reserve(
            env2.ctx, dimension="token", operation_id="op-3",
            idempotency_key="k3", owner_token="owner-3",
            principal_id="worker", estimated_amount=1,
        )
        unknown = env2.svc.mark_unknown(res2, reason="stream_interrupted")
        assert unknown.status == "UNKNOWN"
        unknown_row = env2.svc.get_reservation(
            tenant_id=env2.tenant,
            reservation_id=res2.reservation_id,
        )
        assert unknown_row is not None
        env2.svc.reconcile(
            unknown_row, outcome="confirmed_consumed",
            measurement_source="journal_verifier", actual_amount=200,
        )
        states2 = env2.svc.get_budget_states(
            tenant_id=env2.tenant, run_id=env2.run,
            policy_id=POLICY_ID, policy_version=env2.version,
        )
        run_row2 = next(
            s for s in states2
            if s.dimension == "token" and s.scope_type == "run"
        )
        assert _used(run_row2) == Decimal(200)
        assert Decimal(run_row2.limit_value) == Decimal(10)
    finally:
        if conn.info.transaction_status != 0:
            conn.rollback()


def test_probe_idempotent_replay_not_owner_fenced():
    conn = connect()
    try:
        env = ProbeEnv(
            conn, run_limits={"token": 100}, tenant_limits={"token": 100}
        )
        original = env.svc.reserve(
            env.ctx, dimension="token", operation_id="op-1",
            idempotency_key="k1", owner_token="owner-a",
            principal_id="worker", estimated_amount=1,
        )
        replay = env.svc.reserve(
            env.ctx, dimension="token", operation_id="op-1",
            idempotency_key="k1", owner_token="owner-b",
            principal_id="worker-2", estimated_amount=1,
        )
        # The replay returns the ORIGINAL reservation: a success result for
        # a caller that did not create the reservation, embedding the
        # original owner fence.
        assert replay.reservation_id == original.reservation_id
        assert replay.owner_token == "owner-a"
        # Observed: the replayed handle CAN settle the hold (the fence
        # travels with the handle, not with the caller identity).
        settlement = env.svc.settle(
            replay, measurement_source="executor_report", actual_amount=1
        )
        assert settlement.status == "COMMITTED"
        # Idempotent re-settle returns the original result.
        replay2 = env.svc.settle(
            original, measurement_source="executor_report", actual_amount=1
        )
        assert replay2.status == "COMMITTED"
    finally:
        if conn.info.transaction_status != 0:
            conn.rollback()
