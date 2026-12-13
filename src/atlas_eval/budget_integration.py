"""T6 W2 runtime budget guards for DeepAgents/LangGraph (Candidate A).

Real harness middleware over the frozen W1 ``BudgetService`` interface:

- :class:`BudgetGuardMiddleware` - real ``wrap_model_call`` /
  ``wrap_tool_call`` guard (with symmetric async variants) that reserves
  BEFORE the provider call / tool execution and settles AFTER the outcome.
- :class:`BudgetRuntime` - per-process/per-thread runtime that owns worker
  ``BudgetService`` connections and re-resolves the server-constructed
  :class:`~atlas_eval.budget.BudgetContext` from PostgreSQL by
  ``(tenant_id, run_id)`` on EVERY guarded call (recovery/restart semantics;
  nothing is derived from model args, tool args or serialized config).
- :class:`BudgetInvocationContext` - LangGraph invocation context carrying the
  server-issued identity REFERENCE only (tenant id + run id). It is created by
  the harness worker/controller side, never by model or tool code, and is NOT
  checkpointed.

Exhaustion denials are deterministic typed refusals:
- model seam raises :class:`~atlas_eval.budget.BudgetExhausted` (or
  :class:`BudgetInvocationError`) BEFORE the model handler;
- tool seam returns a structured ``ToolMessage`` refusal and never executes
  the tool.

Reservations use logical stable keys (``run_id`` + framework + dimension +
message/call identity digest) so checkpoint replay and worker restart reuse the
same reservation row instead of double-counting.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .budget import (
    DEFAULT_POLICY_ID,
    DEFAULT_POLICY_VERSION,
    BudgetContext,
    BudgetError,
    BudgetExhausted,
    BudgetService,
)
from .pg import dsn_from_env
from .security_context import validate_tenant_id

try:  # optional runtime dependency group (same policy as the adapter module)
    from langchain.agents.middleware import AgentMiddleware
except ImportError:  # pragma: no cover - documented install error
    AgentMiddleware = object  # type: ignore[assignment, misc]

__all__ = [
    "BudgetGuardMiddleware",
    "BudgetInvocationContext",
    "BudgetInvocationError",
    "BudgetRuntime",
    "MODEL_DIMENSIONS",
    "TOOL_DIMENSIONS",
]

#: Dimensions reserved for one model call. ``token`` uses the server policy
#: estimate pre-call and settles from provider usage metadata when present.
MODEL_DIMENSIONS = ("model_call", "token")
#: Dimensions reserved for one tool call (``per_tool_call`` is per-tool scoped
#: and only reserved when the server policy catalog defines it).
TOOL_DIMENSIONS = ("tool_call", "per_tool_call")

_MAX_TEXT = 512


class BudgetInvocationError(BudgetError):
    """Deterministic typed refusal for harness-level invocation failures.

    Raised when the guard cannot establish the server-issued identity
    reference or the worker principal (never from model/tool data). Internal
    reason code; runtime layers map it to a refusal, never to a retry.
    """


@dataclass(frozen=True)
class BudgetInvocationContext:
    """Server-issued identity reference carried through graph invocation.

    Only ``tenant_id``/``run_id`` are carried; the budget context itself is
    re-resolved from PostgreSQL by the guard on every call. Never checkpointed
    and never reconstructed from model/tool arguments.
    """

    tenant_id: str
    run_id: str


def _require_simple_text(value: Any, *, field_name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_TEXT
        or ":" in value
    ):
        raise BudgetInvocationError(
            "budget_invocation_invalid_identity",
            f"invalid {field_name}",
        )
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, default=str, sort_keys=True, separators=(",", ":")
    )


def _digest(*parts: Any) -> str:
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update(_canonical_json(part).encode("utf-8"))
    return hasher.hexdigest()


def _message_identity_digest(messages: Sequence[Any]) -> str:
    """Replay-stable identity for one model node evaluation.

    Message roles/content (including tool-call ids) are fully determined by
    the checkpointed state, so a replayed model node after crash recovery
    hashes to the same logical key and reuses its existing reservation.
    """
    return _digest([
        [
            getattr(message, "type", "unknown"),
            getattr(message, "content", None),
            [
                [tc.get("name"), tc.get("id"), tc.get("args")]
                for tc in (getattr(message, "tool_calls", None) or [])
            ],
        ]
        for message in (messages or [])
    ])


def _extract_total_tokens(response: Any) -> int | None:
    """Extract provider usage from a model response (never fabricated).

    Returns ``None`` when the provider did not report usage; the guard then
    settles with ``estimate_fallback`` (never zero).
    """
    messages: Sequence[Any] | None = getattr(response, "result", None)
    if messages is None and hasattr(response, "usage_metadata"):
        messages = [response]
    for message in reversed(list(messages or [])):
        usage = getattr(message, "usage_metadata", None)
        if not isinstance(usage, Mapping):
            continue
        total = usage.get("total_tokens")
        if total is None:
            input_tokens = usage.get("input_tokens")
            output_tokens = usage.get("output_tokens")
            if input_tokens is None or output_tokens is None:
                continue
            total = int(input_tokens) + int(output_tokens)
        return int(total)
    return None


@dataclass
class _GuardPrep:
    tenant_id: str
    run_id: str
    logical_key: str
    reservations: list[tuple[str, Any]]


class BudgetRuntime:
    """Worker-side budget runtime (one instance per worker process).

    Owns per-thread :class:`BudgetService` connections (``BudgetService`` is
    one-connection-per-instance) and re-resolves the server-constructed
    :class:`BudgetContext` from PostgreSQL on every guarded call, keyed
    strictly by ``(tenant_id, run_id)``. There is no serialized-context
    reconstruction path anywhere in this class.
    """

    def __init__(
        self,
        dsn: str | None = None,
        *,
        service_factory: Callable[[], BudgetService] | None = None,
        policy_id: str = DEFAULT_POLICY_ID,
        policy_version: str = DEFAULT_POLICY_VERSION,
        principal_id: str | None = "worker",
    ) -> None:
        if service_factory is None:
            effective_dsn = dsn or dsn_from_env()
            service_factory = lambda: BudgetService.for_worker(effective_dsn)  # noqa: E731
        self._service_factory = service_factory
        self.policy_id = policy_id
        self.policy_version = policy_version
        # Server-configured worker principal (never taken from model/tool
        # args); validated fail-closed at each guard invocation.
        self.principal_id = principal_id
        self._local = threading.local()
        self._services: list[BudgetService] = []
        self._services_lock = threading.Lock()
        self._events_lock = threading.Lock()
        self.events: list[dict[str, Any]] = []
        self.max_events = 5000

    # -- services / context -------------------------------------------------

    def service_for_thread(self) -> BudgetService:
        service = getattr(self._local, "service", None)
        if service is None:
            service = self._service_factory()
            self._local.service = service
            with self._services_lock:
                self._services.append(service)
        return service

    def resolve_context(self, tenant_id: str, run_id: str) -> BudgetContext:
        """Re-resolve the server budget context by (tenant_id, run_id).

        Called on EVERY guarded invocation (recovery-safe); raises the typed
        ``budget_context_rejected`` refusal when the run or ledger rows are
        missing (fail-closed).
        """
        try:
            tenant_id = validate_tenant_id(tenant_id)
        except Exception as exc:
            raise BudgetInvocationError(
                "budget_invocation_invalid_identity",
                "invalid tenant identity",
            ) from exc
        _require_simple_text(run_id, field_name="run_id")
        return self.service_for_thread().resolve_budget_context(
            tenant_id=tenant_id,
            run_id=run_id,
            policy_id=self.policy_id,
            policy_version=self.policy_version,
        )

    def require_principal(self) -> str:
        principal = self.principal_id
        if (
            not isinstance(principal, str)
            or not principal
            or len(principal) > _MAX_TEXT
            or ":" in principal
        ):
            raise BudgetInvocationError(
                "budget_invocation_missing_principal",
                "budget runtime has no valid server-configured principal",
            )
        return principal

    def owner_token_for(self, logical_key: str) -> str:
        """Stable fenced owner token for one logical operation key.

        Stability across worker restarts makes replayed settlements pass the
        owner fence against the original reservation row.
        """
        return f"w2g-{_digest(logical_key)[:32]}"

    # -- invocation helpers --------------------------------------------------

    def invoke(
        self,
        graph: Any,
        inputs: Any,
        *,
        tenant_id: str,
        run_id: str,
        config: Mapping[str, Any] | None = None,
    ) -> Any:
        """Invoke a compiled guarded graph with fail-closed pre-resolution."""
        self.resolve_context(tenant_id, run_id)
        context = BudgetInvocationContext(
            tenant_id=tenant_id, run_id=run_id
        )
        return graph.invoke(
            inputs,
            config=dict(config) if config else None,
            context=context,
        )

    async def ainvoke(
        self,
        graph: Any,
        inputs: Any,
        *,
        tenant_id: str,
        run_id: str,
        config: Mapping[str, Any] | None = None,
    ) -> Any:
        """Async variant of :meth:`invoke` (same fail-closed pre-resolution)."""
        self.resolve_context(tenant_id, run_id)
        context = BudgetInvocationContext(
            tenant_id=tenant_id, run_id=run_id
        )
        return await graph.ainvoke(
            inputs,
            config=dict(config) if config else None,
            context=context,
        )

    # -- evidence -------------------------------------------------------------

    def record_event(self, kind: str, **payload: Any) -> None:
        """Bounded in-process evidence log (tests/integration evidence only)."""
        with self._events_lock:
            if len(self.events) < self.max_events:
                self.events.append({"kind": kind, **payload})

    def close(self) -> None:
        """Close every worker connection created by this runtime."""
        with self._services_lock:
            services, self._services = self._services, []
        for service in services:
            try:
                service.close()
            except Exception:  # noqa: BLE001 - teardown best effort
                pass

    def __enter__(self) -> "BudgetRuntime":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class BudgetGuardMiddleware(AgentMiddleware):
    """Real model + tool budget guard middleware (wrap_model_call family).

    Placement: appended to the top-level agent middleware stack AND injected
    into every declarative sub-agent middleware list by
    ``build_deepagents_graph`` (see
    ``inject_budget_middleware_into_subagents``).

    Ordering: the guard never consumes approvals and never claims effects; it
    only fails closed BEFORE dispatch so T5/T2 work cannot start after a
    budget denial. Effect tools keep their frozen internal T4/T5/T2 ordering
    and the guard settles after the tool outcome.
    """

    name = "BudgetGuardMiddleware"

    def __init__(
        self,
        runtime: BudgetRuntime,
        *,
        model_dimensions: Sequence[str] = MODEL_DIMENSIONS,
        tool_dimensions: Sequence[str] = TOOL_DIMENSIONS,
        estimates: Mapping[str, int] | None = None,
    ) -> None:
        """Create the guard.

        ``estimates`` are harness/server-side pre-call estimates keyed by
        dimension (defaults below). They are NEVER taken from model output,
        tool args or client payloads. Resolved (recovery) budget contexts
        carry zero estimates, so explicit positive estimates are required by
        the frozen W1 interface.
        """
        if not isinstance(runtime, BudgetRuntime):
            raise TypeError(
                "BudgetGuardMiddleware requires a BudgetRuntime"
            )
        self.runtime = runtime
        self.model_dimensions = tuple(model_dimensions)
        self.tool_dimensions = tuple(tool_dimensions)
        self.estimates = {
            **{"model_call": 1, "token": 512, "tool_call": 1,
               "per_tool_call": 1},
            **dict(estimates or {}),
        }

    # -- shared internals -----------------------------------------------------

    def _scope(self, request: Any) -> tuple[str, str]:
        """Extract the server-issued identity reference from the runtime.

        Refuses deterministically when the graph was invoked without the
        harness invocation context (never defaults, never reads model/tool
        arguments).
        """
        runtime = getattr(request, "runtime", None)
        context = getattr(runtime, "context", None)
        if isinstance(context, BudgetInvocationContext):
            tenant_id = validate_tenant_id(context.tenant_id)
            _require_simple_text(context.run_id, field_name="run_id")
            return tenant_id, context.run_id
        raise BudgetInvocationError(
            "budget_invocation_context_missing",
            "graph invocation lacks the harness budget invocation context",
        )

    def _reserve(
        self,
        ctx: BudgetContext,
        *,
        operation_id: str,
        logical_key: str,
        dimensions: Sequence[str],
        tool_id: str | None = None,
        parent_operation_id: str | None = None,
    ) -> list[tuple[str, Any]]:
        """Reserve every policy-backed dimension (server policy estimates).

        Only dimensions published in the server policy catalog are reserved;
        a missing ledger row inside the service raises the typed refusal.
        """
        principal = self.runtime.require_principal()
        service = self.runtime.service_for_thread()
        owner_token = self.runtime.owner_token_for(logical_key)
        reservations: list[tuple[str, Any]] = []
        for dimension in dimensions:
            effective_tool = tool_id if dimension == "per_tool_call" else None
            if ctx.policy(dimension, effective_tool) is None:
                continue
            estimate = self.estimates.get(dimension)
            if not isinstance(estimate, int) or estimate <= 0:
                raise BudgetInvocationError(
                    "budget_invocation_invalid_estimate",
                    f"missing/invalid harness estimate for {dimension}",
                )
            reservation = service.reserve(
                ctx,
                dimension=dimension,
                operation_id=operation_id,
                idempotency_key=f"{dimension}-{logical_key}",
                owner_token=owner_token,
                principal_id=principal,
                tool_id=effective_tool,
                parent_operation_id=parent_operation_id,
                estimated_amount=estimate,
            )
            reservations.append((dimension, reservation))
            self.runtime.record_event(
                "budget_reserved",
                tenant_id=ctx.tenant_id,
                run_id=ctx.run_id,
                dimension=dimension,
                tool_id=effective_tool,
                logical_key=logical_key,
                reservation_id=reservation.reservation_id,
            )
        return reservations

    def _mark_unknown(
        self,
        reservations: Sequence[tuple[str, Any]],
        *,
        cause: str,
    ) -> None:
        """Fenced RESERVED -> UNKNOWN for uncertain outcomes (never refund)."""
        for _dimension, reservation in reservations:
            try:
                self.runtime.service_for_thread().mark_unknown(
                    reservation,
                    reason="unknown_keep_estimate",
                )
            except BudgetError as exc:
                self.runtime.record_event(
                    "budget_unknown_mark_failed",
                    reservation_id=reservation.reservation_id,
                    cause=cause,
                    error=exc.code,
                )
                raise
            self.runtime.record_event(
                "budget_unknown",
                tenant_id=reservation.tenant_id,
                run_id=reservation.run_id,
                dimension=reservation.dimension,
                reservation_id=reservation.reservation_id,
                cause=cause,
            )

    def _settle_counts(
        self,
        reservations: Sequence[tuple[str, Any]],
        *,
        token_usage: int | None,
    ) -> None:
        """Settle call counts (executor_report) + token usage (or fallback).

        Missing provider usage never settles as zero: it settles at the
        reservation estimate via ``estimate_fallback`` (approximate=true).
        """
        service = self.runtime.service_for_thread()
        for dimension, reservation in reservations:
            if dimension == "token" and token_usage is None:
                settlement = service.settle(
                    reservation,
                    measurement_source="estimate_fallback",
                )
            elif dimension == "token":
                settlement = service.settle(
                    reservation,
                    measurement_source="provider_report",
                    actual_amount=token_usage,
                )
            else:
                settlement = service.settle(
                    reservation,
                    measurement_source="executor_report",
                    actual_amount=1,
                )
            self.runtime.record_event(
                "budget_settled",
                tenant_id=reservation.tenant_id,
                run_id=reservation.run_id,
                dimension=dimension,
                reservation_id=reservation.reservation_id,
                measurement_source=settlement.measurement_source,
                settled_amount=str(settlement.settled_amount),
            )

    # -- model seam ------------------------------------------------------------

    def wrap_model_call(self, request: Any, handler: Callable[..., Any]) -> Any:
        """Reserve before the provider call; settle after the outcome."""
        tenant_id, run_id = self._scope(request)
        ctx = self.runtime.resolve_context(tenant_id, run_id)
        logical_key = _message_identity_digest(request.messages)
        prep = _GuardPrep(
            tenant_id=tenant_id,
            run_id=run_id,
            logical_key=logical_key,
            reservations=self._reserve(
                ctx,
                operation_id=run_id,
                logical_key=logical_key,
                dimensions=self.model_dimensions,
            ),
        )
        try:
            response = handler(request)
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            self._mark_unknown(
                prep.reservations,
                cause=f"model_error:{type(exc).__name__}",
            )
            raise
        self._settle_counts(
            prep.reservations,
            token_usage=_extract_total_tokens(response),
        )
        return response

    async def awrap_model_call(
        self, request: Any, handler: Callable[..., Any]
    ) -> Any:
        """Symmetric async model guard (same reserve/settle/unknown rules)."""
        tenant_id, run_id = self._scope(request)
        ctx = self.runtime.resolve_context(tenant_id, run_id)
        logical_key = _message_identity_digest(request.messages)
        prep = _GuardPrep(
            tenant_id=tenant_id,
            run_id=run_id,
            logical_key=logical_key,
            reservations=self._reserve(
                ctx,
                operation_id=run_id,
                logical_key=logical_key,
                dimensions=self.model_dimensions,
            ),
        )
        try:
            response = await handler(request)
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            self._mark_unknown(
                prep.reservations,
                cause=f"model_error:{type(exc).__name__}",
            )
            raise
        self._settle_counts(
            prep.reservations,
            token_usage=_extract_total_tokens(response),
        )
        return response

    # -- tool seam --------------------------------------------------------------

    def _tool_identity(self, request: Any) -> tuple[str, str]:
        tool_call = getattr(request, "tool_call", None) or {}
        tool_id = str(tool_call.get("name") or "unknown_tool")
        call_id = str(
            tool_call.get("id") or _digest(tool_id, tool_call.get("args"))
        )
        return tool_id, call_id

    def _tool_refusal(self, request: Any, exc: BudgetError) -> Any:
        """Deterministic structured tool refusal (tool is NOT executed)."""
        from langchain_core.messages import ToolMessage

        _tool_id, call_id = self._tool_identity(request)
        self.runtime.record_event(
            "budget_tool_refused",
            tool_id=_tool_id,
            code=exc.code,
            dimension=getattr(exc, "dimension", None),
        )
        return ToolMessage(
            content=_canonical_json({
                "type": "budget_refusal",
                "code": exc.code,
                "dimension": getattr(exc, "dimension", None),
                "message": str(exc),
            }),
            tool_call_id=call_id,
            status="error",
        )

    def wrap_tool_call(self, request: Any, handler: Callable[..., Any]) -> Any:
        """Reserve before execution; deny before executing on exhaustion."""
        try:
            tenant_id, run_id = self._scope(request)
            ctx = self.runtime.resolve_context(tenant_id, run_id)
        except (BudgetInvocationError, BudgetError) as exc:
            return self._tool_refusal(request, exc)
        tool_id, call_id = self._tool_identity(request)
        logical_key = _digest(
            run_id, "deepagents", ctx.budget_id, "tool", tool_id, call_id
        )
        try:
            prep = _GuardPrep(
                tenant_id=tenant_id,
                run_id=run_id,
                logical_key=logical_key,
                reservations=self._reserve(
                    ctx,
                    operation_id=run_id,
                    logical_key=logical_key,
                    dimensions=self.tool_dimensions,
                    tool_id=tool_id,
                ),
            )
        except (BudgetInvocationError, BudgetError) as exc:
            return self._tool_refusal(request, exc)
        try:
            result = handler(request)
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            self._mark_unknown(
                prep.reservations,
                cause=f"tool_error:{type(exc).__name__}",
            )
            raise
        self._settle_counts(prep.reservations, token_usage=None)
        return result

    async def awrap_tool_call(
        self, request: Any, handler: Callable[..., Any]
    ) -> Any:
        """Symmetric async tool guard (same denial-before-execution rule)."""
        try:
            tenant_id, run_id = self._scope(request)
            ctx = self.runtime.resolve_context(tenant_id, run_id)
        except (BudgetInvocationError, BudgetError) as exc:
            return self._tool_refusal(request, exc)
        tool_id, call_id = self._tool_identity(request)
        logical_key = _digest(
            run_id, "deepagents", ctx.budget_id, "tool", tool_id, call_id
        )
        try:
            prep = _GuardPrep(
                tenant_id=tenant_id,
                run_id=run_id,
                logical_key=logical_key,
                reservations=self._reserve(
                    ctx,
                    operation_id=run_id,
                    logical_key=logical_key,
                    dimensions=self.tool_dimensions,
                    tool_id=tool_id,
                ),
            )
        except (BudgetInvocationError, BudgetError) as exc:
            return self._tool_refusal(request, exc)
        try:
            result = await handler(request)
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            self._mark_unknown(
                prep.reservations,
                cause=f"tool_error:{type(exc).__name__}",
            )
            raise
        self._settle_counts(prep.reservations, token_usage=None)
        return result
