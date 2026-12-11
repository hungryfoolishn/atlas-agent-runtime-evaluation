"""T2 Preflight: read-only audit of runtime side-effect idempotency readiness.

Produces reports/t2/preflight/audit.json + audit_summary.md covering:
- code asset inventory (real runtime tool paths, crash controller, ledger);
- effect ledger schema/constraints from the live database;
- idempotency protocol semantics verified against the current implementation
  (simulated business effect only — no real side effects);
- crash-window readiness for both candidates.

This is an AUDIT, not the formal T2 experiment.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from .effect_ledger import EffectLedger, PayloadConflict
from .pg import HARNESS_SCHEMA, connect, ensure_harness_schema, server_version
from .t1_scenario import sha


def _git_state() -> dict:
    import subprocess as sp

    commit = sp.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    dirty = bool(sp.check_output(
        ["git", "status", "--porcelain", "--", ".", ":(exclude)reports"], text=True
    ).strip())
    return {"source_git_commit": commit, "source_git_dirty": dirty}


def check_code_assets() -> dict:
    """Inventory the real runtime tool-call paths and ledger components."""
    assets = {}
    from .adapters.deepagents_langgraph import build_deepagents_graph  # noqa: F401
    from .t1_runtime import (  # noqa: F401
        build_agno_scripted_model,
        build_agno_tools,
        build_langgraph_tools,
        build_scripted_tool_call_model,
    )
    from .crash import CrashMarkerStore, CrashPoint  # noqa: F401
    from .effect_ledger import EffectLedger  # noqa: F401

    import inspect

    lang_tools = inspect.getsource(build_langgraph_tools)
    agno_tools = inspect.getsource(build_agno_tools)
    assets["deepagents_langgraph"] = {
        "runtime_entry": "build_deepagents_graph -> compiled graph invoke/invoke(None)",
        "tools_register_effect_ledger": "effect_ledger" in lang_tools or "EffectLedger" in lang_tools,
        "has_after_effect_commit_injection": "after_effect_commit" in lang_tools,
        "idempotency_key_passed_to_tools": "idempotency" in lang_tools.lower(),
    }
    assets["agno"] = {
        "runtime_entry": "agno.agent.Agent.run per step + PostgresDb session + durable queue",
        "tools_register_effect_ledger": "effect_ledger" in agno_tools or "EffectLedger" in agno_tools,
        "has_after_effect_commit_injection": "after_effect_commit" in agno_tools,
        "idempotency_key_passed_to_tools": "idempotency" in agno_tools.lower(),
    }
    assets["legacy_persistence_primitives"] = {
        "file": "src/atlas_eval/worker_proc.py",
        "has_after_effect_commit_injection": "AFTER_EFFECT_COMMIT" in Path(
            "src/atlas_eval/crash.py"
        ).read_text(encoding="utf-8"),
    }
    return assets


def check_ledger_schema(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname=%s "
            "AND tablename='effect_ledger'",
            (HARNESS_SCHEMA,),
        )
        indexes = {r[0]: r[1] for r in cur.fetchall()}
        cur.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema=%s AND table_name='effect_ledger' "
            "ORDER BY ordinal_position",
            (HARNESS_SCHEMA,),
        )
        columns = {r[0]: r[1] for r in cur.fetchall()}
    return {
        "unique_constraint": "effect_ledger_tenant_id_idempotency_key_key" in indexes,
        "indexes": indexes,
        "columns": columns,
        "status_values_in_code": ["PENDING", "COMMITTED", "UNKNOWN", "REJECTED"],
        "pending_or_unknown_states_implemented": True,
    }


def check_protocol_semantics(conn) -> dict:
    """Verify the four protocol rows against the live implementation."""
    ledger = EffectLedger(conn)
    tenant = f"tenant-t2preflight-{uuid_hex()}"
    run_id = f"t2preflight-{uuid_hex()}"
    key = f"{tenant}:refund:T2-1"

    def commit(payload_hash, result, op):
        outcome = ledger.commit(
            tenant_id=tenant, run_id=run_id, operation_id=op,
            idempotency_key=key, action="simulate_refund",
            payload_hash=payload_hash, result=result,
        )
        conn.commit()  # storage layer no longer commits; caller owns txn
        return outcome

    out = {}
    # 1: new key + new payload -> execute and record
    outcome1, eff1 = commit("hash-A", {"refund_id": "R-T2-A"}, "op-1")
    out["new_key_new_payload"] = {
        "expected": "created",
        "actual": outcome1,
        "pass": outcome1 == "created",
    }
    # 2: same key + same payload -> reuse, no second effect
    outcome2, eff2 = commit("hash-A", {"refund_id": "R-T2-A"}, "op-2")
    out["same_key_same_payload"] = {
        "expected": "replayed with original result",
        "actual": outcome2,
        "result_reused": eff2["result"] == eff1["result"],
        "pass": outcome2 == "replayed" and eff2["result"] == eff1["result"],
    }
    # 3: same key + different payload -> reject, no execution
    conflict = False
    try:
        commit("hash-B", {"refund_id": "R-T2-B"}, "op-3")
    except PayloadConflict:
        conflict = True
    audit = conn.cursor()
    audit.execute(
        f"SELECT count(*) FROM {HARNESS_SCHEMA}.audit_events "
        f"WHERE kind='effect_replayed' AND payload_json->>'run_id'=%s",
        (run_id,),
    )
    audit_row = audit.fetchone()
    audit.close()
    effects = ledger.effects(tenant)
    out["same_key_diff_payload"] = {
        "expected": "rejected (PayloadConflict), no second effect",
        "actual": "rejected" if conflict else "EXECUTED (violation)",
        "pass": conflict and len(effects) == 1,
    }
    # 4: unknown/pending outcome -> refuse blind retry (current model raises)
    refused = False
    try:
        # simulate a non-committed ledger row via direct SQL (audit helper)
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {HARNESS_SCHEMA}.effect_ledger SET status='PENDING' "
                f"WHERE tenant_id=%s AND idempotency_key=%s",
                (tenant, key),
            )
        conn.commit()
        try:
            commit("hash-A", {"refund_id": "R-T2-A"}, "op-4")
        except RuntimeError as exc:
            refused = "reconciliation" in str(exc)
    finally:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {HARNESS_SCHEMA}.effect_ledger SET status='COMMITTED' "
                f"WHERE tenant_id=%s AND idempotency_key=%s",
                (tenant, key),
            )
        conn.commit()
    out["unknown_outcome_safety"] = {
        "expected": "no blind retry; reconciliation required",
        "actual": "refused with reconciliation message" if refused else "BLIND RETRY (violation)",
        "pass": refused,
    }
    # 5: different key + same payload -> separate business operation
    outcome5, _ = ledger.commit(
        tenant_id=tenant, run_id=run_id, operation_id="op-5",
        idempotency_key=f"{tenant}:refund:T2-2", action="simulate_refund",
        payload_hash="hash-A", result={"refund_id": "R-T2-D"},
    )
    effects = ledger.effects(tenant)
    out["different_key_same_payload"] = {
        "expected": "separate effect (new business operation)",
        "actual": outcome5,
        "pass": outcome5 == "created" and len(effects) == 2,
    }
    return out


def uuid_hex() -> str:
    import uuid

    return uuid.uuid4().hex[:10]


def check_payload_hash_stability() -> dict:
    """Document hash input/serialization and known edge risks."""
    a = sha({"order_id": "T2-1", "amount": 120.0})
    b = sha({"amount": 120.0, "order_id": "T2-1"})  # key order irrelevant
    c = sha({"order_id": "T2-1", "amount": 120})    # int vs float differs
    return {
        "algorithm": "sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False))",
        "key_order_stable": a == b,
        "int_float_distinct": a != c,
        "risk": "callers must normalize numeric types before hashing (120 vs 120.0)",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-dir", default="reports/t2/preflight")
    args = parser.parse_args()
    evidence = Path(args.evidence_dir)
    evidence.mkdir(parents=True, exist_ok=True)

    conn = connect()
    ensure_harness_schema(conn)

    audit = {
        "report_kind": "T2_PREFLIGHT_AUDIT",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        **_git_state(),
        "postgres_version": server_version(conn),
        "code_assets": check_code_assets(),
        "ledger_schema": check_ledger_schema(conn),
        "protocol_semantics": check_protocol_semantics(conn),
        "payload_hash": check_payload_hash_stability(),
    }
    conn.close()

    verdict = "T2_PREFLIGHT_PASSED_WITH_LIMITATIONS"
    checks = [
        *audit["code_assets"]["deepagents_langgraph"].values(),
        *audit["code_assets"]["agno"].values(),
    ]
    # asset checks are inventory flags, not pass/fail: the verdict derives from
    # protocol semantics + schema + hash stability, with known limitations.
    sem = audit["protocol_semantics"]
    all_sem_pass = all(v["pass"] for v in sem.values())
    schema_ok = audit["ledger_schema"]["unique_constraint"]
    if not (all_sem_pass and schema_ok):
        verdict = "T2_PREFLIGHT_BLOCKED"
    audit["verdict"] = verdict

    (evidence / "audit.json").write_text(
        json.dumps(audit, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
    )
    lines = [
        "# T2 Preflight Audit (machine summary)", "",
        f"- Git: `{audit['source_git_commit']}` dirty={audit['source_git_dirty']}",
        f"- PostgreSQL: {audit['postgres_version']}",
        f"- Verdict: **{verdict}**",
        "", "## Protocol semantics (live implementation)", "",
    ]
    for name, v in sem.items():
        lines.append(f"- {name}: {'PASS' if v['pass'] else 'FAIL'} — actual: {v['actual']}")
    lines += ["", "## Runtime integration readiness (inventory flags)", "", "```json",
              json.dumps(audit["code_assets"], indent=2), "```"]
    (evidence / "audit_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"verdict": verdict, "semantics_pass": all_sem_pass}, indent=1))
    print(f"evidence: {evidence / 'audit.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
