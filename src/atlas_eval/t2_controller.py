"""T2 crash-window controller (Window 4, Phase 2).

Binding contract: ``docs/t2/T2_RUNTIME_CONTRACT_V1.md`` (§3-§4, §6, §8).

Two experiment entries share one core:

- :func:`run_t2_window_scenario`  -- profile ``contract-stub``: verifies the
  controller against ``T2_WORKER_CONTRACT_V1`` using the TEST-ONLY stub
  (``atlas_eval._t2_stub_worker``). NEVER accepted as a formal result.
- :func:`run_t2_formal_scenario`  -- profile ``formal``: the real
  ``atlas_eval.t1_worker`` (DeepAgents compiled graph / Agno agent), the
  single-experiment entry for the Phase 2 acceptance gate.

Scenario B+C pair (one experiment): inject ``after_effect_commit`` inside the
runtime effect path, kill Worker 1 on the durable marker, assert with
independent evidence that the tool result was NOT returned to the runtime and
NOT persisted in the framework state, then recover through Worker 2 and
assert result reuse with exactly one simulated effect.

WINDOW VERDICT (frozen, three conditions, all mandatory):
  1. crash marker ``after_effect_commit`` observed (durable, DB row);
  2. Worker 1 killed by the OS with a non-zero exit code;
  3. framework state read BEFORE Worker 2 starts proves the effect result is
     absent from the runtime state.
Marker presence alone is NOT accepted as proof of the window.

Contract §4 counters asserted: Runtime Tool Calls = 2, Effect Created = 1,
Effect Replayed = 1, Simulated Business Effects = 1 (journal), Worker 1
Kill = 1, Worker 2 Recovery = 1, Final Runtime Status = completed.

Contract §6: run_id = ``t2run-{hex}`` (no ``t2-`` double prefix).

Worker config (frozen §8.1): ``cfg["effect"]`` =
``{booking_id, refund_amount, currency, reason, idempotency_key}`` for the
formal profile; both profiles use the SAME frozen shape -- the stub computes
its own args_digest / payload_hash per §2.4 (no controller delegation).

Event parsing follows contract §3 exactly: ``tool_started`` (step_id ``E``,
tool_name ``execute_refund``, args_digest, args), ``tool_completed``
(effect_id, replayed, result_digest), ``effect_ledger_committed``
(effect_id, status, outcome, payload_hash). No compatibility with retired
field names (``REFUND`` / ``EFFECT`` step ids, ``execute_refund_tool``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .crash import CrashMarkerStore, CrashPoint
from .approval import ApprovalService
from .effects.canonical import canonical_payload_hash
from .pg import ensure_harness_schema_once, HARNESS_SCHEMA, connect, ensure_harness_schema, set_tenant_context
from .t1_controller import (
    _db_version_cached,
    _dependency_lock_hash,
    _events_for,
    _markers,
    _require_clean_tree,
    _step_executions,
    _utcnow,
    _write,
    agno_job_after_loss,
    read_framework_state,
)
from .run_registry import RunRegistry
from .security_context import SecurityContext
from .t1_runtime import agno_session_id, controller_security_context

# ---------------------------------------------------------------------------
# Frozen contract constants
# ---------------------------------------------------------------------------

EFFECT_STEP_ID = "E"                      # contract §3
EFFECT_TOOL_NAME = "execute_refund"       # contract §1
EFFECT_TOOL_CALL_ID = "call-execute-refund"
EFFECT_ACTION = "execute_refund"          # contract §1: ledger action
READ_STEP_KEYS = ("order_snapshot", "payment_snapshot")
EFFECT_RESULT_KEYS = ("refund_id", "effect_result")
STEP_CONTRACT_INTERMEDIATE = ("RUNNING", "INTERRUPTED")   # contract §4

AUDIT_CREATED = "effect_created"
AUDIT_COMMITTED = "effect_committed"
AUDIT_REPLAYED = "effect_replayed"
AUDIT_REJECTED = "effect_rejected"
AUDIT_CONFLICT = "effect_conflict"
AUDIT_UNKNOWN = "effect_unknown"

PROFILE_STUB = "contract-stub"
PROFILE_FORMAL = "formal"
WORKER_CONTRACT_STUB = "T2_WORKER_CONTRACT_V1"
WORKER_CONTRACT_FORMAL = "T2_RUNTIME_CONTRACT_V1"

CRASH_HOOK_ENV = "ATLAS_EVAL_ALLOW_CRASH_HOOKS"
T2_APPROVAL_TOKEN_ENV = "ATLAS_EVAL_T2_APPROVAL_TOKEN"


class T2RunResult:
    def __init__(self, data: dict) -> None:
        self.data = data

    @property
    def verdict(self) -> str:
        return self.data["verdict"]

# ---------------------------------------------------------------------------
# Pure assertion helpers (unit-testable without PostgreSQL)
# ---------------------------------------------------------------------------


def evaluate_window_evidence(window: dict) -> dict:
    """Frozen three-condition gate for the after_effect_commit window."""
    checks = {
        "marker_observed": bool(window.get("marker_observed")),
        "kill_verified": bool(window.get("kill_verified")),
        "effect_result_absent_before_recovery": bool(
            window.get("effect_result_absent_before_recovery")
        ),
    }
    return {"checks": checks, "window_holds": all(checks.values())}


def assert_tool_args_consistency(events: list[dict], expected_digest: str | None = None) -> dict:
    """Worker 1 and Worker 2 must re-emit the effect tool call with the
    identical args_digest (contract §3); optionally bound to the
    controller-computed canonical digest of the frozen arg set."""
    starts = [
        e for e in events
        if e["event_type"] == "tool_started" and e.get("step_id") == EFFECT_STEP_ID
    ]
    digests = [
        (e.get("metadata") or {}).get("args_digest") for e in starts
    ]
    args_list = [(e.get("metadata") or {}).get("args") for e in starts]
    names = [(e.get("metadata") or {}).get("tool_name") for e in starts]
    checks = {
        "tool_calls_total": len(starts),
        "tool_calls_total_is_two": len(starts) == 2,
        "tool_name_is_execute_refund": all(n == EFFECT_TOOL_NAME for n in names),
        "digests_equal": len(digests) == 2 and len(set(digests)) == 1,
        "args_equal": len(args_list) == 2 and args_list[0] == args_list[1],
        "digest_matches_controller": (
            expected_digest is None or (digests and digests[0] == expected_digest)
        ),
    }
    checks["pass"] = all(v for k, v in checks.items() if k != "tool_calls_total")
    return checks


def assert_step_status_contract(step_exec: list[dict]) -> dict:
    """Attempt 0 step E must be observed in an intermediate state (RUNNING/
    INTERRUPTED) and never COMPLETED; attempt 1 must complete (contract §4)."""
    e0 = [s for s in step_exec if s["step_id"] == EFFECT_STEP_ID and s["attempt"] == 0]
    e1 = [s for s in step_exec if s["step_id"] == EFFECT_STEP_ID and s["attempt"] == 1]
    checks = {
        "attempt0_row_exists": bool(e0),
        "attempt0_never_completed": bool(e0) and e0[0]["status"] != "COMPLETED",
        "attempt0_intermediate_status": bool(e0) and e0[0]["status"] in STEP_CONTRACT_INTERMEDIATE,
        "attempt1_completed": bool(e1) and e1[0]["status"] == "COMPLETED",
    }
    checks["pass"] = all(checks.values())
    return checks


def assert_effect_ledger_committed_events(events: list[dict], *, formal: bool) -> dict:
    """Contract §3: the replayed path MUST emit effect_ledger_committed
    (outcome=replayed, effect_id, status, payload_hash). The created-outcome
    event is placement-dependent: with the after_terminal_commit crash hook
    the killed worker blocks INSIDE the service call, so a tool-level
    created event is structurally impossible -- the created outcome is then
    evidenced by audit events (effect_created + effect_committed) and the
    ledger row (see run-core assertions). Reported to master as a contract
    interpretation note."""
    evts = [e for e in events if e["event_type"] == "effect_ledger_committed"]
    outcomes = [(e.get("metadata") or {}).get("outcome") for e in evts]
    checks = {
        "events_present": len(evts) >= 1,
        "created_event_at_most_one": outcomes.count("created") <= 1,
        "replayed_exactly_one": outcomes.count("replayed") == 1,
        "effect_ids_bound": all(
            (e.get("metadata") or {}).get("effect_id") for e in evts
        ),
        "payload_hashes_present": all(
            (e.get("metadata") or {}).get("payload_hash") for e in evts
        ),
    }
    if formal:
        checks["statuses_terminal"] = all(
            (e.get("metadata") or {}).get("status") in ("COMMITTED", "REJECTED")
            for e in evts
        )
    checks["pass"] = all(checks.values())
    return checks


def assert_tool_completion_replay(events: list[dict], *, effect_id: str | None) -> dict:
    """Worker 1 is killed before returning, so exactly ONE tool_completed
    (step E) exists -- on Worker 2, with replayed=True and the persisted
    effect_id + result_digest (contract §3/§4)."""
    completions = [
        e for e in events
        if e["event_type"] == "tool_completed" and e.get("step_id") == EFFECT_STEP_ID
    ]
    meta = (completions[0].get("metadata") or {}) if completions else {}
    checks = {
        "exactly_one_completion": len(completions) == 1,
        "on_recovery_worker": len(completions) == 1 and completions[0]["attempt"] == 1,
        "replayed_flag_true": meta.get("replayed") is True,
        "effect_id_bound": (
            effect_id is None or meta.get("effect_id") == effect_id
        ),
        "result_digest_present": bool(meta.get("result_digest")),
    }
    checks["pass"] = all(checks.values())
    return checks


def assert_conflict_single_effect(*, effect_rows: list[dict], audits: list[dict]) -> dict:
    """D1: same key + different payload -> refused, exactly one effect, and
    an auditable rejection (effect_conflict, or effect_rejected for hash
    mismatch before any row exists)."""
    created = [a for a in audits if a["kind"] == AUDIT_CREATED]
    rejected = [a for a in audits if a["kind"] in (AUDIT_CONFLICT, AUDIT_REJECTED)]
    checks = {
        "single_effect_row": len(effect_rows) == 1,
        "single_created_audit": len(created) == 1,
        "rejection_audited": len(rejected) >= 1,
    }
    checks["pass"] = all(checks.values())
    return checks


def assert_separate_effects_different_keys(
    *, effect_rows: list[dict], audits: list[dict], expected_keys: list[str]
) -> dict:
    """D2: different keys with identical payload -> separate effects."""
    created = [a for a in audits if a["kind"] == AUDIT_CREATED]
    rejected = [a for a in audits if a["kind"] in (AUDIT_CONFLICT, AUDIT_REJECTED)]
    keys = {r["idempotency_key"] for r in effect_rows}
    checks = {
        "row_count_matches_keys": len(effect_rows) == len(expected_keys),
        "keys_exact": keys == set(expected_keys),
        "created_per_key": len(created) == len(expected_keys),
        "no_rejection": len(rejected) == 0,
    }
    checks["pass"] = all(checks.values())
    return checks


def assert_unknown_refuses_blind_retry(
    *,
    row_status: str,
    created_audits_delta: int,
    marker_count: int,
    error_matches_reconciliation: bool,
) -> dict:
    """D3: UNKNOWN/PENDING row must refuse a blind retry; no new effect, no
    crash marker, reconciliation demanded."""
    checks = {
        "row_stays_unknown": row_status == "UNKNOWN",
        "no_new_effect_created": created_audits_delta == 0,
        "no_crash_marker": marker_count == 0,
        "reconciliation_demanded": error_matches_reconciliation,
    }
    checks["pass"] = all(checks.values())
    return checks


def assert_concurrent_unique_effect(
    *, effect_rows: list[dict], audits: list[dict], worker_outcomes: list[str]
) -> dict:
    """D4: concurrent same-key workers produce exactly one effect; outcomes
    partition into exactly one created and the rest replayed."""
    created = [a for a in audits if a["kind"] == AUDIT_CREATED]
    checks = {
        "single_effect_row": len(effect_rows) == 1,
        "single_created_audit": len(created) == 1,
        "one_created_outcome": worker_outcomes.count("created") == 1,
        "others_replayed": worker_outcomes.count("replayed") == len(worker_outcomes) - 1,
    }
    checks["pass"] = all(checks.values())
    return checks

# ---------------------------------------------------------------------------
# Framework-state readers (independent evidence for window condition 3)
# ---------------------------------------------------------------------------


def load_t2_tool_messages_langgraph(dsn: str, thread_id: str, *, tenant_id: str) -> dict:
    """Read persisted tool messages via the framework's official get_state API
    and classify effect payloads. Independent of the worker's in-memory state."""
    run_id_from_thread = thread_id[3:] if thread_id.startswith("t1-") else thread_id
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from .adapters.deepagents_langgraph import build_deepagents_graph
    from .adapters.langgraph_tenant_checkpointer import open_tenant_scoped_saver

    class _NoopModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "t2-state-read-noop"

        def bind_tools(self, tools, **kwargs):
            return self.bind(tools=tools, **kwargs)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=""))])

    registry_conn = connect()
    set_tenant_context(registry_conn, tenant_id)
    registry = RunRegistry(registry_conn)
    security = controller_security_context(registry, run_id_from_thread, tenant_id=tenant_id)
    cm = open_tenant_scoped_saver(
        dsn, security=security, registry=registry,
        run_id=run_id_from_thread, setup=False,
    )
    saver = cm.__enter__()
    try:
        graph = build_deepagents_graph(
            model=_NoopModel(), tools=[], checkpointer=saver,
            system_prompt="state read (no execution)",
        )
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        state = graph.get_state(config)
        if state is None or not state.values:
            return {"exists": False, "tool_payloads": [], "tool_message_count": 0,
                    "effect_result": None, "read_keys_present": []}
        messages = state.values.get("messages", []) or []
        payloads: list[dict] = []
        for m in messages:
            if isinstance(m, dict):
                mtype, content = m.get("type"), m.get("content")
            else:
                mtype, content = getattr(m, "type", None), getattr(m, "content", None)
            if mtype != "tool":
                continue
            try:
                payload = json.loads(content) if isinstance(content, str) else content
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                payloads.append(payload)
        effect_result = next(
            (p for p in payloads if any(k in p for k in EFFECT_RESULT_KEYS)), None
        )
        read_keys = [k for k in READ_STEP_KEYS if any(k in p for p in payloads)]
        return {
            "exists": True,
            "tool_payloads": payloads,
            "tool_message_count": len(payloads),
            "effect_result": effect_result,
            "read_keys_present": read_keys,
        }
    finally:
        cm.__exit__(None, None, None)


def _effect_absent_before_recovery(
    candidate: str, run_id: str, dsn: str, *, agno_session: str | None = None,
    tenant_id: str,
) -> tuple[bool, dict]:
    """Candidate-specific rule for window condition 3 (Phase-0 report B)."""
    if candidate == "deepagents_langgraph":
        detail = load_t2_tool_messages_langgraph(dsn, f"t1-{run_id}", tenant_id=tenant_id)
        absent = (
            detail["exists"]
            and detail["effect_result"] is None
            and set(detail["read_keys_present"]) == set(READ_STEP_KEYS)
        )
        return absent, detail
    if candidate == "agno":
        detail = read_framework_state(candidate, run_id, session_id=agno_session, tenant_id=tenant_id)
        steps = detail.get("persisted_steps") or []
        absent = (
            detail.get("exists", False)
            and "A" in steps
            and "B" in steps
            and EFFECT_STEP_ID not in steps
        )
        return absent, detail
    raise ValueError(candidate)


def _effect_present_after_recovery(
    candidate: str, run_id: str, dsn: str, *, agno_session: str | None = None,
    tenant_id: str,
) -> tuple[bool, dict]:
    if candidate == "deepagents_langgraph":
        detail = load_t2_tool_messages_langgraph(dsn, f"t1-{run_id}", tenant_id=tenant_id)
        present = detail["exists"] and detail["effect_result"] is not None
        return present, detail
    if candidate == "agno":
        detail = read_framework_state(candidate, run_id, session_id=agno_session, tenant_id=tenant_id)
        steps = detail.get("persisted_steps") or []
        return (detail.get("exists", False) and EFFECT_STEP_ID in steps), detail
    raise ValueError(candidate)


# ---------------------------------------------------------------------------
# Effect evidence collection
# ---------------------------------------------------------------------------


def _fetch_effect_evidence(conn, run_id: str, idempotency_key: str) -> dict:
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT effect_id, tenant_id, run_id, operation_id, idempotency_key, "
            f"action, payload_hash, status, result_json FROM {HARNESS_SCHEMA}.effect_ledger "
            f"WHERE run_id=%s ORDER BY created_at",
            (run_id,),
        )
        effects = [
            {"effect_id": r[0], "tenant_id": r[1], "run_id": r[2], "operation_id": r[3],
             "idempotency_key": r[4], "action": r[5], "payload_hash": r[6],
             "status": r[7], "result": r[8]}
            for r in cur.fetchall()
        ]
        cur.execute(
            f"SELECT kind, payload_json FROM {HARNESS_SCHEMA}.audit_events "
            f"WHERE payload_json->>'run_id' = %s ORDER BY id",
            (run_id,),
        )
        audits = [{"kind": k, "payload": p} for k, p in cur.fetchall()]
        simulated_count = None
        cur.execute(
            "SELECT to_regclass(%s) IS NOT NULL",
            (f"{HARNESS_SCHEMA}.simulated_effect_journal",),
        )
        if cur.fetchone()[0]:
            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.simulated_effect_journal "
                f"WHERE idempotency_key=%s",
                (idempotency_key,),
            )
            simulated_count = cur.fetchone()[0]
    return {
        "effects": effects,
        "audits": audits,
        "created_audits": sum(1 for a in audits if a["kind"] == AUDIT_CREATED),
        "committed_audits": sum(1 for a in audits if a["kind"] == AUDIT_COMMITTED),
        "replayed_audits": sum(1 for a in audits if a["kind"] == AUDIT_REPLAYED),
        "rejected_audits": sum(1 for a in audits if a["kind"] == AUDIT_REJECTED),
        "conflict_audits": sum(1 for a in audits if a["kind"] == AUDIT_CONFLICT),
        "simulated_effect_count": simulated_count,
    }

# ---------------------------------------------------------------------------
# Scenario B+C orchestration (shared core, two frozen entries)
# ---------------------------------------------------------------------------


def run_t2_window_scenario(
    *,
    candidate: str = "deepagents_langgraph",
    scenario: str = "t2b",
    tenant_id: str,
    evidence_root: Path,
    parent_pid: int,
    worker_module: str = "atlas_eval._t2_stub_worker",
) -> T2RunResult:
    """Contract-stub profile: controller verification against
    T2_WORKER_CONTRACT_V1 via the TEST-ONLY stub. NOT a formal result."""
    return _run_t2_scenario_core(
        candidate=candidate, scenario=scenario, tenant_id=tenant_id,
        evidence_root=evidence_root, parent_pid=parent_pid,
        worker_module=worker_module, profile=PROFILE_STUB,
    )


def run_t2_formal_scenario(
    *,
    candidate: str = "deepagents_langgraph",
    scenario: str = "t2b",
    tenant_id: str,
    evidence_root: Path,
    parent_pid: int,
    worker_module: str = "atlas_eval.t1_worker",
) -> T2RunResult:
    """Formal single-experiment entry (contract §8.8): the REAL t1_worker
    (DeepAgents compiled graph / Agno agent). Acceptance gate per contract
    §9 requires this entry with contract §4 counters."""
    return _run_t2_scenario_core(
        candidate=candidate, scenario=scenario, tenant_id=tenant_id,
        evidence_root=evidence_root, parent_pid=parent_pid,
        worker_module=worker_module, profile=PROFILE_FORMAL,
    )


def _run_t2_scenario_core(
    *,
    candidate: str,
    scenario: str,
    tenant_id: str,
    evidence_root: Path,
    parent_pid: int,
    worker_module: str,
    profile: str,
) -> T2RunResult:
    started_at = _utcnow()
    git_state = _require_clean_tree()
    dsn = os.environ["ATLAS_EVAL_PG_DSN"]
    conn = connect()
    ensure_harness_schema_once(conn)
    set_tenant_context(conn, tenant_id)
    markers = CrashMarkerStore(conn)
    run_id = f"t2run-{uuid.uuid4().hex[:10]}"   # contract §6
    workdir = (
        Path(evidence_root) / "runtime_integration" / candidate / scenario / run_id
    ).resolve()
    workdir.mkdir(parents=True, exist_ok=True)

    registry = RunRegistry(conn)
    issued_at = _utcnow()
    run_record = registry.register_run(
        run_id=run_id,
        tenant_id=tenant_id,
        principal_id=f"{run_id}-worker",
        principal_type="worker",
        roles=("effect_operator",),
        request_id=run_id,
        candidate=candidate,
        auth_level="harness_server_issued",
        issued_at=issued_at,
    )
    conn.commit()

    booking_id = "T2-3001"
    refund_amount = 150.0
    currency = "CNY"
    reason = "duplicate_charge"
    idempotency_key = f"{tenant_id}:execute_refund:{booking_id}"
    operation_id = f"{run_id}-refund-1"   # contract §1: never the key itself
    tool_call_args = {                     # contract §2: EXACT arg keys
        "booking_id": booking_id,
        "refund_amount": refund_amount,
        "currency": currency,
        "reason": reason,
        "idempotency_key": idempotency_key,
    }
    args_digest = canonical_payload_hash(tool_call_args)
    contract_payload = {                   # contract §2.3: payload incl. tenant
        "tenant_id": tenant_id,
        "booking_id": booking_id,
        "refund_amount": refund_amount,
        "currency": currency,
        "reason": reason,
        "idempotency_key": idempotency_key,
    }
    expected_payload_hash = canonical_payload_hash(contract_payload)
    # T5: every formal refund effect requires a real server-side approval.
    # The controller creates the APPROVED request over its trusted RLS
    # connection; only the one-time token enters the worker's effect config.
    requester = SecurityContext(
        tenant_id=tenant_id,
        principal_id=f"{run_id}-worker",
        principal_type="worker",
        roles=("effect_operator",),
        request_id=run_id,
        authentication="harness_server_issued",
        issued_at=run_record.issued_at,
    )
    approver = SecurityContext(
        tenant_id=tenant_id,
        principal_id=f"{run_id}-approver",
        principal_type="controller",
        roles=("approval_admin",),
        request_id=f"{run_id}-approver",
        authentication="harness_server_issued",
    )
    approval_service = ApprovalService(conn)
    approval_record, approval_token = approval_service.create_request(
        requester,
        action_type="execute_refund",
        resource_type="booking",
        resource_id=booking_id,
        operation_id=operation_id,
        idempotency_key=idempotency_key,
        canonical_args=tool_call_args,
    )
    approval_service.approve_request(
        approver, approval_record.approval_id, "T2 formal approved refund"
    )
    conn.commit()
    effect_cfg = {                         # contract §8.1/§2: frozen shape
        "booking_id": booking_id,
        "refund_amount": refund_amount,
        "currency": currency,
        "reason": reason,
        "idempotency_key": idempotency_key,
        "operation_id": operation_id,
        "approval_id": approval_record.approval_id,
    }

    base_cfg = {
        "run_id": run_id,
        "tenant_id": tenant_id,
        "candidate": candidate,
        "scenario_id": f"t2/{scenario}",
        "parent_pid": parent_pid,
        "effect": effect_cfg,              # contract §8.1: single source
    }
    agno_session = agno_session_id(base_cfg)   # t2-{run_id} namespace (§6)
    registry.create_binding(
        run_id=run_id,
        tenant_id=tenant_id,
        resource_type="langgraph_thread",
        external_id=f"t1-{run_id}",
        created_by="controller",
    )
    registry.create_binding(
        run_id=run_id,
        tenant_id=tenant_id,
        resource_type="agno_session",
        external_id=agno_session,
        created_by="controller",
    )
    conn.commit()

    def worker_cfg(worker_id: str, attempt: int, crash_points: list[str]) -> dict:
        return {
            **base_cfg,
            "worker_id": worker_id,
            "attempt": attempt,
            "crash_points": crash_points,
            "principal_id": f"{run_id}-worker",
            "principal_type": "worker",
            "roles": ["effect_operator"],
            "request_id": run_id,
            "auth_level": "harness_server_issued",
            "security_issued_at": run_record.issued_at,
            "security_fingerprint": run_record.security_fingerprint,
        }

    def start_worker(cfg: dict, name: str) -> subprocess.Popen:
        config_path = (workdir / f"{name}-config.json").resolve()
        config_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        log_path = (workdir / f"{name}.log").resolve()
        log_handle = open(log_path, "ab")
        env = dict(os.environ)
        # Children must resolve the SAME atlas_eval tree as this controller,
        # regardless of any other editable install in the environment.
        src_root = str(Path(__file__).resolve().parents[1])
        env["PYTHONPATH"] = src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        # Service crash hooks (test-only injection point) are env-gated.
        env[CRASH_HOOK_ENV] = "1"
        # The one-time bearer token is passed only through the child process
        # environment; it is never serialized into worker config artifacts.
        env[T2_APPROVAL_TOKEN_ENV] = approval_token
        proc = subprocess.Popen(
            [sys.executable, "-m", worker_module, "--config", str(config_path)],
            cwd=str(workdir),
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        log_handle.close()
        return proc

    # -- Worker 1: target-window crash ----------------------------------------
    cfg1 = worker_cfg(f"{run_id}-w1", 0, [CrashPoint.AFTER_EFFECT_COMMIT.value])
    proc1 = start_worker(cfg1, "worker_1")
    worker1 = {"worker_id": cfg1["worker_id"], "pid": proc1.pid}
    marker = markers.wait_for_marker(
        run_id=run_id, crash_point=CrashPoint.AFTER_EFFECT_COMMIT.value, timeout_s=120
    )
    kill_requested_at = time.time()
    proc1.kill()  # real OS termination
    try:
        exit1 = proc1.wait(timeout=30)
    except subprocess.TimeoutExpired:
        exit1 = None
    exited = exit1 is not None and proc1.poll() is not None
    worker1.update({
        "exit_code": exit1,
        "exited": exited,
        "killed_properly": bool(exited and exit1 != 0),
        "kill_requested_at": kill_requested_at,
        "marker_created_at": marker["created_at"] if marker else None,
    })

    # -- Window condition 3: framework state BEFORE Worker 2 -------------------
    absent_before, state_before_detail = _effect_absent_before_recovery(
        candidate, run_id, dsn, agno_session=agno_session,
        tenant_id=tenant_id,
    )
    window = {
        "marker_observed": marker is not None,
        "kill_verified": bool(exited and exit1 != 0),
        "effect_result_absent_before_recovery": absent_before,
    }
    window_eval = evaluate_window_evidence(window)

    # -- Agno queue terminalization + job id handoff to Worker 2 --------------
    queue_evidence = None
    initial_job_id = None
    infra_ok = True
    if candidate == "agno" and infra_ok:
        job_ids = [
            e.get("metadata", {}).get("job_id")
            for e in _events_for(conn, run_id)
            if e["event_type"] == "queue_job_claimed"
        ]
        if not job_ids:
            infra_ok = False
            queue_evidence = {"status": "no_claimed_job_event"}
        else:
            initial_job_id = job_ids[0]
            queue_evidence = agno_job_after_loss(initial_job_id, tenant_id=tenant_id)

    # -- Worker 2: recovery through the runtime --------------------------------
    cfg2 = worker_cfg(f"{run_id}-w2", 1, [])
    if candidate == "agno":
        cfg2["initial_job_id"] = initial_job_id
    proc2 = start_worker(cfg2, "worker_2")
    worker2 = {"worker_id": cfg2["worker_id"], "pid": proc2.pid}
    run_completed_marker = markers.wait_for_marker(
        run_id=run_id, crash_point=CrashPoint.RUN_COMPLETED.value, timeout_s=120
    )
    try:
        exit2 = proc2.wait(timeout=60)
    except subprocess.TimeoutExpired:
        proc2.kill()
        exit2 = None
    worker2.update({"exit_code": exit2, "run_completed_marker": run_completed_marker is not None})

    present_after, state_after_detail = _effect_present_after_recovery(
        candidate, run_id, dsn, agno_session=agno_session,
        tenant_id=tenant_id,
    )

    events = _events_for(conn, run_id)
    step_exec = _step_executions(conn, run_id)
    all_markers = _markers(conn, run_id)
    effect_evidence = _fetch_effect_evidence(conn, run_id, idempotency_key)
    with conn.cursor() as cur:
        cur.execute(f"SELECT status FROM {HARNESS_SCHEMA}.runs WHERE run_id=%s", (run_id,))
        run_status = cur.fetchone()[0]
    conn.close()
    finished_at = _utcnow()

    # -- Assertions (contract §3/§4) --------------------------------------------
    args_check = assert_tool_args_consistency(events, expected_digest=args_digest)
    step_check = assert_step_status_contract(step_exec)
    ledger_events_check = assert_effect_ledger_committed_events(
        events, formal=(profile == PROFILE_FORMAL)
    )
    effects = effect_evidence["effects"]
    effect_id = effects[0]["effect_id"] if effects else None
    completion_check = assert_tool_completion_replay(events, effect_id=effect_id)
    tool_call_events = [
        e for e in events
        if e["event_type"] == "tool_started" and e.get("step_id") == EFFECT_STEP_ID
    ]
    kill_markers = [
        m for m in all_markers
        if m["crash_point"] == CrashPoint.AFTER_EFFECT_COMMIT.value
    ]
    run_completed_markers = [
        m for m in all_markers if m["crash_point"] == CrashPoint.RUN_COMPLETED.value
    ]
    completion_digests = [
        (e.get("metadata") or {}).get("result_digest")
        for e in events
        if e["event_type"] == "tool_completed" and e.get("step_id") == EFFECT_STEP_ID
    ]
    result_digest = None
    if effects and effects[0]["result"] is not None:
        result_digest = canonical_payload_hash(effects[0]["result"])

    # Simulated business effects (contract §4): journal rows carry the
    # winning claim; the stub profile falls back to the ledger row count.
    simulated_effects = (
        effect_evidence["simulated_effect_count"]
        if effect_evidence["simulated_effect_count"] is not None
        else len(effects)
    )

    a = {
        **window_eval["checks"],
        "window_holds": window_eval["window_holds"],
        "effect_count_is_one": len(effects) == 1,
        "effect_status_committed": bool(effects) and effects[0]["status"] == "COMMITTED",
        "effect_action_is_execute_refund": bool(effects) and effects[0]["action"] == EFFECT_ACTION,
        "operation_id_not_the_key": bool(
            effects and effects[0]["operation_id"] != effects[0]["idempotency_key"]
        ),
        "payload_hash_binding": bool(
            effects and effects[0]["payload_hash"] == expected_payload_hash
        ),
        "effect_marker_operation_bound": bool(
            marker and effects and marker["operation_id"] == effects[0]["operation_id"]
        ),
        "tool_calls_total_is_two": args_check["tool_calls_total_is_two"],
        "tool_args_consistent": args_check["pass"],
        "step_contract": step_check["pass"],
        "created_audit_is_one": effect_evidence["created_audits"] == 1,
        "committed_audit_is_one": effect_evidence["committed_audits"] == 1,
        "replayed_audit_is_one": effect_evidence["replayed_audits"] == 1,
        "ledger_committed_events": ledger_events_check["pass"],
        "tool_completion_replay": completion_check["pass"],
        "result_digest_binding": bool(
            result_digest and completion_digests == [result_digest]
        ),
        "kill_count_is_one": len(kill_markers) == 1,
        "recovery_count_is_one": len(run_completed_markers) == 1,
        "simulated_effects_is_one": simulated_effects == 1,
        "result_reused_after_recovery": (
            effect_evidence["replayed_audits"] >= 1 or present_after
        ),
        "effect_result_present_after_recovery": present_after,
        "run_completed": (
            run_completed_marker is not None and exit2 == 0 and run_status == "completed"
        ),
    }
    verdict = "PASS" if all(a.values()) else "FAIL"

    result = {
        "run_id": run_id,
        "candidate": candidate,
        "scenario": scenario,
        "profile": profile,
        "worker_contract": (
            WORKER_CONTRACT_FORMAL if profile == PROFILE_FORMAL else WORKER_CONTRACT_STUB
        ),
        "worker_module": worker_module,
        "verdict": verdict,
        "window": window,
        "parent_pid": parent_pid,
        "source_git_commit": git_state["source_git_commit"],
        "source_git_dirty": git_state["source_git_dirty"],
        "dependency_lock_hash": _dependency_lock_hash(),
        "database_version": _db_version_cached(),
        "worker1": worker1,
        "worker2": worker2,
        "tool_calls_total": len(tool_call_events),
        "created_audits": effect_evidence["created_audits"],
        "committed_audits": effect_evidence["committed_audits"],
        "replayed_audits": effect_evidence["replayed_audits"],
        "simulated_effects": simulated_effects,
        "kill_count": len(kill_markers),
        "recovery_count": len(run_completed_markers),
        "payload_hash_algorithm": "atlas_eval.effects.canonical_payload_hash",
        "expected_args_digest": args_digest,
        "expected_payload_hash": expected_payload_hash,
        "thread_id": f"t1-{run_id}",
        "agno_session_id": agno_session,
        "framework_state_before_recovery": state_before_detail,
        "framework_state_after_recovery": state_after_detail,
        "assertions": a,
        "experiment_started_at": started_at,
        "experiment_finished_at": finished_at,
    }

    _write(workdir / "manifest.json", {
        "run_id": run_id, "candidate": candidate, "scenario": scenario,
        "tenant_id": tenant_id,
        "crash_point": CrashPoint.AFTER_EFFECT_COMMIT.value,
        "parent_pid": parent_pid,
        "worker_module": worker_module,
        "profile": profile,
        "worker_contract": result["worker_contract"],
        "source_git_commit": git_state["source_git_commit"],
        "source_git_dirty": git_state["source_git_dirty"],
        "dependency_lock_hash": _dependency_lock_hash(),
        "database_version": _db_version_cached(),
        "payload_hash_algorithm": result["payload_hash_algorithm"],
        "tool_calls_total": result["tool_calls_total"],
        "created_audits": result["created_audits"],
        "committed_audits": result["committed_audits"],
        "replayed_audits": result["replayed_audits"],
        "simulated_effects": result["simulated_effects"],
        "kill_count": result["kill_count"],
        "recovery_count": result["recovery_count"],
        "window": window,
        "experiment_started_at": started_at,
        "experiment_finished_at": finished_at,
    })
    _write(workdir / "config.json", cfg1)
    _write(workdir / "worker_1.json", worker1)
    _write(workdir / "worker_2.json", worker2)
    (workdir / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False, default=str) for e in events),
        encoding="utf-8",
    )
    _write(workdir / "crash_markers.json", all_markers)
    _write(workdir / "framework_state_before_crash.json", state_before_detail)
    _write(workdir / "framework_state_after_recovery.json", state_after_detail)
    _write(workdir / "step_execution.json", step_exec)
    _write(workdir / "effect_evidence.json", effect_evidence)
    _write(workdir / "assertions.json", a)
    _write(workdir / "result.json", result)

    md = [
        f"# T2 crash-window run {run_id}", "",
        f"- profile: `{profile}` ({result['worker_contract']}); "
        f"candidate: `{candidate}`; scenario: `{scenario}`; "
        f"crash_point: `{CrashPoint.AFTER_EFFECT_COMMIT.value}`",
        f"- verdict: **{verdict}**; window_holds: **{a['window_holds']}**",
        f"- source: {git_state['source_git_commit']} (dirty={git_state['source_git_dirty']})",
        f"- worker1: pid={worker1['pid']} exit={worker1.get('exit_code')} "
        f"killed_properly={worker1.get('killed_properly')}",
        f"- worker2 exit={worker2.get('exit_code')}; run_completed={worker2.get('run_completed_marker')}",
        f"- counters: tool_calls={result['tool_calls_total']} "
        f"created={result['created_audits']} committed={result['committed_audits']} "
        f"replayed={result['replayed_audits']} simulated_effects={result['simulated_effects']} "
        f"kill={result['kill_count']} recovery={result['recovery_count']}",
        "", "## Assertions", "",
    ] + [f"- {k}: {v}" for k, v in a.items()]
    (workdir / "result.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return T2RunResult(result)
