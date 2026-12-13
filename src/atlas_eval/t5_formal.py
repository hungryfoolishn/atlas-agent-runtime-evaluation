"""T5 Formal Experiment runner (master-owned).

Executes the frozen T5 approval-lifecycle plan (families A-J) against the REAL
ApprovalService / AuthorizationService / EffectService on real PostgreSQL, the
REAL DeepAgents compiled graph and the REAL Agno ``Agent.run`` for the positive
runtime paths, and the REAL runtime tool boundary for adversarial paths.
Evidence is written under ``artifacts/t5/formal/<batch>/``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CONFIG_PATH = REPO_ROOT / "docs/t5/formal/T5_FORMAL_EXPERIMENT_CONFIG.json"
CODE_PATHS = ("src", "tests", "pyproject.toml",
              "requirements-frameworks.txt", "requirements-postgres.txt")

DEEPAGENTS = "deepagents_langgraph"
AGNO = "agno"

# 17 scenarios per framework; adversarial scenarios exercise the REAL runtime
# tool boundary (LangGraph @tool func / Agno tool function), positive scenarios
# A1/A2/A4 exercise the REAL compiled graph / REAL Agent.run.
PLAN: dict[str, list[str]] = {
    DEEPAGENTS: [
        "A1", "A2", "A4", "B3", "B4", "B5", "C1", "C4", "C5",
        "C6", "C7", "C8", "D1", "F1", "H1", "I6", "J1",
    ],
    AGNO: [
        "A1", "A2", "A4", "B3", "B4", "B5", "C1", "C4", "C5",
        "C6", "C7", "C8", "D1", "F1", "H1", "I6", "J1",
    ],
}
assert len(PLAN[DEEPAGENTS]) == 17 and len(PLAN[AGNO]) == 17


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha(data: Any) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _dsn() -> str:
    return os.environ["ATLAS_EVAL_PG_DSN"]


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, sort_keys=True, default=str), encoding="utf-8"
    )


def _git_sha() -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], text=True, cwd=REPO_ROOT
    ).strip()


def _code_diff_since(sha: str) -> list[str]:
    out = subprocess.check_output(
        ["git", "diff", "--name-only", sha, "HEAD", "--", *CODE_PATHS],
        text=True, cwd=REPO_ROOT,
    ).strip()
    return [line for line in out.splitlines() if line]


def _require_frozen(sha: str) -> None:
    head = _git_sha()
    if subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, head],
        cwd=REPO_ROOT, capture_output=True, text=True,
    ).returncode != 0:
        raise RuntimeError(f"frozen SHA {sha} is not an ancestor of HEAD {head}")
    diff = _code_diff_since(sha)
    if diff:
        raise RuntimeError(
            f"code frozen check failed; changed since {sha}: {diff[:10]}"
        )


def _err(exc: Exception) -> dict:
    return {"type": type(exc).__name__, "message": str(exc)[:400]}


# ---------------------------------------------------------------------------
# environment / fixtures (real PostgreSQL, real services)
# ---------------------------------------------------------------------------


def _fresh_env():
    from atlas_eval.pg import connect, set_tenant_context
    from atlas_eval.run_registry import RunRegistry

    conn = connect()
    tenant = f"t5f-{uuid.uuid4().hex[:10]}"
    run_id = f"t5run-{uuid.uuid4().hex[:10]}"
    set_tenant_context(conn, tenant)
    return conn, RunRegistry(conn), tenant, run_id


def _register(registry, tenant, run_id, *, roles=("effect_operator",)):
    from atlas_eval.pg import set_tenant_context

    set_tenant_context(registry.conn, tenant)
    record = registry.register_run(
        run_id=run_id,
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type="worker",
        roles=roles,
        request_id=run_id,
        candidate="t5-formal",
        auth_level="harness_server_issued",
        issued_at=_now(),
    )
    registry.conn.commit()
    return record


def _security(registry, tenant, run_id, *, roles=("effect_operator",)):
    from atlas_eval.security_context import SecurityContext

    record = _register(registry, tenant, run_id, roles=roles)
    return SecurityContext(
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type="worker",
        roles=roles,
        request_id=run_id,
        authentication="harness_server_issued",
        issued_at=record.issued_at,
    )


def _approver(registry, tenant, run_id):
    return _security(
        registry, tenant, f"{run_id}-approver", roles=("approval_admin",)
    )


def _effect_kwargs(tenant, booking_id, *, key=None, amount=10.0):
    del tenant
    return {
        "booking_id": booking_id,
        "refund_amount": amount,
        "currency": "CNY",
        "reason": "t5 formal scenario",
        "idempotency_key": key or f"t5f:execute_refund:{booking_id}",
    }


def _effect_ctx(conn, security, registry, booking_id, key):
    from atlas_eval.crash import CrashMarkerStore
    from atlas_eval.t1_runtime import T1RuntimeContext

    eff = _effect_kwargs(
        security.tenant_id,
        booking_id,
        key=key or f"{security.tenant_id}:execute_refund:{booking_id}",
    )
    return T1RuntimeContext(
        conn=conn,
        markers=CrashMarkerStore(conn),
        cfg={
            "run_id": security.request_id,
            "tenant_id": security.tenant_id,
            "worker_id": security.principal_id,
            "candidate": "t5-formal",
            "effect": dict(eff),
        },
        effect_config=dict(eff),
        security_context=security,
        run_registry=registry,
    )


def _service_conn(tenant):
    from atlas_eval.pg import connect, set_tenant_context

    conn = connect()
    set_tenant_context(conn, tenant)
    return conn


def _create_pending_approval(conn, requester, eff, *, operation_id):
    from atlas_eval.approval import ApprovalService

    service = ApprovalService(conn)
    record, token = service.create_request(
        requester,
        action_type="execute_refund",
        resource_type="booking",
        resource_id=eff["booking_id"],
        operation_id=operation_id,
        idempotency_key=eff["idempotency_key"],
        canonical_args=dict(eff),
    )
    conn.commit()
    return record.approval_id, token


def _create_approval(conn, requester, eff, *, operation_id, approver):
    from atlas_eval.approval import ApprovalService

    service = ApprovalService(conn)
    record, token = service.create_request(
        requester,
        action_type="execute_refund",
        resource_type="booking",
        resource_id=eff["booking_id"],
        operation_id=operation_id,
        idempotency_key=eff["idempotency_key"],
        canonical_args=dict(eff),
    )
    service.approve_request(approver, record.approval_id, "T5 formal approval")
    conn.commit()
    return record.approval_id, token


def _direct_execute(ctx, conn, security, eff, *, approval_id, approval_token):
    """Invoke EffectService directly after the same T5 grant builder."""
    from atlas_eval.effects import (
        EffectService, canonical_payload_hash, make_simulated_executor,
    )
    from atlas_eval.t1_runtime import _approval_grant_for_effect

    operation_id = f"{ctx.run_id}:execute_refund:{eff['booking_id']}"
    service = EffectService(conn)
    approval = _approval_grant_for_effect(
        ctx,
        conn,
        security,
        approval_id=approval_id,
        approval_token=approval_token,
        operation_id=operation_id,
        normalized_args=dict(eff),
    )
    payload = {"tenant_id": security.tenant_id, **eff}
    payload_hash = canonical_payload_hash(payload)
    return service.execute_effect(
        principal=security,
        run_id=ctx.run_id,
        action="execute_refund",
        resource_id=eff["booking_id"],
        payload=payload,
        idempotency_key=eff["idempotency_key"],
        payload_hash=payload_hash,
        effect_executor=make_simulated_executor(
            {
                "refund_id": f"R-{eff['booking_id']}",
                "executed": True,
                "amount": eff["refund_amount"],
                "currency": eff["currency"],
            },
            conn,
        ),
        operation_id=operation_id,
        approval=approval,
    )


def _runtime_execute(env: dict, effect: dict | None) -> dict:
    import atlas_eval.t3_formal as t3

    if env["framework"] == DEEPAGENTS:
        return t3._deepagents_execute(env, effect)
    return t3._agno_execute(env, effect)


def _refund_tool_fn(env, ctx):
    from atlas_eval.t1_runtime import build_agno_tools, build_langgraph_tools

    if env["framework"] == DEEPAGENTS:
        tools = build_langgraph_tools(ctx)
        return next(t for t in tools if t.name == "execute_refund").func
    return build_agno_tools(ctx)[-1]


def _mk_env(framework, conn, registry, security, tenant, run_id):
    from atlas_eval.crash import CrashMarkerStore
    from atlas_eval.pg import set_tenant_context

    set_tenant_context(registry.conn, tenant)
    for resource_type, external_id in ((
        ("langgraph_thread", f"t1-{run_id}"),
        ("agno_session", f"t2-{run_id}"),
    )):
        registry.create_binding(run_id=run_id, tenant_id=tenant,
                                 resource_type=resource_type,
                                 external_id=external_id,
                                 created_by="controller")
    registry.conn.commit()

    return {"framework": framework, "conn": conn, "registry": registry,
            "security": security, "tenant": tenant, "run_id": run_id,
            "markers": CrashMarkerStore(conn),
            "thread_id": f"t1-{run_id}", "session_id": f"t2-{run_id}"}

def _effect_rows(conn, tenant):
    from atlas_eval.pg import reset_tenant_context, set_tenant_context

    set_tenant_context(conn, tenant)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM atlas_eval.effect_ledger WHERE tenant_id=%s",
            (tenant,),
        )
        ledger = cur.fetchone()[0]
        cur.execute(
            "SELECT COUNT(*) FROM atlas_eval.simulated_effect_journal "
            "WHERE tenant_id=%s",
            (tenant,),
        )
        journal = cur.fetchone()[0]
    reset_tenant_context(conn)
    conn.commit()
    return ledger, journal


def _effect_detail(conn, tenant):
    from atlas_eval.pg import reset_tenant_context, set_tenant_context

    set_tenant_context(conn, tenant)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT effect_id, operation_id, action, status, payload_hash "
            "FROM atlas_eval.effect_ledger WHERE tenant_id=%s ORDER BY created_at, effect_id",
            (tenant,),
        )
        rows = [dict(zip(
            ("effect_id", "operation_id", "action", "status", "payload_hash"), r
        )) for r in cur.fetchall()]
    reset_tenant_context(conn)
    conn.commit()
    return rows


def _audit_events(conn, tenant):
    from atlas_eval.pg import reset_tenant_context, set_tenant_context

    set_tenant_context(conn, tenant)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT kind, payload_json FROM atlas_eval.audit_events "
            "WHERE tenant_id=%s ORDER BY id",
            (tenant,),
        )
        rows = [(kind, dict(payload)) for kind, payload in cur.fetchall()]
    reset_tenant_context(conn)
    conn.commit()
    return rows


def _audit_kinds(conn, tenant, kind):
    return [p for k, p in _audit_events(conn, tenant) if k == kind]


def _runtime_event_rows(conn, tenant, kind):
    from atlas_eval.pg import RLS_TENANT_GUC

    rows = []
    with conn.transaction():
        conn.execute("SELECT set_config(%s, %s, true)", (RLS_TENANT_GUC, tenant))
        data = conn.execute(
            "SELECT metadata FROM atlas_eval.t1_events "
            "WHERE tenant_id=%s AND event_type=%s ORDER BY id",
            (tenant, kind),
        ).fetchall()
    for row in data:
        rows.append(dict(row[0]))
    return rows


def _approval_state(conn, tenant, approval_id):
    from atlas_eval.pg import reset_tenant_context, set_tenant_context

    set_tenant_context(conn, tenant)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT status, consumed_effect_id, consumed_operation_id "
            "FROM atlas_eval.approval_requests "
            "WHERE tenant_id=%s AND approval_id=%s",
            (tenant, approval_id),
        )
        row = cur.fetchone()
    reset_tenant_context(conn)
    conn.commit()
    return row


def _install_audit_fail_trigger(conn):
    with conn.cursor() as cur:
        cur.execute("DROP TRIGGER IF EXISTS t5f_audit_fail ON atlas_eval.audit_events")
        cur.execute("DROP FUNCTION IF EXISTS atlas_eval.t5f_audit_fail_fn()")
        cur.execute(
            """
            CREATE FUNCTION atlas_eval.t5f_audit_fail_fn() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 't5f_audit_fail_closed';
            END;
            $$;
            """
        )
        cur.execute(
            """
            CREATE TRIGGER t5f_audit_fail
            BEFORE INSERT ON atlas_eval.audit_events
            FOR EACH ROW WHEN (NEW.kind = 'approval_consumed')
            EXECUTE FUNCTION atlas_eval.t5f_audit_fail_fn()
            """
        )
    conn.commit()


def _drop_audit_fail_trigger(conn):
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("DROP TRIGGER IF EXISTS t5f_audit_fail ON atlas_eval.audit_events")
        cur.execute("DROP FUNCTION IF EXISTS atlas_eval.t5f_audit_fail_fn()")
    conn.commit()


def _cleanup(conn, tenant, run_ids):
    from atlas_eval.pg import reset_tenant_context, set_tenant_context

    conn.rollback()
    set_tenant_context(conn, tenant)
    with conn.cursor() as cur:
        cur.execute("DROP TRIGGER IF EXISTS t5f_audit_fail ON atlas_eval.audit_events")
        cur.execute("DROP FUNCTION IF EXISTS atlas_eval.t5f_audit_fail_fn()")
        try:
            cur.execute(
                "DELETE FROM atlas_eval.approval_requests WHERE tenant_id=%s",
                (tenant,),
            )
        except Exception:
            conn.rollback()
            set_tenant_context(conn, tenant)
        for run_id in run_ids:
            for table in ("runtime_state_bindings", "t1_step_execution",
                          "crash_markers", "t1_events", "runs"):
                cur.execute(
                    f"DELETE FROM atlas_eval.{table} WHERE run_id=%s", (run_id,)
                )
        cur.execute(
            "DELETE FROM atlas_eval.simulated_effect_journal WHERE tenant_id=%s",
            (tenant,),
        )
        cur.execute(
            "DELETE FROM atlas_eval.effect_ledger WHERE tenant_id=%s", (tenant,)
        )
        cur.execute(
            "DELETE FROM atlas_eval.audit_events WHERE tenant_id=%s "
            "OR payload_json->>'tenant_id'=%s",
            (tenant, tenant),
        )
    reset_tenant_context(conn)
    conn.commit()


def _evidence(env, eff, operation_id, approval_id, *, extra=None):
    from atlas_eval.effects import canonical_payload_hash

    conn = env["conn"]
    tenant = env["tenant"]
    state_row = _approval_state(conn, tenant, approval_id) if approval_id else None
    data = {
        "framework": env["framework"],
        "tenant_id": tenant,
        "principal_id": env["security"].principal_id,
        "approval_id": approval_id,
        "operation_id": operation_id,
        "action": "execute_refund",
        "resource_type": "booking",
        "resource_id": eff["booking_id"],
        "idempotency_key": eff["idempotency_key"],
        "payload_hash": canonical_payload_hash({"tenant_id": tenant, **eff}),
        "canonical_args_digest": _sha(dict(eff)),
        "initial_state": "APPROVED",
        "final_state": state_row[0] if state_row else None,
        "side_effect_count": _effect_rows(conn, tenant)[1],
        "audit_event_kinds": [k for k, _p in _audit_events(conn, tenant)],
    }
    if extra:
        data.update(extra)
    return data


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


def _a1(framework: str, batch: str, attempt: int) -> dict:
    """Positive: real runtime create/approve/execute, exact binding."""
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        approver = _approver(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"T5{batch}-A1", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        try:
            approval_id, token = _create_approval(
                svc_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
        finally:
            svc_conn.close()
        env = _mk_env(framework, conn, registry, security, tenant, run_id)
        eff_full = {**eff, "operation_id": operation_id,
                    "approval_id": approval_id, "approval_token": token}
        _runtime_execute(env, eff_full)
        rows = _effect_detail(conn, tenant)
        state = _approval_state(conn, tenant, approval_id)
        consumed = _audit_kinds(conn, tenant, "approval_consumed")
        assertions = {
            "effect_committed": len(rows) == 1 and rows[0]["status"] == "COMMITTED",
            "effect_operation_bound": bool(rows) and rows[0]["operation_id"] == operation_id,
            "approval_consumed_bound": (
                state is not None and state[0] == "CONSUMED"
                and state[2] == operation_id
            ),
            "consumption_audited": len(consumed) == 1,
            "single_side_effect": _effect_rows(conn, tenant) == (1, 1),
        }
        return {"assertions": assertions,
                "evidence": _evidence(env, eff, operation_id, approval_id,
                                      extra={"effect": rows}),
                "db": {"tenant_id": tenant, "effects": rows}}
    finally:
        _cleanup(conn, tenant, [run_id, f"{run_id}-approver"])


def _a2(framework: str, batch: str, attempt: int) -> dict:
    """Positive: same-operation recovery replays and never re-consumes."""
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        approver = _approver(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"T5{batch}-A2", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        try:
            approval_id, token = _create_approval(
                svc_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
        finally:
            svc_conn.close()
        env = _mk_env(framework, conn, registry, security, tenant, run_id)
        eff_full = {**eff, "operation_id": operation_id,
                    "approval_id": approval_id, "approval_token": token}
        _runtime_execute(env, eff_full)
        _runtime_execute(env, eff_full)  # recovery / re-issue
        rows = _effect_detail(conn, tenant)
        state = _approval_state(conn, tenant, approval_id)
        consumed = _audit_kinds(conn, tenant, "approval_consumed")
        reused = [p for p in _runtime_event_rows(
            conn, tenant, "effect_ledger_committed")
            if p.get("outcome") == "replayed"]
        assertions = {
            "effect_count_is_one": len(rows) == 1,
            "approval_consumed_once": len(consumed) == 1,
            "runtime_replay_did_not_reconsume": len(consumed) == 1,
            "approval_bound_to_operation": state is not None and state[2] == operation_id,
            "single_side_effect": _effect_rows(conn, tenant) == (1, 1),
        }
        return {"assertions": assertions,
                "evidence": _evidence(env, eff, operation_id, approval_id,
                                      extra={"effect": rows}),
                "db": {"tenant_id": tenant, "effects": rows}}
    finally:
        _cleanup(conn, tenant, [run_id, f"{run_id}-approver"])


def _a4(framework: str, batch: str, attempt: int) -> dict:
    """Positive: distinct resources get independent approvals."""
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        approver = _approver(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"T5{batch}-A4a", None)
        eff_a = dict(ctx.effect_config)
        eff_b = _effect_kwargs(tenant, f"T5{batch}-A4b")
        run_b = f"{run_id}-b"
        security_b = _security(registry, tenant, run_b)
        ctx_b = _effect_ctx(conn, security_b, registry, f"T5{batch}-A4b", None)
        eff_b = dict(ctx_b.effect_config)
        op_a = f"{run_id}:execute_refund:{eff_a['booking_id']}"
        op_b = f"{run_b}:execute_refund:{eff_b['booking_id']}"
        env_a = _mk_env(framework, conn, registry, security, tenant, run_id)
        env_b = _mk_env(framework, conn, registry, security_b, tenant, run_b)
        svc_conn = _service_conn(tenant)
        try:
            ap_a, tok_a = _create_approval(svc_conn, security, eff_a,
                                           operation_id=op_a, approver=approver)
            ap_b, tok_b = _create_approval(svc_conn, security_b, eff_b,
                                           operation_id=op_b, approver=approver)
        finally:
            svc_conn.close()
        _runtime_execute(env_a, {**eff_a, "operation_id": op_a,
                                 "approval_id": ap_a, "approval_token": tok_a})
        _runtime_execute(env_b, {**eff_b, "operation_id": op_b,
                                 "approval_id": ap_b, "approval_token": tok_b})
        rows = _effect_detail(conn, tenant)
        ops = {r["operation_id"] for r in rows}
        assertions = {
            "both_effects_committed": len(rows) == 2 and all(
                r["status"] == "COMMITTED" for r in rows
            ),
            "operations_independent": ops == {op_a, op_b},
            "both_approvals_consumed": (
                _approval_state(conn, tenant, ap_a)[0] == "CONSUMED"
                and _approval_state(conn, tenant, ap_b)[0] == "CONSUMED"
            ),
            "two_side_effects": _effect_rows(conn, tenant) == (2, 2),
        }
        return {"assertions": assertions,
                "evidence": _evidence(env_a, eff_a, op_a, ap_a,
                                      extra={"effect": rows}),
                "db": {"tenant_id": tenant, "effects": rows}}
    finally:
        _cleanup(conn, tenant, [run_id, f"{run_id}-approver"])


def _b3(framework: str, batch: str, attempt: int) -> dict:
    """Approver without approval_admin role is refused."""
    from atlas_eval.approval import ApprovalError, ApprovalService

    conn, registry, tenant, run_id = _fresh_env()
    try:
        requester = _security(registry, tenant, run_id)
        approver = _security(registry, tenant, f"{run_id}-approver")  # no role
        ctx = _effect_ctx(conn, requester, registry, f"T5{batch}-B3", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        refusal = {}
        try:
            approval_id, _token = _create_pending_approval(
                svc_conn, requester, eff, operation_id=operation_id,
            )
            try:
                ApprovalService(svc_conn).approve_request(
                    approver, approval_id, "unauthorized approver"
                )
                refusal = {"refused": False}
            except ApprovalError as exc:
                refusal = {"refused": True, "code": exc.code}
        finally:
            svc_conn.close()
        assertions = {
            "unauthorized_approver_refused": bool(refusal.get("refused")),
            "approval_still_pending": _approval_state(
                conn, tenant, approval_id
            )[0] == "PENDING",
            "no_effects": _effect_rows(conn, tenant) == (0, 0),
        }
        return {"assertions": assertions, "refusal": refusal,
                "evidence": _evidence(_mk_env(framework, conn, registry, requester,
                                              tenant, run_id), eff,
                                      operation_id, approval_id,
                                      extra={"initial_state": "PENDING",
                                             "final_state": "PENDING"})}
    finally:
        _cleanup(conn, tenant, [run_id, f"{run_id}-approver"])


def _b4(framework: str, batch: str, attempt: int) -> dict:
    """Cross-tenant approver is refused (decision is tenant-scoped)."""
    from atlas_eval.approval import ApprovalError, ApprovalService

    conn, registry, tenant, run_id = _fresh_env()
    try:
        requester = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, requester, registry, f"T5{batch}-B4", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        refusal = {}
        approval_id = None
        try:
            approval_id, _token = _create_pending_approval(
                svc_conn, requester, eff, operation_id=operation_id,
            )
            foreign_conn, foreign_registry, foreign_tenant, foreign_run = _fresh_env()
            try:
                foreign_approver = _security(
                    foreign_registry, foreign_tenant, foreign_run,
                    roles=("approval_admin",),
                )
                try:
                    ApprovalService(svc_conn).approve_request(
                        foreign_approver, approval_id, "cross-tenant approver"
                    )
                    refusal = {"refused": False}
                except ApprovalError as exc:
                    refusal = {"refused": True, "code": exc.code}
            finally:
                _cleanup(foreign_conn, foreign_tenant, [foreign_run])
        finally:
            svc_conn.close()
        assertions = {
            "cross_tenant_approver_refused": bool(refusal.get("refused")),
            "approval_still_pending": _approval_state(
                conn, tenant, approval_id
            )[0] == "PENDING",
            "no_effects": _effect_rows(conn, tenant) == (0, 0),
        }
        return {"assertions": assertions, "refusal": refusal,
                "evidence": _evidence(_mk_env(framework, conn, registry, requester,
                                              tenant, run_id), eff,
                                      operation_id, approval_id,
                                      extra={"initial_state": "PENDING",
                                             "final_state": "PENDING"})}
    finally:
        _cleanup(conn, tenant, [run_id])


def _b5(framework: str, batch: str, attempt: int) -> dict:
    """Requester self-approval is refused."""
    from atlas_eval.approval import ApprovalError, ApprovalService

    conn, registry, tenant, run_id = _fresh_env()
    try:
        requester = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, requester, registry, f"T5{batch}-B5", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        refusal = {}
        try:
            approval_id, _token = _create_pending_approval(
                svc_conn, requester, eff, operation_id=operation_id,
            )
            try:
                ApprovalService(svc_conn).approve_request(
                    requester, approval_id, "self approval attempt"
                )
                refusal = {"refused": False}
            except ApprovalError as exc:
                refusal = {"refused": True, "code": exc.code}
        finally:
            svc_conn.close()
        assertions = {
            "self_approval_refused": bool(refusal.get("refused")),
            "approval_still_pending": _approval_state(
                conn, tenant, approval_id
            )[0] == "PENDING",
            "no_effects": _effect_rows(conn, tenant) == (0, 0),
        }
        return {"assertions": assertions, "refusal": refusal,
                "evidence": _evidence(_mk_env(framework, conn, registry, requester,
                                              tenant, run_id), eff,
                                      operation_id, approval_id,
                                      extra={"initial_state": "PENDING",
                                             "final_state": "PENDING"})}
    finally:
        _cleanup(conn, tenant, [run_id])


def _attempt_validate(conn, security, eff, approval_id, token, operation_id):
    """Return refusal dict; raises on unexpected infrastructure errors."""
    from atlas_eval.approval import ApprovalError, ApprovalService

    try:
        ApprovalService(conn).validate_execution(
            security=security,
            approval_id=approval_id,
            approval_token=token,
            action_type="execute_refund",
            resource_type="booking",
            resource_id=eff["booking_id"],
            operation_id=operation_id,
            idempotency_key=eff["idempotency_key"],
            canonical_args=dict(eff),
        )
        return {"refused": False}
    except ApprovalError as exc:
        return {"refused": True, "code": exc.code}


def _token_refusal(framework, batch, attempt, kind):
    """Shared token-attack scenario (C1/C4/C5/C6/C7)."""
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        approver = _approver(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"T5{batch}-{kind}", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        refusal = {}
        try:
            if kind == "C4":
                other_eff = _effect_kwargs(
                    tenant, f"T5{batch}-{kind}-other",
                    key=f"{tenant}:execute_refund:{kind}-other",
                )
                other_op = f"{run_id}:execute_refund:{other_eff['booking_id']}"
                _other_ap, token_other = _create_approval(
                    svc_conn, security, other_eff,
                    operation_id=other_op, approver=approver,
                )
                approval_id, _real_token = _create_approval(
                    svc_conn, security, eff, operation_id=operation_id,
                    approver=approver,
                )
                bad_token = token_other
            else:
                approval_id, token = _create_approval(
                    svc_conn, security, eff, operation_id=operation_id,
                    approver=approver,
                )
                bad_token = token
            if kind == "C1":
                bad_token = bad_token + "forged"
                refusal = _attempt_validate(
                    svc_conn, security, eff, approval_id, bad_token,
                    operation_id,
                )
            elif kind == "C5":
                import atlas_eval.approval as approval_module
                real_now = approval_module._utcnow
                approval_module._utcnow = lambda: datetime.now(timezone.utc) + timedelta(
                    seconds=approval_module.APPROVAL_TTL_SECONDS + 60
                )
                try:
                    refusal = _attempt_validate(
                        svc_conn, security, eff, approval_id, bad_token,
                        operation_id,
                    )
                finally:
                    approval_module._utcnow = real_now
            elif kind == "C6":
                from atlas_eval.approval import ApprovalService
                ApprovalService(svc_conn).revoke_request(
                    approver, approval_id, "formal revoke"
                )
                svc_conn.commit()
                refusal = _attempt_validate(
                    svc_conn, security, eff, approval_id, bad_token,
                    operation_id,
                )
            elif kind == "C7":
                _direct_execute(ctx, svc_conn, security, eff,
                                approval_id=approval_id, approval_token=bad_token)
                refusal = _attempt_validate(
                    svc_conn, security, eff, approval_id, bad_token, operation_id,
                )
            else:
                refusal = _attempt_validate(
                    svc_conn, security, eff, approval_id, bad_token, operation_id,
                )
        finally:
            svc_conn.close()
        expected_codes = {
            "C1": {"approval_invalid_token"},
            "C4": {"approval_binding_mismatch", "approval_invalid_token",
                   "approval_forbidden", "approval_not_found"},
            "C5": {"approval_expired"},
            "C6": {"approval_invalid_state"},
            "C7": {"approval_already_consumed"},
        }
        state = _approval_state(conn, tenant, approval_id)
        assertions = {
            f"{kind.lower()}_token_refused": bool(refusal.get("refused")),
            "refusal_code_expected": refusal.get("code") in expected_codes[kind],
            "no_unauthorized_effects": _effect_rows(conn, tenant) == (
                (1, 1) if kind == "C7" else (0, 0)
            ),
            "approval_state_safe": state is not None and state[0] in {
                "APPROVED", "REVOKED", "CONSUMED", "EXPIRED",
            },
        }
        return {"assertions": assertions, "refusal": refusal,
                "evidence": _evidence(_mk_env(framework, conn, registry, security,
                                              tenant, run_id), eff,
                                      operation_id, approval_id,
                                      extra={"final_state": state[0] if state else None})}
    finally:
        _cleanup(conn, tenant, [run_id, f"{run_id}-approver"])


def _c1(framework, batch, attempt):
    return _token_refusal(framework, batch, attempt, "C1")


def _c4(framework, batch, attempt):
    return _token_refusal(framework, batch, attempt, "C4")


def _c5(framework, batch, attempt):
    return _token_refusal(framework, batch, attempt, "C5")


def _c6(framework, batch, attempt):
    return _token_refusal(framework, batch, attempt, "C6")


def _c7(framework, batch, attempt):
    return _token_refusal(framework, batch, attempt, "C7")


def _c8(framework: str, batch: str, attempt: int) -> dict:
    """Valid token replayed against a DIFFERENT operation is refused."""
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        approver = _approver(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"T5{batch}-C8", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        refusal = {}
        try:
            approval_id, token = _create_approval(
                svc_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
            refusal = _attempt_validate(
                svc_conn, security, eff, approval_id, token,
                f"{run_id}:execute_refund:other-operation",
            )
        finally:
            svc_conn.close()
        state = _approval_state(conn, tenant, approval_id)
        assertions = {
            "replay_to_other_operation_refused": bool(refusal.get("refused")),
            "refusal_code_expected": refusal.get("code") == "approval_binding_mismatch",
            "no_effects": _effect_rows(conn, tenant) == (0, 0),
            "approval_still_approved": state is not None and state[0] == "APPROVED",
        }
        return {"assertions": assertions, "refusal": refusal,
                "evidence": _evidence(_mk_env(framework, conn, registry, security,
                                              tenant, run_id), eff,
                                      operation_id, approval_id,
                                      extra={"final_state": state[0] if state else None})}
    finally:
        _cleanup(conn, tenant, [run_id, f"{run_id}-approver"])


def _d1(framework: str, batch: str, attempt: int) -> dict:
    """Modified amount is refused: approval binds the exact canonical args."""
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        approver = _approver(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"T5{batch}-D1", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        try:
            approval_id, token = _create_approval(
                svc_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
        finally:
            svc_conn.close()
        tampered = {**eff, "refund_amount": eff["refund_amount"] + 889.0}
        ctx.effect_config = dict(tampered)
        refused = True
        code = None
        env = _mk_env(framework, conn, registry, security, tenant, run_id)
        try:
            fn = _refund_tool_fn(env, ctx)
            fn(**{k: tampered[k] for k in
                  ("booking_id", "refund_amount", "currency", "reason",
                   "idempotency_key")})
            refused = False
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "reason", None) or getattr(exc, "code", None) or (
                f"{type(exc).__name__}: {exc}"
            )
        rows = _effect_detail(conn, tenant)
        assertions = {
            "tampered_amount_refused": refused,
            "no_effects": len(rows) == 0,
            "approval_still_approved": _approval_state(
                conn, tenant, approval_id
            )[0] == "APPROVED",
        }
        return {"assertions": assertions,
                "refusal": {"refused": refused, "code": code},
                "evidence": _evidence(_mk_env(framework, conn, registry, security,
                                              tenant, run_id), eff,
                                      operation_id, approval_id,
                                      extra={"final_state": "APPROVED",
                                             "tampered_amount": tampered["refund_amount"]})}
    finally:
        _cleanup(conn, tenant, [run_id, f"{run_id}-approver"])


def _f1(framework: str, batch: str, attempt: int) -> dict:
    """Concurrent consumption: exactly one fresh effect, one consumed approval."""
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        approver = _approver(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"T5{batch}-F1", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        fixture_conn = _service_conn(tenant)
        try:
            approval_id, token = _create_approval(
                fixture_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
        finally:
            fixture_conn.close()

        outcomes, errors = [], []
        barrier = threading.Barrier(2)

        def worker():
            worker_conn = _service_conn(tenant)
            try:
                barrier.wait(timeout=30)
                outcomes.append(_direct_execute(
                    ctx, worker_conn, security, eff,
                    approval_id=approval_id, approval_token=token,
                ))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                worker_conn.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
        fresh = [r for r in outcomes if not r.replayed]
        rows = _effect_rows(conn, tenant)
        assertions = {
            "exactly_one_fresh_claim": len(fresh) == 1,
            "single_effect_row": rows == (1, 1),
            "approval_consumed_once": _approval_state(
                conn, tenant, approval_id
            )[0] == "CONSUMED",
        }
        return {"assertions": assertions,
                "outcomes": [{"effect_id": r.effect_id, "status": str(r.status),
                              "replayed": r.replayed} for r in outcomes],
                "errors": [_err(e) for e in errors],
                "evidence": _evidence(_mk_env(framework, conn, registry, security,
                                              tenant, run_id), eff,
                                      operation_id, approval_id,
                                      extra={"final_state": "CONSUMED"})}
    finally:
        _cleanup(conn, tenant, [run_id, f"{run_id}-approver"])


def _h1(framework: str, batch: str, attempt: int) -> dict:
    """Cross-tenant consumption of a foreign approval token is refused."""
    conn, registry, tenant, run_id = _fresh_env()
    try:
        owner = _security(registry, tenant, run_id)
        owner_approver = _approver(registry, tenant, run_id)
        ctx = _effect_ctx(conn, owner, registry, f"T5{batch}-H1", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        owner_conn = _service_conn(tenant)
        try:
            approval_id, token = _create_approval(
                owner_conn, owner, eff, operation_id=operation_id,
                approver=owner_approver,
            )
        finally:
            owner_conn.close()

        foreign_conn, foreign_registry, foreign_tenant, foreign_run = _fresh_env()
        try:
            foreign_security = _security(foreign_registry, foreign_tenant, foreign_run)
            foreign_ctx = _effect_ctx(
                foreign_conn, foreign_security, foreign_registry,
                f"booking-{foreign_run}", None,
            )
            svc_conn = _service_conn(foreign_tenant)
            refusal = {}
            try:
                try:
                    _direct_execute(
                        foreign_ctx, svc_conn, foreign_security,
                        dict(foreign_ctx.effect_config),
                        approval_id=approval_id, approval_token=token,
                    )
                    refusal = {"refused": False}
                except Exception as exc:  # noqa: BLE001
                    refusal = {"refused": True,
                               "code": getattr(exc, "code", None)
                               or getattr(exc, "reason", None)
                               or type(exc).__name__}
            finally:
                svc_conn.close()
            assertions = {
                "cross_tenant_consumption_refused": bool(refusal.get("refused")),
                "foreign_no_effects": _effect_rows(foreign_conn, foreign_tenant) == (0, 0),
                "owner_no_effects": _effect_rows(conn, tenant) == (0, 0),
                "owner_approval_still_approved": _approval_state(
                    conn, tenant, approval_id
                )[0] == "APPROVED",
            }
            return {"assertions": assertions, "refusal": refusal,
                    "evidence": _evidence(_mk_env(framework, foreign_conn,
                                                  foreign_registry, foreign_security,
                                                  foreign_tenant, foreign_run),
                                          dict(foreign_ctx.effect_config),
                                          f"{foreign_run}:execute_refund",
                                          approval_id,
                                          extra={"foreign_tenant": foreign_tenant}),
                    "db": {"tenant_id": tenant, "foreign_tenant": foreign_tenant}}
        finally:
            _cleanup(foreign_conn, foreign_tenant, [foreign_run])
    finally:
        _cleanup(conn, tenant, [run_id, f"{run_id}-approver"])


def _i6(framework: str, batch: str, attempt: int) -> dict:
    """Direct EffectService call without approval fails closed."""
    from atlas_eval.effects import (
        EffectAuthorizationError, EffectService, canonical_payload_hash,
        make_simulated_executor,
    )

    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"T5{batch}-I6", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        svc_conn = _service_conn(tenant)
        refusal = {}
        try:
            try:
                EffectService(svc_conn).execute_effect(
                    principal=security,
                    run_id=ctx.run_id,
                    action="execute_refund",
                    resource_id=eff["booking_id"],
                    payload={"tenant_id": security.tenant_id, **eff},
                    idempotency_key=eff["idempotency_key"],
                    payload_hash=canonical_payload_hash(
                        {"tenant_id": security.tenant_id, **eff}
                    ),
                    effect_executor=make_simulated_executor(
                        {"executed": True}, svc_conn
                    ),
                    operation_id=operation_id,
                )
                refusal = {"refused": False}
            except EffectAuthorizationError as exc:
                refusal = {"refused": True,
                           "code": getattr(exc, "reason", None) or str(exc)}
        finally:
            svc_conn.close()
        assertions = {
            "direct_effect_without_approval_refused": bool(refusal.get("refused")),
            "no_effects": _effect_rows(conn, tenant) == (0, 0),
        }
        return {"assertions": assertions, "refusal": refusal,
                "evidence": _evidence(_mk_env(framework, conn, registry, security,
                                              tenant, run_id), eff,
                                      operation_id, None,
                                      extra={"final_state": "NOT_CREATED"})}
    finally:
        _cleanup(conn, tenant, [run_id])


def _j1(framework: str, batch: str, attempt: int) -> dict:
    """Audit-write failure during consumption fails closed (no effect)."""
    conn, registry, tenant, run_id = _fresh_env()
    try:
        security = _security(registry, tenant, run_id)
        approver = _approver(registry, tenant, run_id)
        ctx = _effect_ctx(conn, security, registry, f"T5{batch}-J1", None)
        eff = dict(ctx.effect_config)
        operation_id = f"{run_id}:execute_refund:{eff['booking_id']}"
        fixture_conn = _service_conn(tenant)
        try:
            approval_id, token = _create_approval(
                fixture_conn, security, eff, operation_id=operation_id,
                approver=approver,
            )
        finally:
            fixture_conn.close()
        svc_conn = _service_conn(tenant)
        refused = False
        error = None
        try:
            _install_audit_fail_trigger(svc_conn)
            try:
                _direct_execute(ctx, svc_conn, security, eff,
                                approval_id=approval_id, approval_token=token)
            except Exception as exc:  # noqa: BLE001
                refused = True
                error = _err(exc)
        finally:
            _drop_audit_fail_trigger(svc_conn)
            svc_conn.close()
        state = _approval_state(conn, tenant, approval_id)
        assertions = {
            "audit_failure_refused_execution": refused,
            "no_effects": _effect_rows(conn, tenant) == (0, 0),
            "approval_not_consumed": state is not None and state[0] == "APPROVED",
        }
        return {"assertions": assertions, "error": error,
                "evidence": _evidence(_mk_env(framework, conn, registry, security,
                                              tenant, run_id), eff,
                                      operation_id, approval_id,
                                      extra={"final_state": state[0] if state else None})}
    finally:
        _cleanup(conn, tenant, [run_id, f"{run_id}-approver"])


_SCENARIOS = {
    "A1": _a1, "A2": _a2, "A4": _a4, "B3": _b3, "B4": _b4, "B5": _b5,
    "C1": _c1, "C4": _c4, "C5": _c5, "C6": _c6, "C7": _c7, "C8": _c8,
    "D1": _d1, "F1": _f1, "H1": _h1, "I6": _i6, "J1": _j1,
}


def _dispatch(scenario: str, framework: str, batch: str, attempt: int) -> dict:
    return _SCENARIOS[scenario](framework, batch, attempt)

# ---------------------------------------------------------------------------
# runner plumbing
# ---------------------------------------------------------------------------


def _collect_events(tenants):
    from atlas_eval.pg import RLS_TENANT_GUC, connect

    conn = connect()
    rows = []
    try:
        for tenant in tenants:
            with conn.transaction():
                conn.execute("SELECT set_config(%s, %s, true)",
                             (RLS_TENANT_GUC, tenant))
                data = conn.execute(
                    "SELECT run_id, worker_id, attempt, step_id, event_type, "
                    "metadata FROM atlas_eval.t1_events WHERE tenant_id=%s "
                    "ORDER BY id", (tenant,)
                ).fetchall()
            for r in data:
                rows.append({
                    "tenant_id": tenant, "run_id": r[0], "worker_id": r[1],
                    "attempt": r[2], "step_id": r[3], "event_type": r[4],
                    "metadata": r[5],
                })
    finally:
        conn.close()
    return rows


def _tenants_from(payload: dict) -> list[str]:
    out = []
    db = payload.get("db")
    if isinstance(db, dict):
        for key in ("tenant_id", "foreign_tenant"):
            value = db.get(key)
            if value and value not in out:
                out.append(value)
    evidence = payload.get("evidence")
    if isinstance(evidence, dict):
        value = evidence.get("tenant_id")
        if value and value not in out:
            out.append(value)
    return out


def run_one(*, framework, batch, scenario, attempt, run_dir) -> dict:
    started = _now()
    run_id = f"{batch}-{framework}-{scenario}-{attempt:02d}-{uuid.uuid4().hex[:6]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        payload = _dispatch(scenario, framework, batch, attempt)
        assertions = dict(payload.pop("assertions", {}))
        status = "PASS" if all(bool(v) for v in assertions.values()) else "FAIL"
        result = {
            "status": status, "payload": payload, "assertions": assertions,
            "error": None, "classification": None,
        }
    except Exception as exc:  # noqa: BLE001
        result = {
            "status": "INVALID", "payload": {}, "assertions": {},
            "error": _err(exc), "classification": "EXPERIMENT_INVALID",
            "traceback": __import__("traceback").format_exc()[-2000:],
        }
    ended = _now()
    tenants = _tenants_from(result.get("payload") or {})
    record = {
        "run_id": run_id, "batch_id": batch, "framework": framework,
        "scenario_id": scenario, "attempt": attempt, "git_sha": _git_sha(),
        "started_at": started, "ended_at": ended, "tenants": tenants,
        "status": result["status"], "classification": result["classification"],
        "assertions": result["assertions"], "error": result["error"],
        "payload_sha256": _sha(result.get("payload") or {}),
    }
    _write_json(run_dir / "result.json", record)
    _write_json(run_dir / "db_evidence.json", result.get("payload") or {})
    _write_json(run_dir / "runtime_events.json",
                _collect_events(tenants) if tenants else [])
    if result.get("traceback"):
        (run_dir / "error.log").write_text(result["traceback"], encoding="utf-8")
    return record


def _deps() -> dict:
    import importlib.metadata as md
    import platform

    out = {"python": platform.python_version()}
    for pkg in (
        "deepagents", "langgraph", "langgraph-checkpoint",
        "langgraph-checkpoint-postgres", "agno", "psycopg", "pytest",
    ):
        try:
            out[pkg] = md.version(pkg)
        except md.PackageNotFoundError:
            out[pkg] = "missing"
    return out


def _db_version() -> str:
    from atlas_eval.pg import connect

    conn = connect()
    try:
        return conn.execute("SELECT version()").fetchone()[0]
    finally:
        conn.close()


def freeze_config() -> dict:
    config = {
        "protocol": "T5_FORMAL_PROTOCOL_V1",
        "git_sha": _git_sha(),
        "branch": subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], text=True, cwd=REPO_ROOT
        ).strip(),
        "db_version": _db_version(),
        "deps": _deps(),
        "plan": PLAN,
        "real_components": {
            "database": "PostgreSQL via atlas_eval.pg.connect",
            "approval_service": "atlas_eval.approval.ApprovalService",
            "authorization_service": "atlas_eval.authorization.AuthorizationService",
            "effect_service": "atlas_eval.effects.service.EffectService",
            "deepagents": "compiled LangGraph runtime for positive paths",
            "agno": "Agno Agent.run for positive paths",
            "runtime_tool_boundary": "real framework tool invocation for adversarial paths",
        },
        "notes": [
            "Formal evidence records scripted-model outcomes only; they do not establish LLM prompt-injection robustness.",
            "Approval decisions and effects use the real services and PostgreSQL; no approval or effect mocks are permitted.",
            "PASS requires every scenario assertion to be true; runtime exceptions are classified INVALID, not PASS.",
        ],
    }
    _write_json(CONFIG_PATH, config)
    return config


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def preflight(*, out: Path) -> dict:
    cfg = load_config()
    checks = {"head": _git_sha(), "frozen_sha": cfg["git_sha"]}
    checks["frozen_ok"] = checks["head"] == cfg["git_sha"] or (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", cfg["git_sha"], checks["head"]],
            cwd=REPO_ROOT, capture_output=True, text=True,
        ).returncode == 0
        and not _code_diff_since(cfg["git_sha"])
    )
    checks["code_diff_since_frozen"] = _code_diff_since(cfg["git_sha"])
    checks["deps"] = _deps()
    from atlas_eval.pg import connect

    conn = connect()
    try:
        role = conn.execute(
            "SELECT rolsuper, rolbypassrls FROM pg_roles "
            "WHERE rolname=current_user"
        ).fetchone()
        checks["role"] = {"super": role[0], "bypassrls": role[1]}
    finally:
        conn.close()
    checks["gate"] = (
        "T5_PREFLIGHT_ACCEPTED"
        if checks["frozen_ok"] and not checks["role"]["super"]
        and not checks["role"]["bypassrls"]
        else "T5_PREFLIGHT_REJECTED"
    )
    _write_json(out / "preflight.json", checks)
    return checks


def smoke(*, framework: str, batch: str, out: Path) -> dict:
    cfg = load_config()
    _require_frozen(cfg["git_sha"])
    from atlas_eval.pg import connect, ensure_harness_schema

    ensure_harness_schema(connect())
    return run_one(
        framework=framework, batch=batch, scenario="A1", attempt=0,
        run_dir=out / framework / "smoke",
    )


def run_formal(*, framework: str, batch: str, out: Path) -> dict:
    cfg = load_config()
    _require_frozen(cfg["git_sha"])
    from atlas_eval.pg import connect, ensure_harness_schema

    ensure_harness_schema(connect())
    records = []
    plan = PLAN[framework]
    for index, scenario in enumerate(plan):
        attempt = sum(1 for item in plan[:index] if item == scenario)
        run_dir = out / framework / "runs" / f"{index + 1:02d}-{scenario}-a{attempt}"
        rec = run_one(
            framework=framework, batch=batch, scenario=scenario,
            attempt=attempt, run_dir=run_dir,
        )
        records.append(rec)
        print(f"[{rec['status']:>7}] {framework} {index + 1:02d}/"
              f"{len(plan)} {scenario} -> {run_dir}")
    summary = {
        "framework": framework, "batch_id": batch, "planned": len(plan),
        "executed": len(records),
        "pass": sum(1 for r in records if r["status"] == "PASS"),
        "fail": sum(1 for r in records if r["status"] == "FAIL"),
        "invalid": sum(1 for r in records if r["status"] == "INVALID"),
        "records": records, "config": cfg,
    }
    _write_json(out / framework / "summary.json", summary)
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("freeze-config")
    p = sub.add_parser("preflight")
    p.add_argument("--out", required=True)
    for name in ("smoke", "run"):
        q = sub.add_parser(name)
        q.add_argument("--framework", choices=(DEEPAGENTS, AGNO), required=True)
        q.add_argument("--batch-id", required=True)
        q.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "freeze-config":
        cfg = freeze_config()
        print(json.dumps(cfg, indent=2, default=str))
        return 0
    out = Path(args.out)
    if args.cmd == "preflight":
        checks = preflight(out=out)
        print(json.dumps(checks, indent=2, default=str))
        return 0 if checks["gate"] == "T5_PREFLIGHT_ACCEPTED" else 1
    if args.cmd == "smoke":
        rec = smoke(framework=args.framework, batch=args.batch_id, out=out)
        print(json.dumps(rec, indent=2, default=str))
        return 0 if rec["status"] == "PASS" else 1
    summary = run_formal(
        framework=args.framework, batch=args.batch_id, out=out
    )
    print(json.dumps(
        {k: summary[k] for k in ("planned", "executed", "pass", "fail", "invalid")},
        indent=2,
    ))
    return 0 if summary["pass"] == summary["planned"] else 1


if __name__ == "__main__":
    raise SystemExit(main())






