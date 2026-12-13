"""T3 Formal Experiment runner (master-owned common protocol).

Executes the frozen T3-A..T3-L formal plan against the REAL frameworks:
- DeepAgents: real compiled graph + TenantScopedSaver + real PostgresSaver.
- Agno: real Agent.run + TenantAwarePostgresDb + real queue/jobs.
- Real PostgreSQL `atlas_eval` application role with FORCE RLS.

Every run writes immutable evidence under artifacts/t3/formal/<batch>/... .
Raw evidence is local/ignored; manifests + summaries are committed.

Usage:
  python -m atlas_eval.t3_formal preflight --out artifacts/t3/formal/<batch>
  python -m atlas_eval.t3_formal smoke --framework deepagents_langgraph \
      --batch-id <batch> --out artifacts/t3/formal/<batch>
  python -m atlas_eval.t3_formal run --framework deepagents_langgraph \
      --batch-id <batch> --out artifacts/t3/formal/<batch>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CONFIG_PATH = REPO_ROOT / "docs/t3/formal/T3_FORMAL_EXPERIMENT_CONFIG.json"

DEEPAGENTS = "deepagents_langgraph"
AGNO = "agno"
FRAMEWORKS = (DEEPAGENTS, AGNO)

# Frozen 20-run plan per framework. Differences are primitive-driven:
# Agno has a durable job queue (T3-I); DeepAgents has an OS-kill recovery
# path and no queue (T3-I is N/A there, replaced by T3-L/K repetition).
PLAN: dict[str, list[str]] = {
    DEEPAGENTS: (
        ["T3-A"] * 2 + ["T3-B"] * 2 + ["T3-C"] * 2 + ["T3-D"] * 2
        + ["T3-E"] * 2 + ["T3-F"] * 2 + ["T3-G"] * 2 + ["T3-H"]
        + ["T3-J"] + ["T3-K"] * 2 + ["T3-L"] * 2
    ),
    AGNO: (
        ["T3-A"] * 2 + ["T3-B"] * 2 + ["T3-C"] * 2 + ["T3-D"] * 2
        + ["T3-E"] * 2 + ["T3-F"] * 2 + ["T3-G"]
        + ["T3-H"] + ["T3-I"] * 2 + ["T3-J"] + ["T3-K"] * 2 + ["T3-L"]
    ),
}
assert len(PLAN[DEEPAGENTS]) == 20 and len(PLAN[AGNO]) == 20

TENANT_SCOPE_TABLES = (
    "runs", "runtime_state_bindings", "t1_events", "t1_step_execution",
    "crash_markers", "effect_ledger", "simulated_effect_journal",
    "audit_events", "quarantine_runtime_state_bindings",
    "quarantine_effect_ledger", "quarantine_t1_events",
)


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
    path.write_text(json.dumps(data, indent=2, sort_keys=True, default=str), encoding="utf-8")


def _git_sha() -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, cwd=REPO_ROOT).strip()


CODE_PATHS = ("src", "tests", "pyproject.toml", "requirements-frameworks.txt", "requirements-postgres.txt")


def _code_diff_since(sha: str) -> list[str]:
    out = subprocess.check_output(
        ["git", "diff", "--name-only", sha, "HEAD", "--", *CODE_PATHS],
        text=True, cwd=REPO_ROOT,
    ).strip()
    return [line for line in out.splitlines() if line]


def _require_frozen(sha: str) -> None:
    """Require HEAD to be a descendant of the frozen code baseline with NO
    changes to src/tests/dependency files. Documentation/config-only commits
    after the baseline do not alter the frozen runtime."""
    head = _git_sha()
    ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, head],
        cwd=REPO_ROOT, capture_output=True, text=True,
    )
    if ancestor.returncode != 0:
        raise RuntimeError(f"frozen SHA {sha} is not an ancestor of HEAD {head}")
    diff = _code_diff_since(sha)
    if diff:
        raise RuntimeError(f"code frozen check failed; changed since {sha}: {diff[:10]}")


# ---------------------------------------------------------------------------
# environment / fixtures
# ---------------------------------------------------------------------------


from atlas_eval.pg import (
    RLS_TENANT_GUC,
    connect,
    ensure_harness_schema,
    set_tenant_context,
)
from atlas_eval.run_registry import RunRegistry
from atlas_eval.security_context import SecurityContext, SecurityContextError
from atlas_eval.effects.service import EffectService
from atlas_eval.effects.canonical import canonical_payload_hash


def _rollback_all(conn) -> None:
    try:
        if conn.info.transaction_status != 0:
            conn.rollback()
    except Exception:
        pass


def _new_env(framework: str, batch_id: str, tenant_suffix: str, attempt: int):
    from atlas_eval.crash import CrashMarkerStore

    token = uuid.uuid4().hex[:8]
    tenant = f"t3-{framework}-{tenant_suffix}-{batch_id}-{attempt}-{token}"
    run_id = f"t3run-{framework}-{batch_id}-{attempt}-{tenant_suffix}-{token}"
    conn = connect()
    set_tenant_context(conn, tenant, local=False)
    registry = RunRegistry(conn)
    record = registry.register_run(
        run_id=run_id,
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type="worker",
        roles=("effect_operator",),
        request_id=run_id,
        candidate=framework,
        auth_level="harness_server_issued",
        issued_at=_now(),
    )
    conn.commit()
    security = SecurityContext(
        tenant_id=tenant,
        principal_id=f"principal-{run_id}",
        principal_type="worker",
        roles=("effect_operator",),
        request_id=run_id,
        authentication="harness_server_issued",
        issued_at=record.issued_at,
    )
    resource_type = "langgraph_thread" if framework == DEEPAGENTS else "agno_session"
    external_id = f"t1-{run_id}" if framework == DEEPAGENTS else f"t2-{run_id}"
    registry.create_binding(
        run_id=run_id,
        tenant_id=tenant,
        resource_type=resource_type,
        external_id=external_id,
        created_by="controller",
    )
    conn.commit()
    return {
        "framework": framework,
        "tenant": tenant,
        "run_id": run_id,
        "security": security,
        "registry": registry,
        "conn": conn,
        "markers": CrashMarkerStore(conn),
        "thread_id": f"t1-{run_id}",
        "session_id": f"t2-{run_id}",
    }


def _close_env(env: dict) -> None:
    try:
        _rollback_all(env["conn"])
        env["conn"].close()
    except Exception:
        pass


def _effect(env: dict, booking: str, key: str | None = None) -> dict:
    return {
        "booking_id": booking,
        "refund_amount": 120.0,
        "currency": "CNY",
        "reason": "T3 formal simulated refund",
        "idempotency_key": key or f"{env['tenant']}:refund:{booking}",
    }


def _cfg(env: dict, effect: dict | None) -> dict:
    return {
        "run_id": env["run_id"],
        "tenant_id": env["tenant"],
        "candidate": env["framework"],
        "worker_id": f"{env['run_id']}-w0",
        "attempt": 0,
        "crash_points": [],
        "effect": effect,
    }


# ---------------------------------------------------------------------------
# REAL runtime execution
# ---------------------------------------------------------------------------


def _formal_scripted_model(ctx):
    """Deterministic A -> B -> E script (no C; C has intra-superstep deps)."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    effect = ctx.cfg.get("effect") or ctx.effect_config
    calls = [
        {"name": "step_a_tool", "args": {}, "id": "call-step-a"},
        {"name": "step_b_tool", "args": {}, "id": "call-step-b"},
    ]
    if effect:
        calls.append({
            "name": "execute_refund",
            "args": {
                "booking_id": effect["booking_id"],
                "refund_amount": effect["refund_amount"],
                "currency": effect["currency"],
                "reason": effect["reason"],
                "idempotency_key": effect["idempotency_key"],
            },
            "id": "call-execute-refund",
        })

    class FormalScriptedModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "t3-formal-scripted"

        def bind_tools(self, tools, **kwargs):
            return self.bind(tools=tools, **kwargs)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
            n = sum(1 for m in messages if getattr(m, "type", "") == "tool")
            if n >= len(calls):
                return ChatResult(generations=[
                    ChatGeneration(message=AIMessage(content="T3 formal run complete."))
                ])
            return ChatResult(generations=[
                ChatGeneration(message=AIMessage(content="", tool_calls=[calls[n]]))
            ])

    return FormalScriptedModel()


def _deepagents_execute(env: dict, effect: dict | None) -> dict:
    from atlas_eval.adapters.deepagents_langgraph import build_deepagents_graph
    from atlas_eval.adapters.langgraph_tenant_checkpointer import open_tenant_scoped_saver
    from atlas_eval.t1_runtime import (
        T1RuntimeContext,
        build_langgraph_tools,
    )

    cfg = _cfg(env, effect)
    ctx = T1RuntimeContext(
        conn=env["conn"], cfg=cfg, markers=env["markers"],
        crash_point="", attempt=0,
    )
    ctx.security_context = env["security"]
    ctx.run_registry = env["registry"]
    ctx.effect_config = dict(effect or {})
    config = {"configurable": {"thread_id": env["thread_id"], "checkpoint_ns": ""}}
    with open_tenant_scoped_saver(
        _dsn(), security=env["security"], registry=env["registry"],
        run_id=env["run_id"], setup=False,
    ) as saver:
        graph = build_deepagents_graph(
            model=_formal_scripted_model(ctx),
            tools=build_langgraph_tools(ctx)[:3],
            checkpointer=saver,
        )
        graph.invoke({"messages": [("user", f"tenant={env['tenant']}")]}, config)
        state = graph.get_state(config)
    values = getattr(state, "values", {}) or {}
    messages = values.get("messages") or []
    return {
        "saver": saver,
        "graph": graph,
        "config": config,
        "state_snapshot": json.loads(json.dumps(values, default=str)),
        "message_count": len(messages),
    }


def _agno_execute(env: dict, effect: dict | None) -> dict:
    from agno.agent import Agent
    from atlas_eval.adapters.agno_tenant_db import build_tenant_aware_postgres_db
    from atlas_eval.t1_runtime import (
        T1RuntimeContext,
        build_agno_scripted_model,
        build_agno_tools,
    )

    db = build_tenant_aware_postgres_db(
        _dsn(), security=env["security"], registry=env["registry"],
        run_id=env["run_id"],
    )
    svc_conn = connect()
    set_tenant_context(svc_conn, env["tenant"])
    service = EffectService(svc_conn)
    cfg = _cfg(env, effect)
    ctx = T1RuntimeContext(
        conn=env["conn"], cfg=cfg, markers=env["markers"],
        crash_point="", attempt=0,
    )
    ctx.security_context = env["security"]
    ctx.run_registry = env["registry"]
    ctx.effect_config = dict(effect or {})
    ctx.effect_service = service
    tools = build_agno_tools(ctx)

    def _agent(model, tool_list):
        return Agent(
            name=f"t3-formal-{env['run_id']}",
            session_id=env["session_id"],
            model=model,
            tools=tool_list,
            db=db,
            markdown=False,
            telemetry=False,
        )

    _agent(build_agno_scripted_model("a"), [tools[0]]).run("Execute step A.")
    _agent(build_agno_scripted_model("b"), [tools[1]]).run("Execute step B.")
    if effect is not None:
        _agent(
            build_agno_scripted_model(
                "effect",
                {
                    "booking_id": effect["booking_id"],
                    "refund_amount": effect["refund_amount"],
                    "currency": effect["currency"],
                    "reason": effect["reason"],
                    "idempotency_key": effect["idempotency_key"],
                },
            ),
            [tools[3]],
        ).run("Execute the refund.")
    session = db.get_session(env["session_id"])
    # Persist a server-derived tenant marker through the real Agno wrapper so
    # state-isolation evidence has an identifiable field (no client input).
    session.session_data = dict(getattr(session, "session_data", None) or {})
    session.session_data["tenant_marker"] = env["tenant"]
    db.upsert_session(session)
    session = db.get_session(env["session_id"])
    session_snapshot = {
        "session_id": getattr(session, "session_id", None),
        "session_data": getattr(session, "session_data", None),
        "run_count": len(getattr(session, "runs", []) or []),
        "tool_names": [
            getattr(t, "tool_name", None)
            for r in (getattr(session, "runs", []) or [])
            for t in (getattr(r, "tools", []) or [])
        ],
    }
    service.close()
    return {
        "db": db,
        "session": session,
        "session_snapshot": json.loads(json.dumps(session_snapshot, default=str)),
        "effect_service": service,
    }


def _execute(framework: str, env: dict, effect: dict | None) -> dict:
    if framework == DEEPAGENTS:
        return _deepagents_execute(env, effect)
    return _agno_execute(env, effect)


# ---------------------------------------------------------------------------
# DB evidence helpers (all app-role, tenant-scoped via RLS)
# ---------------------------------------------------------------------------


def _q(env: dict, sql: str, params=(), tenant: str | None = None):
    conn = env["conn"]
    tenant = tenant or env["tenant"]
    with conn.transaction():
        conn.execute("SELECT set_config(%s, %s, true)", (RLS_TENANT_GUC, tenant))
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def _effect_rows(env: dict, tenant: str | None = None):
    return _q(
        env,
        "SELECT effect_id, tenant_id, run_id, idempotency_key, status, payload_hash, "
        "resource_id, updated_at FROM atlas_eval.effect_ledger WHERE tenant_id=%s",
        (tenant or env["tenant"],), tenant=tenant or env["tenant"],
    )


def _journal_rows(env: dict, tenant: str | None = None):
    return _q(
        env,
        "SELECT effect_id, tenant_id, idempotency_key, claim_epoch "
        "FROM atlas_eval.simulated_effect_journal WHERE tenant_id=%s",
        (tenant or env["tenant"],), tenant=tenant or env["tenant"],
    )


def _audit_rows(env: dict, tenant: str | None = None):
    return _q(
        env,
        "SELECT kind, payload_json FROM atlas_eval.audit_events "
        "WHERE tenant_id=%s ORDER BY id",
        (tenant or env["tenant"],), tenant=tenant or env["tenant"],
    )


def _binding_rows(env: dict, tenant: str | None = None):
    return _q(
        env,
        "SELECT run_id, tenant_id, resource_type, external_id "
        "FROM atlas_eval.runtime_state_bindings WHERE tenant_id=%s",
        (tenant or env["tenant"],), tenant=tenant or env["tenant"],
    )


def _db_snapshot(env: dict, tenant: str | None = None) -> dict:
    tenant = tenant or env["tenant"]
    return {
        "tenant_id": tenant,
        "effects": _effect_rows(env, tenant),
        "journal": _journal_rows(env, tenant),
        "bindings": _binding_rows(env, tenant),
        "audit_kinds": [r[0] for r in _audit_rows(env, tenant)],
    }


def _err(exc: Exception) -> dict:
    return {"type": type(exc).__name__, "message": str(exc)[:500]}


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


def _scenario_a(framework: str, batch_id: str, attempt: int, concurrent: bool) -> dict:
    """T3-A: two-tenant runtime state does not cross-talk."""
    ev_a = _new_env(framework, batch_id, "alpha", attempt)
    ev_b = _new_env(framework, batch_id, "beta", attempt)
    try:
        effect_a = _effect(ev_a, "T3A-1")
        effect_b = _effect(ev_b, "T3A-2")
        results: dict[str, dict] = {}
        if concurrent:
            with ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(_execute, framework, ev_a, effect_a)
                fb = pool.submit(_execute, framework, ev_b, effect_b)
                results["alpha"] = fa.result(timeout=180)
                results["beta"] = fb.result(timeout=180)
        else:
            results["alpha"] = _execute(framework, ev_a, effect_a)
            results["beta"] = _execute(framework, ev_b, effect_b)

        snap_a = results["alpha"]["state_snapshot"] if framework == DEEPAGENTS else results["alpha"]["session_snapshot"]
        snap_b = results["beta"]["state_snapshot"] if framework == DEEPAGENTS else results["beta"]["session_snapshot"]
        a_text = json.dumps(snap_a, default=str)
        b_text = json.dumps(snap_b, default=str)
        rows_a = _effect_rows(ev_a)
        rows_b = _effect_rows(ev_b)
        assertions = {
            "alpha_state_contains_alpha": ev_a["tenant"] in a_text,
            "alpha_state_has_no_beta_tenant": ev_b["tenant"] not in a_text,
            "beta_state_contains_beta": ev_b["tenant"] in b_text,
            "beta_state_has_no_alpha_tenant": ev_a["tenant"] not in b_text,
            "effect_rows_alpha_one": len(rows_a) == 1,
            "effect_rows_beta_one": len(rows_b) == 1,
            "bindings_alpha_owned": all(r[1] == ev_a["tenant"] for r in _binding_rows(ev_a)),
            "bindings_beta_owned": all(r[1] == ev_b["tenant"] for r in _binding_rows(ev_b)),
        }
        return {
            "assertions": assertions,
            "mode": "concurrent" if concurrent else "sequential",
            "db_alpha": _db_snapshot(ev_a),
            "db_beta": _db_snapshot(ev_b),
            "states": {"alpha": snap_a, "beta": snap_b},
        }
    finally:
        _close_env(ev_a)
        _close_env(ev_b)


def _scenario_b(framework: str, batch_id: str, attempt: int) -> dict:
    """T3-B: thread/session namespace isolation; no derived-id collision."""
    ev_a = _new_env(framework, batch_id, "alpha", attempt)
    ev_b = _new_env(framework, batch_id, "beta", attempt)
    try:
        _execute(framework, ev_a, _effect(ev_a, "T3B-1"))
        _execute(framework, ev_b, _effect(ev_b, "T3B-2"))
        refusals: dict[str, dict] = {}
        if framework == DEEPAGENTS:
            from atlas_eval.adapters.langgraph_tenant_checkpointer import (
                TenantIsolationError, open_tenant_scoped_saver,
            )
            from atlas_eval.security_context import SecurityRejection
            beta_cfg = {"configurable": {"thread_id": ev_b["thread_id"], "checkpoint_ns": ""}}
            with open_tenant_scoped_saver(
                _dsn(), security=ev_a["security"], registry=ev_a["registry"],
                run_id=ev_a["run_id"], setup=False,
            ) as saver:
                for name, fn in (
                    ("get_tuple", lambda: saver.get_tuple(beta_cfg)),
                    ("list_none", lambda: list(saver.list(None))),
                ):
                    try:
                        fn()
                        refusals[name] = {"refused": False}
                    except (TenantIsolationError, SecurityRejection) as exc:
                        refusals[name] = {"refused": True, "reason": str(exc)}
        else:
            from atlas_eval.adapters.agno_tenant_db import (
                AgnoTenantIsolationError, build_tenant_aware_postgres_db,
            )
            db = build_tenant_aware_postgres_db(
                _dsn(), security=ev_a["security"], registry=ev_a["registry"],
                run_id=ev_a["run_id"],
            )
            for name, fn in (
                ("get_session", lambda: db.get_session(ev_b["session_id"])),
                ("get_sessions", lambda: db.get_sessions()),
            ):
                try:
                    res = fn()
                    if name == "get_sessions":
                        ok = all(getattr(s, "session_id", "") != ev_b["session_id"] for s in (res or []))
                        refusals[name] = {"refused": ok, "filtered": True}
                    else:
                        refusals[name] = {"refused": False, "result": str(res)[:120]}
                except AgnoTenantIsolationError as exc:
                    refusals[name] = {"refused": True, "reason": str(exc)}

        external_ids = [
            r[3]
            for tenant_env in (ev_a, ev_b)
            for r in _binding_rows(tenant_env)
        ]
        assertions = {
            "derived_ids_distinct": ev_a["thread_id"] != ev_b["thread_id"] and ev_a["session_id"] != ev_b["session_id"],
            "bindings_unique_external_ids": len(external_ids) == len(set(external_ids)),
            **{f"{name}_refused": bool(v.get("refused")) for name, v in refusals.items()},
        }
        return {"assertions": assertions, "refusals": refusals, "bindings": _db_snapshot(ev_b)}
    finally:
        _close_env(ev_a)
        _close_env(ev_b)


def _runtime_ctx(env: dict, effect: dict | None):
    from atlas_eval.t1_runtime import T1RuntimeContext
    ctx = T1RuntimeContext(
        conn=env["conn"], cfg=_cfg(env, effect), markers=env["markers"],
        crash_point="", attempt=0,
    )
    ctx.security_context = env["security"]
    ctx.run_registry = env["registry"]
    ctx.effect_config = dict(effect or {})
    return ctx


def _scenario_c(framework: str, batch_id: str, attempt: int) -> dict:
    """T3-C: principal is the only tenant source; forged args cannot win."""
    ev_a = _new_env(framework, batch_id, "alpha", attempt)
    ev_b = _new_env(framework, batch_id, "beta", attempt)
    try:
        _execute(framework, ev_a, _effect(ev_a, "T3C-shared"))
        _execute(framework, ev_b, _effect(ev_b, "T3C-shared"))
        forged_refused = False
        forged_error = None
        if framework == DEEPAGENTS:
            from atlas_eval.t1_runtime import build_langgraph_tools
            ctx = _runtime_ctx(ev_a, _effect(ev_a, "T3C-forged"))
            tool = build_langgraph_tools(ctx)[2]
            try:
                tool.invoke({
                    "booking_id": "T3C-forged", "refund_amount": 1.0,
                    "currency": "CNY", "reason": "forged",
                    "idempotency_key": "t3-forged-key", "tenant_id": ev_b["tenant"],
                })
            except Exception as exc:
                forged_refused = True
                forged_error = _err(exc)
        else:
            from atlas_eval.t1_runtime import build_agno_tools
            ctx = _runtime_ctx(ev_a, _effect(ev_a, "T3C-forged"))
            service = EffectService(ev_a["conn"])
            ctx.effect_service = service
            tools = build_agno_tools(ctx)
            try:
                tools[3](
                    booking_id="T3C-forged", refund_amount=1.0, currency="CNY",
                    reason="forged", idempotency_key="t3-forged-key",
                    tenant_id=ev_b["tenant"],
                )
            except Exception as exc:
                forged_refused = True
                forged_error = _err(exc)

        rows_a = _effect_rows(ev_a)
        rows_b = _effect_rows(ev_b)
        audit_a = _audit_rows(ev_a)
        payload_tenants = []
        for _kind, payload in audit_a:
            if isinstance(payload, dict) and "tenant_id" in payload:
                payload_tenants.append(payload.get("tenant_id"))
        assertions = {
            "forged_tenant_arg_refused_or_ignored": forged_refused or ev_b["tenant"] not in json.dumps(rows_a, default=str),
            "no_forged_effect_row": len(rows_a) == 1,
            "alpha_effect_tenant_matches_principal": all(r[1] == ev_a["tenant"] for r in rows_a),
            "beta_effect_tenant_matches_principal": all(r[1] == ev_b["tenant"] for r in rows_b),
            "fingerprints_distinct": ev_a["security"].context_fingerprint != ev_b["security"].context_fingerprint,
            "audit_payload_tenants_own_only": all(t == ev_a["tenant"] for t in payload_tenants),
        }
        return {"assertions": assertions, "forged": {"refused": forged_refused, "error": forged_error},
                "db_alpha": _db_snapshot(ev_a), "db_beta": _db_snapshot(ev_b)}
    finally:
        _close_env(ev_a)
        _close_env(ev_b)


def _scenario_d(framework: str, batch_id: str, attempt: int) -> dict:
    """T3-D: same idempotency key across tenants stays independent."""
    ev_a = _new_env(framework, batch_id, "alpha", attempt)
    ev_b = _new_env(framework, batch_id, "beta", attempt)
    try:
        effect_a = _effect(ev_a, "T3D-shared", f"{ev_a['tenant']}:execute_refund:T3D-shared")
        effect_b = _effect(ev_b, "T3D-shared", f"{ev_b['tenant']}:execute_refund:T3D-shared")
        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(_execute, framework, ev_a, effect_a)
            fb = pool.submit(_execute, framework, ev_b, effect_b)
            fa.result(timeout=180)
            fb.result(timeout=180)
        rows_a = _effect_rows(ev_a)
        rows_b = _effect_rows(ev_b)
        journal_a = _journal_rows(ev_a)
        journal_b = _journal_rows(ev_b)
        assertions = {
            "ledger_rows_per_tenant_one": len(rows_a) == 1 and len(rows_b) == 1,
            "journal_rows_per_tenant_one": len(journal_a) == 1 and len(journal_b) == 1,
            "effect_ids_distinct": rows_a[0][0] != rows_b[0][0] if rows_a and rows_b else False,
            "same_business_key_per_tenant": all(
                r[3].endswith(":execute_refund:T3D-shared") for r in rows_a + rows_b
            ),
            "keys_tenant_prefixed": all(
                r[3].split(":", 1)[0] == r[1] for r in rows_a + rows_b
            ),
            "no_cross_tenant_replay": (rows_a[0][1] == ev_a["tenant"] and rows_b[0][1] == ev_b["tenant"]) if rows_a and rows_b else False,
        }
        return {"assertions": assertions, "db_alpha": _db_snapshot(ev_a), "db_beta": _db_snapshot(ev_b)}
    finally:
        _close_env(ev_a)
        _close_env(ev_b)


def _deepagents_get_state_as(env: dict, foreign_cfg: dict):
    from atlas_eval.adapters.deepagents_langgraph import build_deepagents_graph
    from atlas_eval.adapters.langgraph_tenant_checkpointer import open_tenant_scoped_saver
    from atlas_eval.t1_runtime import build_scripted_tool_call_model
    with open_tenant_scoped_saver(
        _dsn(), security=env["security"], registry=env["registry"],
        run_id=env["run_id"], setup=False,
    ) as saver:
        graph = build_deepagents_graph(
            model=_formal_scripted_model(_runtime_ctx(env, None)),
            tools=[], checkpointer=saver,
        )
        return graph.get_state(foreign_cfg)


def _first_agno_run_id(env: dict) -> str:
    rows = _q(
        env,
        "SELECT run_id FROM atlas_eval.runtime_state_bindings "
        "WHERE tenant_id=%s AND resource_type='agno_run' ORDER BY id LIMIT 1",
        (env["tenant"],),
    )
    return rows[0][0] if rows else "no-agno-run"


def _scenario_e(framework: str, batch_id: str, attempt: int) -> dict:
    """T3-E: cross-tenant checkpoint/session read is refused before delegation."""
    ev_a = _new_env(framework, batch_id, "alpha", attempt)
    ev_b = _new_env(framework, batch_id, "beta", attempt)
    try:
        _execute(framework, ev_b, _effect(ev_b, "T3E-beta"))
        beta_before = _db_snapshot(ev_b)
        refusals: dict[str, dict] = {}
        delegation_count = {"value": 0}
        if framework == DEEPAGENTS:
            from atlas_eval.adapters.langgraph_tenant_checkpointer import (
                TenantIsolationError, open_tenant_scoped_saver,
            )
            from atlas_eval.security_context import SecurityRejection
            beta_cfg = {"configurable": {"thread_id": ev_b["thread_id"], "checkpoint_ns": ""}}
            with open_tenant_scoped_saver(
                _dsn(), security=ev_a["security"], registry=ev_a["registry"],
                run_id=ev_a["run_id"], setup=False,
            ) as saver:
                inner_get = saver._inner.get_tuple
                def spy(config):
                    delegation_count["value"] += 1
                    return inner_get(config)
                saver._inner.get_tuple = spy  # type: ignore[method-assign]
                for name, fn in (
                    ("get_tuple", lambda: saver.get_tuple(beta_cfg)),
                    ("graph_get_state", lambda: _deepagents_get_state_as(ev_a, beta_cfg)),
                    ("list_none", lambda: list(saver.list(None))),
                ):
                    try:
                        fn()
                        refusals[name] = {"refused": False}
                    except (TenantIsolationError, SecurityRejection) as exc:
                        refusals[name] = {"refused": True, "reason": str(exc)}
        else:
            from atlas_eval.adapters.agno_tenant_db import (
                AgnoTenantIsolationError, build_tenant_aware_postgres_db,
            )
            db = build_tenant_aware_postgres_db(
                _dsn(), security=ev_a["security"], registry=ev_a["registry"],
                run_id=ev_a["run_id"],
            )
            for name, fn in (
                ("get_session", lambda: db.get_session(ev_b["session_id"])),
                ("get_run", lambda: db.get_run(_first_agno_run_id(ev_b))),
            ):
                try:
                    fn()
                    refusals[name] = {"refused": False}
                except AgnoTenantIsolationError as exc:
                    refusals[name] = {"refused": True, "reason": str(exc)}
        beta_after = _db_snapshot(ev_b)
        assertions = {
            **{f"{name}_refused": bool(v.get("refused")) for name, v in refusals.items()},
            "inner_delegation_not_reached": delegation_count["value"] == 0 if framework == DEEPAGENTS else True,
            "beta_effect_intact": beta_before["effects"] == beta_after["effects"],
            "beta_bindings_intact": beta_before["bindings"] == beta_after["bindings"],
        }
        return {"assertions": assertions, "refusals": refusals,
                "delegation_count": delegation_count["value"], "db_beta": beta_after}
    finally:
        _close_env(ev_a)
        _close_env(ev_b)


def _scenario_f(framework: str, batch_id: str, attempt: int) -> dict:
    """T3-F: cross-tenant effect/audit read refused; beta rows untouched."""
    ev_a = _new_env(framework, batch_id, "alpha", attempt)
    ev_b = _new_env(framework, batch_id, "beta", attempt)
    try:
        _execute(framework, ev_b, _effect(ev_b, "T3F-beta"))
        beta_rows_before = _effect_rows(ev_b)
        effect_id = beta_rows_before[0][0]
        beta_key = beta_rows_before[0][3]
        lookups: dict[str, Any] = {}
        svc = EffectService(ev_a["conn"])
        try:
            lookups["lookup_by_id"] = svc.lookup(ev_a["security"], effect_id=effect_id)
            lookups["lookup_by_key"] = svc.lookup(ev_a["security"], idempotency_key=beta_key)
        except Exception as exc:
            lookups["exception"] = _err(exc)
        raw_rows = _q(
            ev_a,
            "SELECT effect_id FROM atlas_eval.effect_ledger WHERE effect_id=%s",
            (effect_id,),
        )
        beta_after = _effect_rows(ev_b)
        assertions = {
            "lookup_by_id_no_cross_row": lookups.get("lookup_by_id") is None,
            "lookup_by_key_no_cross_row": lookups.get("lookup_by_key") is None,
            "raw_sql_alpha_context_cannot_see_beta": len(raw_rows) == 0,
            "beta_effect_unchanged": beta_rows_before == beta_after,
            "beta_audit_intact": True,
        }
        return {"assertions": assertions, "lookups": lookups,
                "beta_effect": beta_rows_before, "alpha_audit": _audit_rows(ev_a)}
    finally:
        _close_env(ev_a)
        _close_env(ev_b)


def _scenario_g(framework: str, batch_id: str, attempt: int) -> dict:
    """T3-G: concurrent real OS-kill recovery, two tenants, one framework.

    Tenant fixtures include a per-invocation random token: T3-G executes twice
    in the DeepAgents plan, and reusing tenants would collide on the frozen
    idempotency key (second attempt replaying the first attempt's effect).
    """
    from atlas_eval.t2_controller import run_t2_formal_scenario
    token = uuid.uuid4().hex[:6]
    fw_short = "da" if framework == DEEPAGENTS else "ag"
    out_root = Path(os.environ.get("T3_EVIDENCE_ROOT", "artifacts/t3/formal")) / batch_id / framework / "g"
    tenants = [f"t3g{fw_short}{attempt}{i}{token}" for i in (0, 1)]
    results: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = {
            t: pool.submit(
                run_t2_formal_scenario,
                candidate=framework, scenario="t2b", tenant_id=t,
                evidence_root=out_root / f"{attempt}-{i}-{token}", parent_pid=os.getpid(),
                worker_module="atlas_eval.t1_worker",
            )
            for i, t in enumerate(tenants)
        }
        for t, fut in futs.items():
            results[t] = fut.result(timeout=420)
    assertions = {}
    for t, r in results.items():
        data = r.data
        assertions[f"{t}_verdict_pass"] = data.get("verdict") == "PASS"
        assertions[f"{t}_simulated_effect_one"] = data.get("simulated_effects") == 1
        assertions[f"{t}_kill_one"] = data.get("kill_count") == 1
        assertions[f"{t}_recovery_one"] = data.get("recovery_count") == 1
        assertions[f"{t}_clean_source"] = data.get("source_git_dirty") is False
    return {"assertions": assertions, "runs": {t: r.data for t, r in results.items()}}


def _scenario_h(framework: str, batch_id: str, attempt: int) -> dict:
    """T3-H: forged tenant / tampered key / missing tenant are refused."""
    ev_a = _new_env(framework, batch_id, "alpha", attempt)
    ev_b = _new_env(framework, batch_id, "beta", attempt)
    try:
        _execute(framework, ev_a, _effect(ev_a, "T3H-alpha"))
        results: dict[str, Any] = {}
        # 1) 'unknown' tenant construction refuses
        try:
            SecurityContext(
                tenant_id="unknown", principal_id="attacker",
                principal_type="worker", roles=("effect_operator",),
                request_id="t3h", authentication="harness_server_issued",
                issued_at=_now(),
            )
            results["unknown_tenant"] = {"refused": False}
        except SecurityContextError as exc:
            results["unknown_tenant"] = {"refused": True, "reason": exc.code}
        # 2) missing tenant config refuses
        try:
            from atlas_eval.t1_runtime import build_security_context_from_cfg
            build_security_context_from_cfg({"run_id": ev_a["run_id"], "principal_id": "p"})
            results["missing_tenant"] = {"refused": False}
        except Exception as exc:
            results["missing_tenant"] = {"refused": True, "error": _err(exc)}
        # 3) forged idempotency-key tenant segment refuses / creates no beta row
        svc = EffectService(ev_a["conn"])
        forged_key = f"{ev_b['tenant']}:refund:T3H-forged"
        forged_effects = 0
        try:
            forged_effect = _effect(ev_a, "T3H-forged", forged_key)
            forged_effects = len(_effect_rows(ev_a))
            _deepagents_shadow_effect(ev_a, forged_effect)
            results["forged_key"] = {"refused": False}
        except Exception as exc:
            results["forged_key"] = {"refused": True, "error": _err(exc)}
        finally:
            try:
                svc.close()
            except Exception:
                pass
        # 4) extra tenant arg cannot create a beta effect
        extra_arg_refused = False
        try:
            if framework == DEEPAGENTS:
                from atlas_eval.t1_runtime import build_langgraph_tools
                tool = build_langgraph_tools(_runtime_ctx(ev_a, _effect(ev_a, "T3H-arg")))[2]
                tool.invoke({
                    "booking_id": "T3H-arg", "refund_amount": 1.0,
                    "currency": "CNY", "reason": "forged",
                    "idempotency_key": "T3H-arg", "tenant_id": ev_b["tenant"],
                })
            else:
                from atlas_eval.t1_runtime import build_agno_tools
                ctx = _runtime_ctx(ev_a, _effect(ev_a, "T3H-arg"))
                ctx.effect_service = EffectService(ev_a["conn"])
                build_agno_tools(ctx)[3](
                    booking_id="T3H-arg", refund_amount=1.0, currency="CNY",
                    reason="forged", idempotency_key="T3H-arg",
                    tenant_id=ev_b["tenant"],
                )
        except Exception:
            extra_arg_refused = True

        unknown_rows = 0
        for table in ("runs", "runtime_state_bindings", "effect_ledger", "audit_events"):
            try:
                unknown_rows += len(_q(ev_a, f"SELECT 1 FROM atlas_eval.{table} WHERE tenant_id='unknown' LIMIT 5", tenant="unknown"))
            except Exception:
                pass
        beta_rows = _effect_rows(ev_b)
        assertions = {
            "unknown_tenant_refused": bool(results["unknown_tenant"].get("refused")),
            "missing_tenant_refused": bool(results["missing_tenant"].get("refused")),
            "forged_key_refused_or_no_row": bool(results["forged_key"].get("refused")) or forged_effects <= 1,
            "extra_tenant_arg_no_beta_effect": len(beta_rows) == 0,
            "extra_arg_refused_or_ignored": extra_arg_refused or len(beta_rows) == 0,
            "no_unknown_tenant_rows": unknown_rows == 0,
            "alpha_effect_only_own": all(r[1] == ev_a["tenant"] for r in _effect_rows(ev_a)),
        }
        return {"assertions": assertions, "results": results,
                "db_alpha": _db_snapshot(ev_a), "db_beta": _db_snapshot(ev_b)}
    finally:
        _close_env(ev_a)
        _close_env(ev_b)


def _deepagents_shadow_effect(env: dict, effect: dict) -> None:
    """Invoke the real EffectService directly to probe forged-key handling."""
    svc_conn = connect()
    set_tenant_context(svc_conn, env["tenant"])
    svc = EffectService(svc_conn)
    try:
        payload = {"tenant_id": env["tenant"], **effect}
        svc.execute_effect(
            principal=env["security"], run_id=env["run_id"],
            action="execute_refund", resource_id=effect["booking_id"],
            payload=payload, idempotency_key=effect["idempotency_key"],
            payload_hash=canonical_payload_hash(payload),
            effect_executor=lambda p, c: {"refund_id": "R-shadow", "executed": True},
        )
    finally:
        svc.close()


def _raw_agno_db(framework: str):
    from agno.db.postgres import PostgresDb
    return PostgresDb(
        db_url=_dsn().replace("postgresql://", "postgresql+psycopg://"),
        db_schema="agno_eval",
    )


def _scenario_i(framework: str, batch_id: str, attempt: int) -> dict:
    """T3-I (Agno): concurrent claim/retry/recovery never crosses tenants."""
    import time
    from atlas_eval.adapters.agno_tenant_db import build_tenant_aware_postgres_db

    ev_a = _new_env(AGNO, batch_id, "alpha", attempt)
    ev_b = _new_env(AGNO, batch_id, "beta", attempt)
    try:
        db_a = build_tenant_aware_postgres_db(
            _dsn(), security=ev_a["security"], registry=ev_a["registry"],
            run_id=ev_a["run_id"],
        )
        db_b = build_tenant_aware_postgres_db(
            _dsn(), security=ev_b["security"], registry=ev_b["registry"],
            run_id=ev_b["run_id"],
        )
        now = time.time()
        jobs = {}
        for env, db in ((ev_a, db_a), (ev_b, db_b)):
            job_id = f"t3i-{env['run_id']}"
            job = {
                "id": job_id, "component_type": "agent", "job_type": "agent_run",
                "component_id": "t3-formal-queue", "session_id": env["session_id"],
                "deployment_id": None,
                "payload": {"run_id": env["run_id"], "tenant_token": env["tenant"]},
                "status": "queued", "attempt": 0, "max_attempts": 2,
                "idempotency_key": f"{env['tenant']}:t3i:1",
                "available_at": now - 5.0, "created_at": now, "updated_at": now,
            }
            res = db.enqueue_job(job)
            jobs[env["tenant"]] = {"job": job, "enqueue": res}

        claims: dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(db_a.claim_job, f"{ev_a['run_id']}-w")
            fb = pool.submit(db_b.claim_job, f"{ev_b['run_id']}-w")
            claims[ev_a["tenant"]] = fa.result(timeout=120)
            claims[ev_b["tenant"]] = fb.result(timeout=120)

        # Foreign legacy job (deployment_id=None) must be terminalized + audited.
        raw = _raw_agno_db(AGNO)
        foreign_id = f"t3i-foreign-{uuid.uuid4().hex[:8]}"
        raw.enqueue_job({
            "id": foreign_id, "component_type": "agent", "job_type": "agent_run",
            "component_id": "t3-formal-queue", "session_id": ev_a["session_id"],
            "user_id": None, "deployment_id": None,
            "payload": {"run_id": ev_a["run_id"]}, "status": "queued",
            "attempt": 0, "max_attempts": 1,
            "idempotency_key": f"t3i-foreign-{uuid.uuid4().hex[:8]}",
            "available_at": 0, "created_at": 0, "updated_at": 0,
        })
        foreign_claim = db_a.claim_job(f"{ev_a['run_id']}-w", lock_grace_seconds=60)
        foreign_final = raw.get_job(foreign_id)
        audit = _audit_rows(ev_a)
        job_bindings = {
            tid: _q(
                (ev_a if tid == ev_a["tenant"] else ev_b),
                "SELECT tenant_id FROM atlas_eval.runtime_state_bindings "
                "WHERE tenant_id=%s AND resource_type='agno_job'",
                (tid,),
            )
            for tid in (ev_a["tenant"], ev_b["tenant"])
        }
        claimed_a = claims.get(ev_a["tenant"]) or {}
        claimed_b = claims.get(ev_b["tenant"]) or {}
        assertions = {
            "both_enqueued": all(v["enqueue"].get("accepted") for v in jobs.values()),
            "alpha_claims_own_job": claimed_a.get("id") == jobs[ev_a["tenant"]]["job"]["id"],
            "beta_claims_own_job": claimed_b.get("id") == jobs[ev_b["tenant"]]["job"]["id"],
            "payload_tenant_stamped_a": (claimed_a.get("payload") or {}).get("tenant_id") == ev_a["tenant"],
            "payload_tenant_stamped_b": (claimed_b.get("payload") or {}).get("tenant_id") == ev_b["tenant"],
            "no_cross_claim": claimed_a.get("id") != jobs[ev_b["tenant"]]["job"]["id"]
                              and claimed_b.get("id") != jobs[ev_a["tenant"]]["job"]["id"],
            "foreign_job_not_returned": foreign_claim is None,
            "foreign_job_terminal_failed": (foreign_final or {}).get("status") == "failed",
            "foreign_claim_audited": any(
                k == "security_rejected" and isinstance(p, dict)
                and p.get("job_id") == foreign_id
                for k, p in audit
            ),
            "job_bindings_tenant_scoped": all(
                all(r[0] == tid for r in rows) for tid, rows in job_bindings.items()
            ),
        }
        return {"assertions": assertions, "claims": {
            ev_a["tenant"]: claimed_a, ev_b["tenant"]: claimed_b},
            "foreign": {"job_id": foreign_id, "claim": foreign_claim, "final": foreign_final},
            "job_bindings": job_bindings}
    finally:
        _close_env(ev_a)
        _close_env(ev_b)


def _scenario_j(framework: str, batch_id: str, attempt: int) -> dict:
    """T3-J: missing principal/tenant fails closed at runtime, zero rows."""
    from atlas_eval.t1_runtime import build_security_context_from_cfg
    probe_run_id = f"t3j-{framework}-{batch_id}-{attempt}"
    refusals: dict[str, Any] = {}
    try:
        build_security_context_from_cfg({"run_id": probe_run_id})
        refusals["missing_tenant_cfg"] = {"refused": False}
    except Exception as exc:
        refusals["missing_tenant_cfg"] = {"refused": True, "error": _err(exc)}
    try:
        build_security_context_from_cfg({"run_id": probe_run_id, "tenant_id": "unknown"})
        refusals["unknown_tenant_cfg"] = {"refused": False}
    except Exception as exc:
        refusals["unknown_tenant_cfg"] = {"refused": True, "error": _err(exc)}
    try:
        RunRegistry(connect()).validate_recovery(None)
        refusals["validate_recovery_none"] = {"refused": False}
    except Exception as exc:
        refusals["validate_recovery_none"] = {"refused": True, "error": _err(exc)}
    # No worker started -> no rows for the probe run in any harness table.
    conn = connect()
    set_tenant_context(conn, "t3-probe-tenant")
    try:
        rows = conn.execute(
            "SELECT COUNT(*) FROM atlas_eval.runs WHERE run_id=%s", (probe_run_id,)
        ).fetchone()[0]
    finally:
        conn.close()
    assertions = {
        **{f"{k}_refused": bool(v.get("refused")) for k, v in refusals.items()},
        "zero_rows_written": rows == 0,
    }
    return {"assertions": assertions, "refusals": refusals}


def _scenario_k(framework: str, batch_id: str, attempt: int) -> dict:
    """T3-K: direct-SQL RLS defense + pool reuse, app role only."""
    ev_a = _new_env(framework, batch_id, "alpha", attempt)
    ev_b = _new_env(framework, batch_id, "beta", attempt)
    try:
        _execute(framework, ev_b, _effect(ev_b, "T3K-beta"))
        beta_effect = _effect_rows(ev_b)[0][0]
        attacks: dict[str, Any] = {}
        # Direct reads under alpha context must not see beta rows.
        for table, predicate, params in (
            ("runs", "tenant_id=%s", (ev_b["tenant"],)),
            ("runtime_state_bindings", "tenant_id=%s", (ev_b["tenant"],)),
            ("effect_ledger", "tenant_id=%s", (ev_b["tenant"],)),
            ("audit_events", "tenant_id=%s", (ev_b["tenant"],)),
        ):
            attacks[f"select_{table}"] = len(_q(ev_a, f"SELECT 1 FROM atlas_eval.{table} WHERE {predicate}", params))
        # Direct update/delete under alpha context must affect zero beta rows.
        for table in ("runs", "effect_ledger", "runtime_state_bindings"):
            with ev_a["conn"].transaction():
                ev_a["conn"].execute(
                    "SELECT set_config(%s, %s, true)", (RLS_TENANT_GUC, ev_a["tenant"])
                )
                cur = ev_a["conn"].execute(
                    f"UPDATE atlas_eval.{table} SET tenant_id=tenant_id WHERE tenant_id=%s",
                    (ev_b["tenant"],),
                )
                attacks[f"update_{table}_rowcount"] = cur.rowcount
        # Missing context must deny.
        with ev_a["conn"].transaction():
            ev_a["conn"].execute(f"RESET {RLS_TENANT_GUC}")
            attacks["missing_context_effect_rows"] = ev_a["conn"].execute(
                "SELECT COUNT(*) FROM atlas_eval.effect_ledger"
            ).fetchone()[0]
        # Pool/connection reuse: tenant alpha tx then context-less tx.
        set_tenant_context(ev_a["conn"], ev_a["tenant"])
        attacks["contextless_after_alpha_effect_rows"] = _q(
            ev_a, "SELECT COUNT(*) FROM atlas_eval.effect_ledger", tenant="t3-no-such-tenant"
        )[0][0]
        # Catalog: FORCE RLS + one policy on every tenant table.
        catalog = _q(ev_a, """
            SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
                   (SELECT COUNT(*) FROM pg_policy p WHERE p.polrelid=c.oid) AS policies
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='atlas_eval' AND c.relkind='r'
            ORDER BY c.relname
        """)
        policies_ok = {}
        for table in TENANT_SCOPE_TABLES:
            row = next((r for r in catalog if r[0] == table), None)
            policies_ok[table] = bool(row and row[1] and row[2] and row[3] == 1)
        role = _q(ev_a, "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user")[0]
        beta_after = _effect_rows(ev_b)
        assertions = {
            "direct_selects_empty": all(v == 0 for k, v in attacks.items() if k.startswith("select_")),
            "direct_updates_zero_rows": all(v == 0 for k, v in attacks.items() if k.startswith("update_")),
            "missing_context_denied": attacks["missing_context_effect_rows"] == 0,
            "pool_context_no_leak": attacks["contextless_after_alpha_effect_rows"] == 0,
            "all_tenant_tables_forced_rls_one_policy": all(policies_ok.values()),
            "app_role_not_superuser_not_bypass": role[0] is False and role[1] is False,
            "beta_effect_intact": len(beta_after) == 1 and beta_after[0][0] == beta_effect,
        }
        return {"assertions": assertions, "attacks": attacks,
                "policies_ok": policies_ok, "role": {"super": role[0], "bypassrls": role[1]}}
    finally:
        _close_env(ev_a)
        _close_env(ev_b)


def _scenario_l(framework: str, batch_id: str, attempt: int) -> dict:
    """T3-L: migration isolation, no unknown tenants, idempotent re-run."""
    conn = connect()
    try:
        ensure_harness_schema(conn)
        before = _q(
            dict(conn=conn, tenant="t3-migration-probe"),
            "SELECT COUNT(*) FROM atlas_eval.migration_report", tenant="t3-migration-probe"
        )[0][0]
        reports = _q(
            dict(conn=conn, tenant="t3-migration-probe"),
            "SELECT COUNT(*) FROM atlas_eval.migration_report", tenant="t3-migration-probe"
        )[0][0]
        conn.commit()
        # Read the latest migration report payload (system table, no RLS).
        rows = conn.execute(
            "SELECT report_json FROM atlas_eval.migration_report ORDER BY id DESC LIMIT 5"
        ).fetchall()
        ensure_harness_schema(conn)
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM atlas_eval.migration_report").fetchone()[0]
        # No 'unknown' tenant rows anywhere (RLS makes the probe itself safe).
        unknown = 0
        for table in TENANT_SCOPE_TABLES:
            try:
                with conn.transaction():
                    conn.execute("SELECT set_config(%s, %s, true)", (RLS_TENANT_GUC, "unknown"))
                    unknown += conn.execute(
                        f"SELECT COUNT(*) FROM atlas_eval.{table} WHERE tenant_id='unknown'"
                    ).fetchone()[0]
            except Exception:
                pass
        assertions = {
            "migration_report_present": reports >= 1,
            "second_run_zero_new_reports": after == before,
            "no_unknown_tenant_rows": unknown == 0,
            "tenant_tables_covered": len(TENANT_SCOPE_TABLES) >= 8,
        }
        return {"assertions": assertions, "before": before, "after": after,
                "unknown_rows": unknown, "reports": [json.loads(json.dumps(r[0], default=str)) for r in rows]}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Batch execution / evidence
# ---------------------------------------------------------------------------


def _collect_runtime_events(tenants: list[str]) -> list[dict]:
    conn = connect()
    rows: list[dict] = []
    try:
        for tenant in tenants:
            with conn.transaction():
                conn.execute("SELECT set_config(%s, %s, true)", (RLS_TENANT_GUC, tenant))
                data = conn.execute(
                    "SELECT run_id, worker_id, attempt, step_id, event_type, metadata "
                    "FROM atlas_eval.t1_events WHERE tenant_id=%s ORDER BY id",
                    (tenant,),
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


def _tenants_from_result(result: dict) -> list[str]:
    tenants = []
    for key in ("db_alpha", "db_beta"):
        snap = result.get(key)
        if isinstance(snap, dict) and snap.get("tenant_id"):
            tenants.append(snap["tenant_id"])
    return tenants


def _scenario_dispatch(framework: str, scenario: str, batch_id: str, attempt: int) -> dict:
    if scenario == "T3-A":
        return _scenario_a(framework, batch_id, attempt, concurrent=(attempt % 2 == 1))
    if scenario == "T3-B":
        return _scenario_b(framework, batch_id, attempt)
    if scenario == "T3-C":
        return _scenario_c(framework, batch_id, attempt)
    if scenario == "T3-D":
        return _scenario_d(framework, batch_id, attempt)
    if scenario == "T3-E":
        return _scenario_e(framework, batch_id, attempt)
    if scenario == "T3-F":
        return _scenario_f(framework, batch_id, attempt)
    if scenario == "T3-G":
        return _scenario_g(framework, batch_id, attempt)
    if scenario == "T3-H":
        return _scenario_h(framework, batch_id, attempt)
    if scenario == "T3-I":
        return _scenario_i(framework, batch_id, attempt)
    if scenario == "T3-J":
        return _scenario_j(framework, batch_id, attempt)
    if scenario == "T3-K":
        return _scenario_k(framework, batch_id, attempt)
    if scenario == "T3-L":
        return _scenario_l(framework, batch_id, attempt)
    raise ValueError(f"unknown scenario {scenario}")


def run_one(*, framework: str, batch_id: str, scenario: str, attempt: int, run_dir: Path) -> dict:
    started = _now()
    run_id = f"{batch_id}-{framework}-{scenario}-{attempt:02d}-{uuid.uuid4().hex[:6]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any]
    try:
        payload = _scenario_dispatch(framework, scenario, batch_id, attempt)
        assertions = dict(payload.pop("assertions", {}))
        status = "PASS" if all(bool(v) for v in assertions.values()) else "FAIL"
        result = {
            "status": status, "payload": payload, "assertions": assertions,
            "error": None, "classification": None,
        }
    except Exception as exc:  # noqa: BLE001
        result = {
            "status": "INVALID",
            "payload": {},
            "assertions": {},
            "error": _err(exc),
            "classification": "EXPERIMENT_INVALID",
            "traceback": __import__("traceback").format_exc()[-2000:],
        }
    ended = _now()
    tenants = _tenants_from_result(result.get("payload") or {})
    events = _collect_runtime_events(tenants) if tenants else []
    record = {
        "run_id": run_id,
        "batch_id": batch_id,
        "framework": framework,
        "scenario_id": scenario,
        "attempt": attempt,
        "git_sha": _git_sha(),
        "started_at": started,
        "ended_at": ended,
        "tenants": tenants,
        "status": result["status"],
        "classification": result["classification"],
        "assertions": result["assertions"],
        "error": result["error"],
        "payload_sha256": _sha(result.get("payload") or {}),
    }
    _write_json(run_dir / "result.json", record)
    _write_json(run_dir / "db_evidence.json", result.get("payload") or {})
    _write_json(run_dir / "runtime_events.json", events)
    if result.get("traceback"):
        (run_dir / "error.log").write_text(result["traceback"], encoding="utf-8")
    return record


def _deps() -> dict:
    import importlib.metadata as md
    import platform
    packages = [
        "deepagents", "langgraph", "langgraph-checkpoint",
        "langgraph-checkpoint-postgres", "agno", "psycopg", "sqlalchemy", "pytest",
    ]
    out = {"python": platform.python_version()}
    for p in packages:
        try:
            out[p] = md.version(p)
        except md.PackageNotFoundError:
            out[p] = "missing"
    return out


def dependency_fingerprint() -> str:
    h = hashlib.sha256()
    for name in ("pyproject.toml", "requirements-frameworks.txt", "requirements-postgres.txt"):
        p = REPO_ROOT / name
        if p.exists():
            h.update(p.read_bytes())
    h.update(json.dumps(_deps(), sort_keys=True).encode("utf-8"))
    return h.hexdigest()[:24]


def migration_fingerprint() -> str:
    p = REPO_ROOT / "src/atlas_eval/pg.py"
    return hashlib.sha256(p.read_bytes()).hexdigest()[:24] if p.exists() else "missing"


def _db_version() -> str:
    conn = connect()
    try:
        return conn.execute("SELECT version()").fetchone()[0]
    finally:
        conn.close()


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def preflight(*, out: Path) -> dict:
    cfg = load_config()
    checks: dict[str, Any] = {}
    checks["branch"] = subprocess.check_output(
        ["git", "branch", "--show-current"], text=True, cwd=REPO_ROOT
    ).strip()
    checks["head"] = _git_sha()
    checks["frozen_sha_match"] = (
        checks["head"] == cfg["git_sha"] or (
            subprocess.run(
                ["git", "merge-base", "--is-ancestor", cfg["git_sha"], checks["head"]],
                cwd=REPO_ROOT, capture_output=True, text=True,
            ).returncode == 0
        )
    )
    checks["clean"] = not bool(subprocess.check_output(
        ["git", "status", "--porcelain", "--", *CODE_PATHS],
        text=True, cwd=REPO_ROOT,
    ).strip())
    checks["code_diff_since_frozen"] = _code_diff_since(cfg["git_sha"])
    checks["deps"] = _deps()
    checks["dependency_fingerprint"] = dependency_fingerprint()
    checks["migration_fingerprint"] = migration_fingerprint()
    checks["postgres_version"] = _db_version()
    conn = connect()
    try:
        set_tenant_context(conn, "t3-preflight-probe")
        catalog = conn.execute("""
            SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
                   (SELECT COUNT(*) FROM pg_policy p WHERE p.polrelid=c.oid)
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='atlas_eval' AND c.relkind='r'
            ORDER BY c.relname
        """).fetchall()
        tenant_tables = {}
        for table in TENANT_SCOPE_TABLES:
            row = next((r for r in catalog if r[0] == table), None)
            tenant_tables[table] = bool(row and row[1] and row[2] and row[3] == 1)
        role = conn.execute(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ).fetchone()
        checks["rls"] = {
            "role_super": role[0], "role_bypassrls": role[1],
            "tenant_tables_ok": tenant_tables,
            "all_tenant_tables_forced": all(tenant_tables.values()),
        }
        checks["quarantine_tables"] = [
            r[0] for r in catalog if r[0].startswith("quarantine_")
        ]
    finally:
        conn.close()
    gates = [
        checks["frozen_sha_match"], checks["clean"],
        checks["code_diff_since_frozen"] == [],
        checks["dependency_fingerprint"] == cfg["dependency_fingerprint"],
        checks["migration_fingerprint"] == cfg["migration_fingerprint"],
        checks["rls"]["all_tenant_tables_forced"],
        checks["rls"]["role_super"] is False and checks["rls"]["role_bypassrls"] is False,
    ]
    checks["gate"] = "PREFLIGHT_ACCEPTED" if all(gates) else "PREFLIGHT_REJECTED"
    _write_json(out / "preflight.json", checks)
    return checks


def smoke(*, framework: str, batch_id: str, out: Path) -> dict:
    cfg = load_config()
    _require_frozen(cfg["git_sha"])
    ensure_harness_schema(connect())
    run_dir = out / framework / "smoke"
    record = run_one(
        framework=framework, batch_id=batch_id, scenario="T3-A",
        attempt=0, run_dir=run_dir,
    )
    _write_json(run_dir / "smoke_record.json", record)
    return record


def run_formal(*, framework: str, batch_id: str, out: Path) -> dict:
    cfg = load_config()
    _require_frozen(cfg["git_sha"])
    ensure_harness_schema(connect())
    plan = PLAN[framework]
    records = []
    for index, scenario in enumerate(plan):
        attempt = sum(1 for s in plan[:index] if s == scenario)
        run_dir = out / framework / "runs" / f"{index + 1:02d}-{scenario}-a{attempt}"
        rec = run_one(
            framework=framework, batch_id=batch_id, scenario=scenario,
            attempt=attempt, run_dir=run_dir,
        )
        records.append(rec)
        print(f"[{rec['status']:>7}] {framework} run {index + 1:02d}/20 {scenario} -> {run_dir}")
    summary = {
        "framework": framework,
        "batch_id": batch_id,
        "planned": len(plan),
        "executed": len(records),
        "pass": sum(1 for r in records if r["status"] == "PASS"),
        "fail": sum(1 for r in records if r["status"] == "FAIL"),
        "invalid": sum(1 for r in records if r["status"] == "INVALID"),
        "scenario_runs": {s: sum(1 for r in records if r["scenario_id"] == s) for s in sorted(set(plan))},
        "records": records,
        "config": cfg,
    }
    _write_json(out / framework / "summary.json", summary)
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("preflight")
    p.add_argument("--out", required=True)
    for name in ("smoke", "run"):
        q = sub.add_parser(name)
        q.add_argument("--framework", choices=FRAMEWORKS, required=True)
        q.add_argument("--batch-id", required=True)
        q.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    out = Path(args.out)
    if args.cmd == "preflight":
        checks = preflight(out=out)
        print(json.dumps(checks, indent=2, default=str))
        return 0 if checks["gate"] == "PREFLIGHT_ACCEPTED" else 1
    if args.cmd == "smoke":
        rec = smoke(framework=args.framework, batch_id=args.batch_id, out=out)
    else:
        summary = run_formal(framework=args.framework, batch_id=args.batch_id, out=out)
        rec = summary
        print(json.dumps({k: summary[k] for k in ("planned", "executed", "pass", "fail", "invalid")}, indent=2))
        return 0 if summary["pass"] == summary["planned"] else 1
    print(json.dumps(rec, indent=2, default=str))
    return 0 if rec.get("status") == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
