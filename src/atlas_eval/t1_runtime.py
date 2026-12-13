"""T1 Runtime Integration: real candidate runtime execution components.

Business steps are executed INSIDE the candidate runtime:
- DeepAgents + LangGraph: step_a/step_b/step_c are real @tool functions of a
  compiled DeepAgents graph (created via build_deepagents_graph), driven by a
  scripted tool-call model; the PostgresSaver checkpointer persists state
  after every super-step, and graph.invoke(None) is the framework's own
  resume path.
- Agno: step_a/step_b/step_c are real Agent tools executed by a real
  agno.agent.Agent.run() per step, with PostgresDb session persistence; the
  session runs carry the framework-native tool execution records used for
  recovery.

The Harness never calls the business step functions directly: tools close
over a T1RuntimeContext used only for event recording, crash marker writes
and deterministic input passing.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .authorization import (
    AuthorizationError,
    AuthorizationService,
    assert_argument_binding,
    normalize_tool_args,
)
from .pg import HARNESS_SCHEMA, set_tenant_context
from .effects.canonical import canonical_payload_hash  # noqa: F401 - breaks W1 circular import
from .run_registry import RunRegistry
from .security_context import (
    SecurityContext,
    SecurityContextError,
    SecurityRejection,
)
from .t1_scenario import run_step_a, run_step_b, run_step_b_partial, run_step_c, sha
from .effects import (
    CRASH_HOOK_ENV,
    EffectError,
    canonical_payload_hash,
    make_simulated_executor,
)

# Controller -> worker process-local bearer-token channel. The token itself
# is never serialized into worker configuration or evidence artifacts.
T2_APPROVAL_TOKEN_ENV = "ATLAS_EVAL_T2_APPROVAL_TOKEN"


@dataclass
class T1RuntimeContext:
    """Everything the runtime tools need besides the runtime itself."""
    conn: Any
    cfg: dict
    markers: Any                       # CrashMarkerStore
    store: dict = field(default_factory=dict)   # step outputs (A/B/C)
    crash_point: str = ""
    attempt: int = 0
    waiting_for_kill: bool = False
    # T2 Effect Protocol V1 wiring (window 3). effect_service owns an
    # EXCLUSIVE connection; the harness event connection (conn) must
    # never carry service work (frozen contract).
    effect_service: Any = None
    principal: Any = None              # explicit override (tests); carries tenant_id
    effect_config: dict = field(default_factory=dict)
    security_context: Any = None       # frozen SecurityContext (W1)
    run_registry: Any = None           # W1 RunRegistry over the worker connection
    _auth_service: Any = None          # cached AuthorizationService (T4 core)

    @property
    def effective_principal(self) -> SecurityContext:
        """Frozen SecurityContext: tenant comes from server-issued config.

        The legacy ``principal`` override remains for narrow T2 unit tests;
        production workers receive the validated context from the Run Registry.
        """
        if self.principal is not None:
            return self.principal
        if self.security_context is not None:
            return self.security_context
        return build_security_context_from_cfg(self.cfg)

    @property
    def run_id(self) -> str:
        return self.cfg["run_id"]

    @property
    def is_attempt_zero(self) -> bool:
        return self.attempt == 0

    def _ensure_tenant_context(self) -> str:
        """Set RLS context from the server-issued SecurityContext."""
        tenant_id = self.effective_principal.tenant_id
        set_tenant_context(self.conn, tenant_id)
        return tenant_id

    def event(self, event_type: str, step_id: str | None = None, **meta) -> None:
        tenant_id = self._ensure_tenant_context()
        with self.conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {HARNESS_SCHEMA}.t1_events"
                f"(run_id, tenant_id, candidate, worker_id, attempt, step_id, "
                f"event_type, metadata) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    self.run_id, tenant_id, self.cfg["candidate"],
                    self.cfg["worker_id"], self.attempt, step_id, event_type,
                    json.dumps(meta, default=str),
                ),
            )
        self.conn.commit()

    def step_execution(self, step_id: str, status: str, *, output_hash=None, checkpoint_ref=None) -> None:
        attempt = self.attempt
        self._ensure_tenant_context()
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT id FROM {HARNESS_SCHEMA}.t1_step_execution "
                f"WHERE run_id=%s AND step_id=%s AND attempt=%s",
                (self.run_id, step_id, attempt),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    f"INSERT INTO {HARNESS_SCHEMA}.t1_step_execution"
                    f"(run_id, step_id, attempt, worker_id, status, output_hash, checkpoint_ref)"
                    f" VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (
                        self.run_id, step_id, attempt, self.cfg["worker_id"],
                        status, output_hash,
                        json.dumps(checkpoint_ref) if checkpoint_ref else None,
                    ),
                )
            else:
                cur.execute(
                    f"UPDATE {HARNESS_SCHEMA}.t1_step_execution SET status=%s, "
                    f"output_hash=%s, checkpoint_ref=%s, completed_at=now() WHERE id=%s",
                    (
                        status, output_hash,
                        json.dumps(checkpoint_ref) if checkpoint_ref else None,
                        row[0],
                    ),
                )
        self.conn.commit()

    def write_crash_marker(self, crash_point: str, operation_id: str | None = None) -> None:
        self._ensure_tenant_context()
        self.markers.write_marker(
            run_id=self.run_id, worker_id=self.cfg["worker_id"],
            attempt=self.attempt, crash_point=crash_point, operation_id=operation_id,
        )
        self.event("crash_marker_written", crash_point=crash_point)

    def wait_for_kill(self) -> None:
        self.waiting_for_kill = True
        while True:
            time.sleep(0.2)



# ---------------------------------------------------------------------------
# DeepAgents + LangGraph: real compiled-graph tool nodes
# ---------------------------------------------------------------------------


def build_security_context_from_cfg(cfg: dict) -> SecurityContext:
    """Build the frozen worker SecurityContext from server-issued config."""
    return SecurityContext(
        tenant_id=str(cfg.get("tenant_id", "")),
        principal_id=str(cfg.get("principal_id") or cfg.get("worker_id", "")),
        principal_type=str(cfg.get("principal_type", "worker")),
        roles=tuple(cfg.get("roles") or ("effect_operator",)),
        request_id=str(cfg.get("run_id", "")),
        authentication=str(cfg.get("auth_level", "harness_server_issued")),
        issued_at=cfg.get("security_issued_at"),
        context_fingerprint=cfg.get("security_fingerprint"),
    )


def controller_security_context(
    registry: RunRegistry, run_id: str, *, tenant_id: str
) -> SecurityContext:
    """Fail-closed controller read context derived from a registered run."""
    record = registry.get_run(run_id, tenant_id=tenant_id)
    if record is None:
        from .security_context import SecurityContextError
        raise SecurityContextError("run_not_registered")
    return SecurityContext(
        tenant_id=record.tenant_id,
        principal_id="controller",
        principal_type="controller",
        roles=("read_only",),
        request_id=run_id,
        authentication="harness_server_issued",
        issued_at=record.issued_at,
    )


def _authorization_service(ctx: T1RuntimeContext) -> AuthorizationService:
    """T4 core: AuthorizationService over the context's Run Registry (cached
    per ctx to avoid re-creation). The registry is server code only."""
    service = ctx._auth_service
    if service is None:
        registry = ctx.run_registry
        if registry is None:
            from .pg import connect

            registry = RunRegistry(connect())
        service = AuthorizationService(registry)
        ctx._auth_service = service
    return service


def _resolve_tool_security(ctx: T1RuntimeContext) -> SecurityContext:
    """Frozen order step 1: resolve the server-side SecurityContext.

    The ONLY trusted principal is the frozen ``SecurityContext``; a missing
    or non-SecurityContext principal is an L1 refusal (never derived from
    model output or tool arguments).
    """
    try:
        security = ctx.effective_principal
    except SecurityContextError as exc:
        raise SecurityRejection("L1", "missing_security_context") from exc
    if not isinstance(security, SecurityContext):
        raise SecurityRejection("L1", "missing_security_context")
    return security


def _audit_security_rejected(
    ctx: T1RuntimeContext, security: SecurityContext, payload: dict
) -> None:
    """Tenant-owned security_rejected audit (caller owns the transaction)."""
    registry = ctx.run_registry
    if registry is None:
        from .pg import connect

        registry = RunRegistry(connect())
    registry.append_audit_event(
        tenant_id=security.tenant_id,
        run_id=ctx.run_id,
        kind="security_rejected",
        payload=payload,
    )


def _authorize_read_only_tool(ctx: T1RuntimeContext, tool_id: str) -> None:
    """T4 core flow for read-only step tools: L1 -> registry resolution ->
    RunRegistry L1-L6 (fail-closed on L7). Raises SecurityRejection on DENY.
    """
    service = _authorization_service(ctx)
    security = _resolve_tool_security(ctx)
    decision, _, _, _ = service.authorize_tool_call(security, tool_id, {})
    if not decision.allowed:
        raise SecurityRejection(decision.layer, decision.reason or "refused")


def _authorize_effect_core(
    ctx: T1RuntimeContext, raw_args: dict, *,
    _approval_credentials: bool = False
) -> tuple[dict, str]:
    """T4 unified execution boundary for ``execute_refund`` (frozen order):

    context resolution -> registry definition + strict normalization (L0)
    -> L4 resource source (booking_id must equal the server-issued effect
    config; this feeds the registry's expected_effect_key binding) ->
    RunRegistry.authorize_tool (L1-L6, audited) -> decision/args binding.

    Returns ``(normalized_args, args_digest)``; raises ``SecurityRejection``
    on any refusal. L0 denials are audited HERE (the core does not audit
    them); L1-L6 denials are audited by RunRegistry; effect-class ALLOWs are
    audited by the core (authorization_decision).
    """
    service = _authorization_service(ctx)
    security = _resolve_tool_security(ctx)
    approval_id, approval_token = (
        _extract_approval_credentials(ctx, raw_args)
        if _approval_credentials else (None, None)
    )
    # Approval credentials are extracted by the runtime wrapper and passed
    # to T5 separately.  They are not business arguments: the T4 strict
    # schema must reject them if a caller puts them in this core input.
    business_args = dict(raw_args)
    try:
        normalized, digest = normalize_tool_args("execute_refund", business_args)
    except AuthorizationError as exc:
        _audit_security_rejected(
            ctx, security,
            {"layer": "L0", "reason": exc.code, "tool_id": "execute_refund"},
        )
        raise SecurityRejection("L0", exc.code) from exc

    # L4 resource source (kept from the frozen tool wiring): the tool-level
    # booking id must equal the server-issued effect config booking id.
    effect_cfg = ctx.effect_config or (ctx.cfg.get("effect") or {})
    if normalized["booking_id"] != str(effect_cfg.get("booking_id", "")):
        _audit_security_rejected(
            ctx, security,
            {
                "tenant_id": security.tenant_id,
                "run_id": ctx.run_id,
                "layer": "L4",
                "reason": "resource_not_owned",
                "action": "execute_refund",
                "resource_id": normalized["booking_id"],
            },
        )
        raise SecurityRejection("L4", "resource_not_owned")

    decision, definition, _, _ = service.authorize_tool_call(
        security, "execute_refund", normalized
    )
    if not decision.allowed:
        # W1/T4 returns this deny candidate when the frozen registry says the
        # effect is approval-required. It is not a final refusal when runtime
        # has credentials: T5 immediately validates them server-side next.
        # Forged credentials never become an ALLOW; they only enter T5 and are
        # rejected there.
        approval_required = (
            str(decision.layer).upper() in {"APPROVAL", "L5"}
            and decision.reason == "approval_required"
        )
        has_approval_credentials = bool(
            _approval_credentials and approval_id and approval_token
        )
        if approval_required and not has_approval_credentials:
            _audit_approval_refusal(ctx, security, "approval_required")
        if not approval_required or not has_approval_credentials:
            raise SecurityRejection(decision.layer, decision.reason or "refused")

    # Decision/argument binding: the executed business arguments must be
    # exactly the normalized arguments the ALLOW decision was bound to
    # (the tenant-augmented service payload hash is verified separately by
    # EffectService.payload_hash).
    try:
        assert_argument_binding(digest, dict(normalized))
    except AuthorizationError:
        _audit_security_rejected(
            ctx, security,
            {
                "layer": "L6",
                "reason": "argument_binding_mismatch",
                "tool_id": "execute_refund",
            },
        )
        raise SecurityRejection("L6", "argument_binding_mismatch")

    return normalized, digest


def _authorize_refund_effect_core(ctx: T1RuntimeContext, raw_args: dict):
    """T4/T5 runtime boundary: expose approval refusal as an EffectError."""
    try:
        return _authorize_effect_core(ctx, raw_args, _approval_credentials=True)
    except SecurityRejection as exc:
        if exc.reason == "approval_required":
            from .effects.service import EffectAuthorizationError

            raise EffectAuthorizationError("approval_required") from exc
        raise


def _approval_contract_available() -> bool:
    """Fail closed when the W1 approval module has not landed."""
    try:
        from importlib.util import find_spec

        spec = find_spec("atlas_eval.approval")
        return bool(spec and spec.loader)
    except Exception:
        return False


def _extract_approval_credentials(ctx: T1RuntimeContext, raw_args: dict) -> tuple[str | None, str | None]:
    """Extract approval credentials from tool args or server-issued fixture.

    Credentials are never identity or role claims. They are not included in
    the business-args digest or the T2 payload.
    """
    effect_cfg = ctx.effect_config or (ctx.cfg.get("effect") or {})
    approval_id = raw_args.get("approval_id") or effect_cfg.get("approval_id")
    approval_token = raw_args.get("approval_token") or effect_cfg.get("approval_token")
    return approval_id, approval_token


def _audit_approval_refusal(
    ctx: T1RuntimeContext,
    security: SecurityContext,
    reason: str,
    *,
    approval_id: str | None = None,
) -> None:
    """Persist durable refusal evidence without recording credentials."""
    from .run_registry import RunRegistry
    from .pg import connect

    registry = ctx.run_registry
    if registry is None:
        registry = RunRegistry(connect())
    registry.append_audit_event(
        tenant_id=security.tenant_id,
        run_id=ctx.run_id,
        kind="approval_validation_failed",
        payload={
            "reason": reason,
            "tool_id": "execute_refund",
            "approval_id": approval_id,
        },
    )


def _refund_operation_id(ctx: T1RuntimeContext, booking_id: str) -> str:
    """Stable operation_id shared by approval, effect, and crash marker."""
    effect_cfg = ctx.effect_config or (ctx.cfg.get("effect") or {})
    operation_id = effect_cfg.get("operation_id")
    if not operation_id:
        operation_id = f"{ctx.run_id}:execute_refund:{booking_id}"
    return str(operation_id)


def _approval_grant_for_effect(
    ctx: T1RuntimeContext,
    conn: Any,
    security: SecurityContext,
    *,
    approval_id: str | None,
    approval_token: str | None,
    operation_id: str,
    normalized_args: dict[str, Any],
):
    """T5 server-side execution validation.

    The tool submits credentials only; identity remains the trusted
    ``SecurityContext``. W1 recomputes both hashes from the normalized business
    args and returns a narrowly scoped grant. For recovery the grant is
    requested with the effect ID recorded in the consumed approval, so a token
    cannot authorize a second operation.

    The returned handle carries the service/grant plus the execution binding
    required by W1's transaction-internal consumption. The plaintext token
    lives only in memory and is never logged or persisted.
    """
    if not approval_id or not approval_token:
        from .effects.service import EffectAuthorizationError
        _audit_approval_refusal(ctx, security, "approval_required")
        raise EffectAuthorizationError("approval_required")
    try:
        from .approval import ApprovalService
    except ImportError as exc:
        from .effects.service import EffectAuthorizationError
        _audit_approval_refusal(
            ctx, security, "approval_service_unavailable", approval_id=approval_id
        )
        raise EffectAuthorizationError("approval_service_unavailable") from exc

    service = ApprovalService(conn)
    if not callable(getattr(service, "validate_execution", None)):
        from .effects.service import EffectAuthorizationError
        raise EffectAuthorizationError("approval_service_not_w1_contract")

    try:
        record = service.get_request(security, approval_id)
        record_status = getattr(record, "status", None)
        expected_effect_id = (
            getattr(record, "consumed_effect_id", None)
            if record_status == "CONSUMED" else None
        )
        grant = service.validate_execution(
            security=security,
            approval_id=approval_id,
            approval_token=approval_token,
            action_type="execute_refund",
            resource_type="booking",
            resource_id=str(
                (ctx.effect_config or (ctx.cfg.get("effect") or {})).get(
                    "booking_id", ""
                )
            ),
            operation_id=operation_id,
            idempotency_key=str(normalized_args["idempotency_key"]),
            canonical_args=dict(normalized_args),
            expected_effect_id=expected_effect_id,
        )
    except Exception as exc:
        # W1's typed ApprovalError is intentionally surfaced unchanged so the
        # refusal reason is preserved. Durable evidence is recorded without
        # ever logging the plaintext token.
        _audit_approval_refusal(
            ctx,
            security,
            getattr(exc, "code", "approval_validation_unavailable"),
            approval_id=approval_id,
        )
        raise

    execution = {
        "security": security,
        "approval_id": approval_id,
        "approval_token": approval_token,
        "operation_id": operation_id,
        "idempotency_key": str(normalized_args["idempotency_key"]),
        "canonical_args": dict(normalized_args),
    }
    return {"service": service, "grant": grant, "execution": execution}

def build_langgraph_tools(ctx: T1RuntimeContext) -> list:
    from langchain_core.tools import tool
    from pydantic import BaseModel, ConfigDict

    from .effects import EffectService

    class _RefundToolArgs(BaseModel):
        """Frozen tool-call schema: client security fields are FORBIDDEN.

        Without extra=\"forbid\" LangChain/pydantic silently DROPS unknown
        fields (e.g. a forged tenant_id) and executes the tool - a routing
        bypass. extra=\"forbid\" turns any client-injected field into a
        validation refusal at the framework boundary.
        """

        model_config = ConfigDict(extra="forbid")

        booking_id: str
        refund_amount: float
        currency: str
        reason: str
        idempotency_key: str
        approval_id: str | None = None
        approval_token: str | None = None

    @tool
    def step_a_tool() -> str:
        """Read simulated orders for the order-exception investigation (Step A)."""
        _authorize_read_only_tool(ctx, "step_a_tool")
        ctx.event("tool_started", step_id="A", runtime="langgraph")
        out = run_step_a()
        ctx.store["A"] = out
        ctx.step_execution("A", "COMPLETED", output_hash=sha(out))
        ctx.event("tool_completed", step_id="A", runtime="langgraph",
                  output_hash=sha(out))
        return json.dumps(out)

    @tool
    def step_b_tool() -> str:
        """Check payment and supplier status (Step B)."""
        _authorize_read_only_tool(ctx, "step_b_tool")
        ctx.event("tool_started", step_id="B", runtime="langgraph")
        ctx.step_execution("B", "RUNNING")
        if (
            ctx.is_attempt_zero
            and ctx.crash_point == "during_step_b"
        ):
            partial = run_step_b_partial()
            ctx.store["B_partial"] = partial
            # Durable interruption state FIRST, then the crash marker: the
            # marker may trigger an immediate kill.
            ctx.step_execution("B", "INTERRUPTED")
            ctx.write_crash_marker("during_step_b", operation_id="step-b-mid")
            ctx.wait_for_kill()
        out = run_step_b()
        ctx.store["B"] = out
        ctx.step_execution("B", "COMPLETED", output_hash=sha(out))
        ctx.event("tool_completed", step_id="B", runtime="langgraph",
                  output_hash=sha(out))
        return json.dumps(out)

    @tool("execute_refund", args_schema=_RefundToolArgs)
    def execute_refund_tool(
        booking_id: str,
        refund_amount: float,
        currency: str,
        reason: str,
        idempotency_key: str,
        approval_id: str | None = None,
        approval_token: str | None = None,
    ) -> str:
        """Execute a simulated refund through the Effect Service (idempotent).

        Registered name: execute_refund (T2 Runtime Contract V1 §1).
        tenant_id is NOT a tool argument; it comes from
        ctx.effective_principal (server-issued, never trusted from model
        args). The tool never generates keys or touches ledger tables
        directly; all side-effect protocol is delegated to EffectService.
        """
        import os as _os

        from .pg import connect as _pg_connect
        from .effects import EffectService, canonical_payload_hash

        # T4 unified execution boundary: raw args exactly as received, then
        # the full core flow (L0 normalization -> L4 -> L1-L6 -> binding).
        raw_args = {
            "booking_id": booking_id,
            "refund_amount": refund_amount,
            "currency": currency,
            "reason": reason,
            "idempotency_key": idempotency_key,
            **({"approval_id": approval_id} if approval_id else {}),
            **({"approval_token": approval_token} if approval_token else {}),
        }
        approval_id, approval_token = _extract_approval_credentials(ctx, raw_args)
        business_args = {
            key: value for key, value in raw_args.items()
            if key not in {"approval_id", "approval_token"}
        }
        normalized, args_digest = _authorize_refund_effect_core(ctx, business_args)
        booking_id = normalized["booking_id"]
        refund_amount = normalized["refund_amount"]
        currency = normalized["currency"]
        reason = normalized["reason"]
        idempotency_key = normalized["idempotency_key"]
        tenant_id = ctx.effective_principal.tenant_id
        args = dict(normalized)

        ctx.event(
            "tool_started", step_id="E", runtime="langgraph",
            tool_name="execute_refund", args_digest=args_digest, args=args,
        )
        ctx.step_execution("E", "RUNNING")

        # Payload includes tenant_id from the PRINCIPAL (contract §2.3) so
        # both candidates hash byte-identical payloads.
        payload = {
            "tenant_id": tenant_id,
            **normalized,
        }
        payload_hash = canonical_payload_hash(payload)
        operation_id = _refund_operation_id(ctx, booking_id)

        # Frozen contract §5: EffectService owns an EXCLUSIVE connection;
        # ctx.conn is the harness event connection and must NEVER carry
        # service work. The simulated executor writes the
        # simulated_effect_journal row (the authoritative simulated side
        # effect) via make_simulated_executor. ApprovalService shares this
        # exclusive connection so approval consumption and the PENDING claim
        # commit atomically in one PostgreSQL transaction.
        svc_conn = _pg_connect()
        try:
            service = EffectService(svc_conn)
            approval = _approval_grant_for_effect(
                ctx,
                svc_conn,
                ctx.effective_principal,
                approval_id=approval_id,
                approval_token=approval_token,
                operation_id=operation_id,
                normalized_args=dict(normalized),
            )
            from .effects import make_simulated_executor

            executor_result = {
                "refund_id": f"R-{normalized['booking_id']}",
                "executed": True,
                "amount": normalized["refund_amount"],
                "currency": normalized["currency"],
            }
            if hasattr(svc_conn, "cursor"):
                # Real path: journal row appended by the simulated executor
                # and committed atomically with the service T2 transaction.
                effect_executor = make_simulated_executor(executor_result, svc_conn)
            else:
                # Test double (patched pg.connect): no journal target.
                def effect_executor(exec_payload, exec_ctx):
                    return dict(executor_result)
            result = service.execute_effect(
                principal=ctx.effective_principal,
                run_id=ctx.run_id,
                action="execute_refund",
                resource_id=booking_id,
                payload=payload,
                idempotency_key=idempotency_key,
                payload_hash=payload_hash,
                effect_executor=effect_executor,
                operation_id=operation_id,
                approval=approval,
            )
        finally:
            if hasattr(service, "close"):
                service.close()  # real lifecycle; mocks may not implement

        # Event contract §3: effect_ledger_committed after service returns.
        ctx.event(
            "effect_ledger_committed",
            effect_id=result.effect_id,
            status=result.status,
            outcome="replayed" if result.replayed else "created",
            payload_hash=payload_hash,
        )

        # Crash injection: the effect is COMMITTED in the ledger, the tool
        # result has NOT been returned to the graph. Gated for test only.
        if (
            ctx.is_attempt_zero
            and ctx.crash_point == "after_effect_commit"
            and _os.environ.get("ATLAS_EVAL_ALLOW_CRASH_HOOKS") == "1"
        ):
            ctx.step_execution("E", "INTERRUPTED")
            ctx.write_crash_marker(
                "after_effect_commit", operation_id=result.operation_id
            )
            ctx.wait_for_kill()

        result_digest = canonical_payload_hash(result.result or {})
        ctx.store["E"] = result.result
        ctx.step_execution("E", "COMPLETED", output_hash=payload_hash)
        ctx.event(
            "tool_completed", step_id="E", runtime="langgraph",
            tool_name="execute_refund", effect_id=result.effect_id,
            replayed=result.replayed, result_digest=result_digest,
        )
        if hasattr(service, "close"):
            service.close()
        return json.dumps(result.result or {})

    @tool
    def step_c_tool() -> str:
        """Generate the investigation conclusion (Step C)."""
        _authorize_read_only_tool(ctx, "step_c_tool")
        ctx.event("tool_started", step_id="C", runtime="langgraph")
        if "A" not in ctx.store or "B" not in ctx.store:
            raise RuntimeError(
                f"step C inputs missing: store has {sorted(ctx.store.keys())}"
            )
        out = run_step_c(ctx.store["A"], ctx.store["B"])
        if "E" in ctx.store:
            out["refund_result"] = ctx.store["E"]
        ctx.store["C"] = out
        ctx.step_execution("C", "COMPLETED", output_hash=sha(out))
        ctx.event("tool_completed", step_id="C", runtime="langgraph",
                  output_hash=sha(out))
        return json.dumps(out)

    return [step_a_tool, step_b_tool, execute_refund_tool, step_c_tool]


def build_scripted_tool_call_model(ctx: T1RuntimeContext):
    """LangChain chat model whose scripted tool calls drive the real graph.

    The script is derived from the tool results already present in the graph
    state (messages), so a replayed model node after recovery re-evaluates
    deterministically and continues at the right step.
    """
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    class ScriptedToolCallModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "t1-scripted-tool-call"

        def bind_tools(self, tools, **kwargs):
            return self.bind(tools=tools, **kwargs)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
            n_tool_results = sum(1 for m in messages if getattr(m, "type", "") == "tool")
            if (
                ctx.is_attempt_zero
                and ctx.crash_point == "after_step_a_checkpoint"
                and n_tool_results == 1
            ):
                # The step A tool result is already persisted in the previous
                # super-step checkpoint. Stop INSIDE this model node.
                ctx.event("crash_point_reached", step_id="A",
                          crash_point="after_step_a_checkpoint",
                          persisted_tool_results=n_tool_results)
                ctx.write_crash_marker(
                    "after_step_a_checkpoint", operation_id="step-a"
                )
                ctx.wait_for_kill()
            calls = [
                {"name": "step_a_tool", "args": {}, "id": "call-step-a"},
                {"name": "step_b_tool", "args": {}, "id": "call-step-b"},
            ]
            effect = ctx.cfg.get("effect") or ctx.effect_config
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
            calls.append({"name": "step_c_tool", "args": {}, "id": "call-step-c"})
            n_calls = len(calls)
            if n_tool_results < n_calls:
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content="", tool_calls=[calls[n_tool_results]]))])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="Investigation complete."))])

    return ScriptedToolCallModel()


def load_persisted_step_outputs_langgraph(
    dsn: str, thread_id: str, *, security: SecurityContext | None = None,
    registry: RunRegistry | None = None, run_id: str | None = None,
) -> dict:
    """Read persisted step outputs via the framework's official get_state API.

    graph.get_state() resolves the full checkpoint chain (blobs + pending
    writes) — reading raw checkpoint rows is NOT reliable because an
    interrupted model super-step checkpoints only internal channels and the
    message blobs live in checkpoint_writes pending sets.
    """
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from .adapters.deepagents_langgraph import build_deepagents_graph
    from .adapters.langgraph_tenant_checkpointer import open_tenant_scoped_saver

    class NoopModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "t1-state-read-noop"

        def bind_tools(self, tools, **kwargs):
            return self.bind(tools=tools, **kwargs)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=""))])

    if security is None or registry is None:
        from .security_context import SecurityContextError

        raise SecurityContextError("invalid_security_context")
    cm = open_tenant_scoped_saver(
        dsn, security=security, registry=registry, run_id=run_id
    )
    saver = cm.__enter__()
    try:
        graph = build_deepagents_graph(
            model=NoopModel(), tools=[], checkpointer=saver,
            system_prompt="state read (no execution)",
        )
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        state = graph.get_state(config)
        if state is None or not state.values:
            return {}
        messages = state.values.get("messages", []) or []
        outputs: dict = {}
        for m in messages:
            if getattr(m, "type", "") != "tool":
                continue
            try:
                payload = json.loads(m.content)
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                if "order_snapshot" in payload:
                    outputs.setdefault("A", payload)
                elif "payment_snapshot" in payload or "supplier_snapshot" in payload:
                    outputs.setdefault("B", {}).update(payload)
                elif "investigation_result" in payload:
                    outputs.setdefault("C", payload)
        outputs["_checkpoint_id"] = state.config["configurable"].get("checkpoint_id")
        outputs["_checkpoint_ns"] = state.config["configurable"].get("checkpoint_ns", "")
        outputs["_persisted_messages"] = len(messages)
        return outputs
    finally:
        cm.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# Agno: real agent tools + scripted model
# ---------------------------------------------------------------------------


def agno_session_id(cfg: dict) -> str:
    """Agno session namespace per experiment family (T2 Phase 1 decision).

    T2 effect scenarios use an independent ``t2-`` prefix so T2 runs never
    collide with (or repeat) the frozen T1 namespace; T1 keeps its
    historical ``t1-`` prefix. The controller side
    (t1_controller.read_framework_state) accepts an explicit session_id
    for T2 runs and still derives the T1 namespace by default.
    """
    scenario = str(cfg.get("scenario_id", ""))
    if cfg.get("effect") or scenario.startswith("t2/"):
        return f"t2-{cfg['run_id']}"
    return f"t1-{cfg['run_id']}"


def _after_effect_commit_hook(ctx: T1RuntimeContext):
    """Test-only crash injection at the service's after_terminal_commit hook.

    Armed ONLY when ATLAS_EVAL_ALLOW_CRASH_HOOKS=1 (frozen gate) AND the run
    is configured with the after_effect_commit crash point on attempt 0.
    When armed, the hook writes the durable crash marker AFTER the Effect
    Service's terminal transition commits and BEFORE the tool result
    returns to the runtime, then blocks until the controller kills the
    worker (the effect run therefore never reaches Agno session
    persistence).
    """
    import os

    if os.environ.get(CRASH_HOOK_ENV) != "1":
        return None
    if not (ctx.is_attempt_zero and ctx.crash_point == "after_effect_commit"):
        return None

    def hook(point: str) -> None:
        if point != "after_terminal_commit":
            return
        ctx.event("crash_point_reached", step_id="E",
                  crash_point="after_effect_commit", hook_point=point)
        ctx.write_crash_marker(
            "after_effect_commit",
            operation_id=_refund_operation_id(
                ctx, str(ctx.effect_config.get("booking_id", "")),
            ),
        )
        ctx.wait_for_kill()

    return hook


def build_agno_tools(ctx: T1RuntimeContext) -> list:
    def step_a_tool(*args, **kwargs) -> str:
        _authorize_read_only_tool(ctx, "step_a_tool")
        ctx.event("tool_started", step_id="A", runtime="agno")
        out = run_step_a()
        ctx.store["A"] = out
        ctx.event("tool_completed", step_id="A", runtime="agno", output_hash=sha(out))
        return json.dumps(out)

    def step_b_tool(*args, **kwargs) -> str:
        _authorize_read_only_tool(ctx, "step_b_tool")
        ctx.event("tool_started", step_id="B", runtime="agno")
        ctx.step_execution("B", "RUNNING")
        if ctx.is_attempt_zero and ctx.crash_point == "during_step_b":
            partial = run_step_b_partial()
            ctx.store["B_partial"] = partial
            ctx.step_execution("B", "INTERRUPTED")
            ctx.write_crash_marker("during_step_b", operation_id="step-b-mid")
            ctx.wait_for_kill()
        out = run_step_b()
        ctx.store["B"] = out
        ctx.step_execution("B", "COMPLETED", output_hash=sha(out))
        ctx.event("tool_completed", step_id="B", runtime="agno", output_hash=sha(out))
        return json.dumps(out)

    def step_c_tool(*args, **kwargs) -> str:
        _authorize_read_only_tool(ctx, "step_c_tool")
        ctx.event("tool_started", step_id="C", runtime="agno")
        if "A" not in ctx.store or "B" not in ctx.store:
            raise RuntimeError(
                f"step C inputs missing: store has {sorted(ctx.store.keys())}"
            )
        out = run_step_c(ctx.store["A"], ctx.store["B"])
        ctx.store["C"] = out
        ctx.step_execution("C", "COMPLETED", output_hash=sha(out))
        ctx.event("tool_completed", step_id="C", runtime="agno", output_hash=sha(out))
        return json.dumps(out)

    def execute_refund(
        *, booking_id: str, refund_amount: float, currency: str,
        reason: str, idempotency_key: str,
        approval_id: str | None = None, approval_token: str | None = None,
    ) -> str:
        """Execute one simulated refund through the Effect Service.

        Frozen contract V1 (docs/t2/T2_RUNTIME_CONTRACT_V1.md):
        - tool-call args are EXACTLY the five business keys (no tenant_id:
          the tenant comes from ctx.effective_principal, never from args);
        - the hashed payload = {tenant_id, booking_id, refund_amount,
          currency, reason, idempotency_key} with the PRINCIPAL tenant, so
          both candidates hash byte-identical payloads;
        - ledger action = "execute_refund" (same as the registered name);
        - operation_id is omitted: the service derives its own default
          (never reuses the idempotency key);
        - created  -> the service ran the simulated effect executor;
        - replayed -> the ORIGINAL persisted result is returned unchanged;
        - conflict -> EffectConflictError propagates (no silent retry).
        """
        # T4 unified execution boundary: raw args exactly as received, then
        # the full core flow (L0 normalization -> L4 -> L1-L6 -> binding).
        raw_args = {
            "booking_id": booking_id,
            "refund_amount": refund_amount,
            "currency": currency,
            "reason": reason,
            "idempotency_key": idempotency_key,
            **({"approval_id": approval_id} if approval_id else {}),
            **({"approval_token": approval_token} if approval_token else {}),
        }
        approval_id, approval_token = _extract_approval_credentials(ctx, raw_args)
        business_args = {
            key: value for key, value in raw_args.items()
            if key not in {"approval_id", "approval_token"}
        }
        normalized, args_digest = _authorize_refund_effect_core(ctx, business_args)
        tenant_id = ctx.effective_principal.tenant_id
        ctx.event("tool_started", step_id="E", runtime="agno",
                  tool_name="execute_refund", args_digest=args_digest,
                  args=dict(normalized))
        ctx.step_execution("E", "RUNNING")
        ecfg = ctx.effect_config
        payload = {
            "tenant_id": tenant_id,
            **normalized,
        }
        payload_hash = canonical_payload_hash(payload)
        operation_id = _refund_operation_id(ctx, booking_id)

        from .pg import connect as _pg_connect
        from .effects import EffectService

        effect_service = ctx.effect_service
        owned_effect_service = False
        if effect_service is None:
            # Direct tool invocation reaches the same exclusive-service
            # boundary. Never use ctx.conn for effects; it owns event writes.
            svc_conn = _pg_connect()
            set_tenant_context(svc_conn, tenant_id)
            effect_service = EffectService(svc_conn)
            owned_effect_service = True
        try:
            approval = _approval_grant_for_effect(
                ctx,
                effect_service.conn,
                ctx.effective_principal,
                approval_id=approval_id,
                approval_token=approval_token,
                operation_id=operation_id,
                normalized_args=dict(normalized),
            )
            executor = ecfg.get("effect_executor") or make_simulated_executor(
                {
                    "refund_id": f"R-{normalized['booking_id']}",
                    "executed": True,
                    "amount": normalized["refund_amount"],
                    "currency": normalized["currency"],
                },
                effect_service.conn,
            )
            effect = effect_service.execute_effect(
                principal=ctx.effective_principal,
                run_id=ctx.run_id,
                action="execute_refund",
                resource_id=booking_id,
                payload=payload,
                idempotency_key=idempotency_key,
                payload_hash=payload_hash,
                effect_executor=executor,
                crash_hook=_after_effect_commit_hook(ctx),
                operation_id=operation_id,
                approval=approval,
            )
        finally:
            if owned_effect_service and hasattr(effect_service, "close"):
                effect_service.close()

        outcome = "replayed" if effect.replayed else "created"
        ctx.event("effect_ledger_committed", step_id="E",
                  effect_id=effect.effect_id, status=str(effect.status),
                  outcome=outcome, payload_hash=payload_hash)
        if effect.result is None:
            # e.g. a live PENDING claim from a concurrent worker: no
            # business result exists, so no completion may be recorded.
            raise EffectError(
                f"execute_refund returned no result for "
                f"{effect.effect_id} (status={effect.status})"
            )
        result_digest = canonical_payload_hash(effect.result)
        ctx.store["E"] = effect.result
        ctx.step_execution("E", "COMPLETED", output_hash=result_digest)
        ctx.event("tool_completed", step_id="E", runtime="agno",
                  tool_name="execute_refund", effect_id=effect.effect_id,
                  replayed=bool(effect.replayed), result_digest=result_digest)
        return json.dumps({
            "outcome": outcome,
            "effect_id": effect.effect_id,
            "status": str(effect.status),
            "result": effect.result,
        })

    for fn, name in (
        (step_a_tool, "step_a"), (step_b_tool, "step_b"), (step_c_tool, "step_c"),
        (execute_refund, "execute_refund"),
    ):
        fn.__name__ = name
        if name != "execute_refund":
            fn.__doc__ = f"T1 scenario step {name[-1].upper()}"
    return [step_a_tool, step_b_tool, step_c_tool, execute_refund]


def build_agno_scripted_model(step_id: str, effect_args: dict | None = None):
    from dataclasses import dataclass as _dc

    from agno.models.base import Model
    from agno.models.response import ModelResponse

    @_dc
    class AgnoScriptedModel(Model):
        scripted_step: str = step_id

        def invoke(self, messages, **kwargs):
            n_tool_results = sum(
                1 for m in messages if getattr(m, "role", "") == "tool"
            )
            if n_tool_results == 0:
                tool_name = (
                    "execute_refund" if self.scripted_step == "effect"
                    else f"step_{self.scripted_step.lower()}"
                )
                arguments = (
                    json.dumps(effect_args, sort_keys=True, ensure_ascii=False)
                    if effect_args is not None else "{}"
                )
                return ModelResponse(
                    role="assistant", content=None,
                    tool_calls=[{
                        "id": f"call-{self.scripted_step}",
                        "type": "function",
                        "function": {
                            "name": tool_name,
                            "arguments": arguments,
                        },
                    }],
                )
            return ModelResponse(
                role="assistant", content=f"step {self.scripted_step} done"
            )

        def invoke_stream(self, messages, **kwargs):
            yield self.invoke(messages, **kwargs)

        def _parse_provider_response(self, *args, **kwargs):
            raise NotImplementedError

        def _parse_provider_response_delta(self, *args, **kwargs):
            raise NotImplementedError

        def ainvoke(self, *args, **kwargs):
            raise NotImplementedError

        def ainvoke_stream(self, *args, **kwargs):
            raise NotImplementedError

    return AgnoScriptedModel(id=f"t1-scripted-{step_id.lower()}", scripted_step=step_id)


def read_agno_session_progress(db, session_id: str) -> dict:
    """Framework-native persisted progress: session runs' tool records."""
    sess = db.get_session(session_id)
    if sess is None:
        return {"exists": False, "completed_steps": []}
    completed: list[str] = []
    step_results: dict = {}
    run_summaries = []
    for run in sess.runs or []:
        # get_session(deserialize=True) returns ToolExecution OBJECTS, while
        # run.to_dict() returns plain dicts: support both shapes.
        tool_names = []
        for t in getattr(run, "tools", None) or []:
            name = t.get("tool_name") if isinstance(t, dict) else getattr(t, "tool_name", None)
            result = t.get("result") if isinstance(t, dict) else getattr(t, "result", None)
            if name:
                tool_names.append(name)
                if result:
                    try:
                        payload = json.loads(result) if isinstance(result, str) else result
                    except (TypeError, json.JSONDecodeError):
                        payload = None
                    if isinstance(payload, dict):
                        step_results[name] = payload
        completed.extend(t for t in tool_names
                         if t in ("step_a", "step_b", "step_c", "execute_refund"))
        run_summaries.append({
            "run_id": getattr(run, "run_id", None),
            "status": str(getattr(run, "status", "")),
            "tools": tool_names,
        })
    return {
        "exists": True,
        "session_id": session_id,
        "completed_steps": sorted(set(completed)),
        "step_results": step_results,
        "runs": run_summaries,
    }
