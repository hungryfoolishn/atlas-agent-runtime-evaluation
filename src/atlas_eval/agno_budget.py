"""T6 Phase 1 W3: Agno 3.3.2 runtime budget integration (Candidate B).

Implements the frozen Agno integration contract
(docs/t6/T6_RUNTIME_INTEGRATION_CONTRACT_V1.md, sections 3/4 Candidate B, 6,
7) on top of the W1 Budget Core (``atlas_eval.budget``) without touching the
frozen W1 protocol semantics:

- Agno 3.3.2 has no native model-call seam, so the harness supplies
  :class:`BudgetGuardedModel`, a ``Model`` wrapper that brackets ``response``,
  ``response_stream`` and the async variants. The primary model AND every
  fallback model are wrapped (:func:`build_guarded_agno_agent`).
- Reserve-before-call / settle-after-outcome per W1 BudgetService
  transaction; missing provider usage settles as ``estimate_fallback``
  (approximate, never zero); interrupted or uncertain outcomes settle as
  ``UNKNOWN`` (kept at estimate until verifier/sweep); model cache hits
  settle ``zero_cache_hit``.
- Tool guarding uses the real Agno 3.3.2 ``tool_hooks`` chain: T4
  authorization runs FIRST, then the budget reservation, and only then the
  guarded chain (T5/T2 effect work stays inside the existing tool). A denial
  raises ``StopAgentRun`` carrying the typed error so the underlying tool is
  never executed and the run stops.
- Budget identity is ``(tenant_id, run_id)`` for the whole run lifetime;
  recovery re-resolves it with ``BudgetService.resolve_budget_context``.
  Agno job ids / worker ids / attempt counters are never budget identity.

Every budget state mutation goes through the W1 ``BudgetService`` exactly as
published; this module adds no protocol behavior.
"""

from __future__ import annotations

import copy as _copy
import json
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .budget import (
    DEFAULT_POLICY_ID,
    DEFAULT_POLICY_VERSION,
    BudgetContext,
    BudgetError,
    BudgetExhausted,
    BudgetReservation,
    BudgetService,
)
from .pg import HARNESS_SCHEMA, RLS_TENANT_GUC

__all__ = [
    "AgnoBudgetRecovery",
    "AgnoBudgetRuntime",
    "BudgetGuardedModel",
    "ModelCallHold",
    "ToolCallHold",
    "build_guarded_agno_agent",
    "make_budget_tool_hook",
]

FRAMEWORK = "agno"

#: Tool-name to server tool-id mapping (harness identity namespace); by
#: default the Agno tool name IS the frozen T4 registry id.
DEFAULT_TOOL_IDENTITY: Callable[[str | None], str] = (
    lambda name: name if name else "unknown-tool"
)


def _logical_key(*parts: Any) -> str:
    """Colon-free logical idempotency key (W1 canonicalization adds scope)."""
    return "|".join(str(part) for part in parts)


def _step_identity(messages: Sequence[Any] | None) -> str:
    """Replay-stable per-call step identity for one model/tool invocation.

    Agno rebuilds the same message list for the same logical call when a
    worker retries/replays a run, so the message count is stable for the
    step. It is combined with the harness (tenant_id, run_id) budget
    identity (never an Agno job/worker id).
    """
    return f"step-{len(list(messages or []))}"



def _usage_total(usage: Any) -> int | None:
    """Extract a provider usage total (tokens) from a metrics object."""
    if usage is None:
        return None
    input_tokens = getattr(usage, "input_tokens", None) or 0
    output_tokens = getattr(usage, "output_tokens", None) or 0
    total = getattr(usage, "total_tokens", None)
    if not total:
        total = input_tokens + output_tokens
    total = int(total)
    return total if total > 0 else None


def _response_usage(result: Any) -> int | None:
    """Provider usage from a ModelResponse (non-stream seam)."""
    total = _usage_total(getattr(result, "response_usage", None))
    if total is None:
        total = _usage_total(
            type(
                "_UsageProbe",
                (),
                {
                    "input_tokens": getattr(result, "input_tokens", None),
                    "output_tokens": getattr(result, "output_tokens", None),
                    "total_tokens": getattr(result, "total_tokens", None),
                },
            )()
        )
    return total


def _event_usage(event: Any) -> int | None:
    """Provider usage from one stream event (ModelResponse events)."""
    if hasattr(event, "response_usage"):
        total = _usage_total(getattr(event, "response_usage", None))
        if total is not None:
            return total
    if hasattr(event, "total_tokens"):
        input_tokens = getattr(event, "input_tokens", None) or 0
        output_tokens = getattr(event, "output_tokens", None) or 0
        total = getattr(event, "total_tokens", None) or 0
        if not total:
            total = input_tokens + output_tokens
        total = int(total)
        if total > 0:
            return total
    return None


# ---------------------------------------------------------------------------
# Runtime binding (one per worker/connection; ctx is server-constructed)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelCallHold:
    """Handles for one bracketed model seam call (references only)."""

    operation_id: str
    model_id: str
    step_id: str
    model_call: BudgetReservation
    token: BudgetReservation
    retry: BudgetReservation | None = None

    @property
    def reservations(self) -> tuple[BudgetReservation, ...]:
        if self.retry is None:
            return (self.model_call, self.token)
        return (self.model_call, self.token, self.retry)


@dataclass(frozen=True)
class ToolCallHold:
    """Handles for one bracketed tool execution (references only)."""

    operation_id: str
    tool_id: str
    step_id: str
    tool_call: BudgetReservation
    per_tool_call: BudgetReservation | None = None

    @property
    def reservations(self) -> tuple[BudgetReservation, ...]:
        if self.per_tool_call is None:
            return (self.tool_call,)
        return (self.tool_call, self.per_tool_call)


class AgnoBudgetRuntime:
    """Harness runtime binding between an Agno Agent and W1 BudgetService.

    One instance per worker connection. The budget context is the frozen,
    server-constructed ``BudgetContext``; worker restart / queue retry rebinds
    by re-resolving the SAME ``(tenant_id, run_id)`` context (never by
    serializing one, and never by Agno job/worker ids).
    """

    def __init__(
        self,
        ctx: BudgetContext | None,
        service: BudgetService,
        *,
        principal_id: str | None,
        owner_token: str | None = None,
        owner_ttl_seconds: float | None = None,
        framework: str = FRAMEWORK,
    ) -> None:
        if ctx is not None and not isinstance(ctx, BudgetContext):
            raise BudgetError(
                "budget_context_rejected",
                "budget context must be a server-constructed BudgetContext",
            )
        if not isinstance(service, BudgetService):
            raise BudgetError(
                "budget_invalid_arguments",
                "runtime requires a BudgetService instance",
            )
        self.ctx = ctx
        self.service = service
        self.principal_id = principal_id
        self.framework = framework
        self.owner_token = owner_token or f"w3-{uuid.uuid4().hex[:16]}"
        self.owner_ttl_seconds = owner_ttl_seconds

    # -- fail-closed preconditions -----------------------------------------

    def _require_ready(self, *, audit: bool = True) -> BudgetContext:
        if self.ctx is None:
            raise BudgetError(
                "budget_context_rejected",
                "budget context missing; no model/tool work may start "
                "(fail-closed)",
            )
        if not isinstance(self.principal_id, str) or not self.principal_id.strip():
            if audit:
                self._audit(
                    "budget_context_rejected",
                    {"reason": "missing_principal", "framework": self.framework},
                )
            raise BudgetError(
                "budget_context_rejected",
                "missing server-issued principal identity (fail-closed)",
            )
        return self.ctx

    # -- runtime-level audit (budget mutations audit inside W1 service) -----

    def _audit(self, kind: str, payload: Mapping[str, Any]) -> None:
        ctx = self.ctx
        if ctx is None:
            return
        try:
            with self.service.conn.transaction():
                cur = self.service.conn.cursor()
                cur.execute(
                    "SELECT set_config(%s, %s, true)",
                    (RLS_TENANT_GUC, ctx.tenant_id),
                )
                cur.execute(
                    f"INSERT INTO {HARNESS_SCHEMA}.audit_events"
                    f"(kind, payload_json, tenant_id, run_id) "
                    f"VALUES (%s, %s, %s, %s)",
                    (
                        kind,
                        json.dumps(
                            dict(payload), default=str, sort_keys=True,
                            separators=(",", ":"),
                        ),
                        ctx.tenant_id,
                        ctx.run_id,
                    ),
                )
        except Exception:  # noqa: BLE001 - audit is best-effort, never masks
            try:
                self.service.conn.rollback()
            except Exception:  # noqa: BLE001
                pass

    # -- model seam ---------------------------------------------------------

    def reserve_model_call(
        self,
        *,
        model_id: str,
        run_id: str,
        step_id: str,
        attempt: int = 0,
    ) -> ModelCallHold:
        ctx = self._require_ready()
        operation_id = f"model-call|{model_id}|{step_id}"
        # Retry admission first (W1: attempt N must settle before attempt N+1
        # for the same operation; reserving retry first keeps the operation's
        # model_call/token holds out of the attempt scan).
        retry: BudgetReservation | None = None
        if attempt > 0 and ctx.policy("retry") is not None:
            retry = self.service.reserve(
                ctx,
                dimension="retry",
                operation_id=operation_id,
                idempotency_key=_logical_key(
                    run_id, self.framework, "retry", model_id, step_id,
                    f"attempt-{attempt}",
                ),
                owner_token=self.owner_token,
                principal_id=self.principal_id,
                owner_ttl_seconds=self.owner_ttl_seconds,
            )
        created: list[BudgetReservation] = []
        try:
            model_call = self.service.reserve(
                ctx,
                dimension="model_call",
                operation_id=operation_id,
                idempotency_key=_logical_key(
                    run_id, self.framework, "model", model_id, step_id
                ),
                owner_token=self.owner_token,
                principal_id=self.principal_id,
                owner_ttl_seconds=self.owner_ttl_seconds,
            )
            created.append(model_call)
            token = self.service.reserve(
                ctx,
                dimension="token",
                operation_id=operation_id,
                idempotency_key=_logical_key(
                    run_id, self.framework, "token", model_id, step_id
                ),
                owner_token=self.owner_token,
                principal_id=self.principal_id,
                owner_ttl_seconds=self.owner_ttl_seconds,
            )
            created.append(token)
        except BaseException:
            # The provider call definitely never started: release the holds.
            for reservation in created:
                try:
                    self.service.release(
                        reservation,
                        reason="reserve_failed_before_call",
                    )
                except BudgetError:
                    continue
            if retry is not None:
                try:
                    self.service.release(
                        retry, reason="reserve_failed_before_call"
                    )
                except BudgetError:
                    pass
            raise
        return ModelCallHold(
            operation_id=operation_id,
            model_id=model_id,
            step_id=step_id,
            model_call=model_call,
            token=token,
            retry=retry,
        )

    def settle_model_call(
        self,
        hold: ModelCallHold,
        *,
        usage_tokens: int | None = None,
        cached: bool = False,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        base_detail = {
            "framework": self.framework,
            "model_id": hold.model_id,
            "step_id": hold.step_id,
        }
        if detail:
            base_detail.update(dict(detail))
        if cached:
            # Cache hits settle zero-cost and must not double-count.
            self.service.settle(
                hold.model_call,
                measurement_source="zero_cache_hit",
                detail={**base_detail, "cached": True},
            )
            self.service.settle(
                hold.token,
                measurement_source="zero_cache_hit",
                detail={**base_detail, "cached": True},
            )
            if hold.retry is not None:
                self.service.settle(
                    hold.retry,
                    measurement_source="executor_report",
                    actual_amount=1,
                    detail=base_detail,
                )
            return
        self._settle_reservations(
            (
                (hold.model_call, "executor_report", 1),
                (
                    hold.token,
                    "provider_report" if usage_tokens is not None
                    else "estimate_fallback",
                    usage_tokens,
                ),
            ),
            detail=base_detail,
        )
        if hold.retry is not None:
            self._settle_reservations(
                ((hold.retry, "executor_report", 1),),
                detail=base_detail,
            )

    def fail_model_call(
        self,
        hold: ModelCallHold,
        exc: BaseException | None = None,
    ) -> None:
        """Interrupted/uncertain model outcome: keep the estimate as UNKNOWN."""
        for reservation in hold.reservations:
            try:
                self.service.mark_unknown(
                    reservation,
                    reason="model_outcome_uncertain",
                    detail={"framework": self.framework},
                )
            except BudgetError:
                # The hold stays RESERVED until the lease sweep resolves it;
                # never refund or reset it here.
                continue

    # -- tool seam ----------------------------------------------------------

    def reserve_tool_call(
        self,
        *,
        tool_id: str,
        tool_name: str | None,
        run_id: str,
        step_id: str,
    ) -> ToolCallHold:
        ctx = self._require_ready()
        operation_id = f"tool-call|{tool_id}|{step_id}"
        tool_call = self.service.reserve(
            ctx,
            dimension="tool_call",
            operation_id=operation_id,
            idempotency_key=_logical_key(
                run_id, self.framework, "tool", tool_id, step_id
            ),
            owner_token=self.owner_token,
            principal_id=self.principal_id,
            owner_ttl_seconds=self.owner_ttl_seconds,
        )
        per_tool_call: BudgetReservation | None = None
        if ctx.policy("per_tool_call", tool_id) is not None:
            try:
                per_tool_call = self.service.reserve(
                    ctx,
                    dimension="per_tool_call",
                    operation_id=operation_id,
                    idempotency_key=_logical_key(
                        run_id, self.framework, "pertool", tool_id, step_id
                    ),
                    owner_token=self.owner_token,
                    principal_id=self.principal_id,
                    tool_id=tool_id,
                    owner_ttl_seconds=self.owner_ttl_seconds,
                )
            except BaseException:
                # The tool definitely never executed: release the holds.
                try:
                    self.service.release(
                        tool_call,
                        reason="reserve_failed_before_execution",
                    )
                except BudgetError:
                    pass
                raise
        return ToolCallHold(
            operation_id=operation_id,
            tool_id=tool_id,
            step_id=step_id,
            tool_call=tool_call,
            per_tool_call=per_tool_call,
        )

    def settle_tool_call(
        self,
        hold: ToolCallHold,
        *,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        base_detail = {
            "framework": self.framework,
            "tool_id": hold.tool_id,
            "step_id": hold.step_id,
        }
        if detail:
            base_detail.update(dict(detail))
        entries = [(hold.tool_call, "executor_report", 1)]
        if hold.per_tool_call is not None:
            entries.append((hold.per_tool_call, "executor_report", 1))
        self._settle_reservations(entries, detail=base_detail)

    def fail_tool_call(
        self,
        hold: ToolCallHold,
        exc: BaseException | None = None,
    ) -> None:
        for reservation in hold.reservations:
            try:
                self.service.mark_unknown(
                    reservation,
                    reason="tool_outcome_uncertain",
                    detail={"framework": self.framework},
                )
            except BudgetError:
                continue

    # -- settlement plumbing ------------------------------------------------

    def _settle_reservations(
        self,
        entries: Iterable[tuple[BudgetReservation, str, int | None]],
        *,
        detail: Mapping[str, Any],
    ) -> None:
        """Settle, treating metering-persistence failure fail-closed.

        If the W1 service cannot persist a settlement, the run MUST fail; the
        hold remains RESERVED (never silently zero/refunded) until the lease
        sweep or verifier resolves it. A best-effort UNKNOWN transition is
        attempted; a failing metering path usually cannot persist it and the
        sweep remains the conservative backstop.
        """
        first_error: BudgetError | None = None
        for reservation, source, actual in entries:
            try:
                self.service.settle(
                    reservation,
                    measurement_source=source,
                    actual_amount=actual,
                    detail=dict(detail),
                )
            except BudgetError as exc:
                first_error = first_error or exc
                try:
                    self.service.mark_unknown(
                        reservation,
                        reason="metering_persistence_failed",
                    )
                except BudgetError:
                    pass
        if first_error is not None:
            raise BudgetError(
                "budget_metering_failed",
                "budget settlement could not be persisted (fail-closed); "
                f"{first_error.code}",
            ) from first_error


# ---------------------------------------------------------------------------
# BudgetGuardedModel (Candidate B model seam)
# ---------------------------------------------------------------------------


try:  # pragma: no cover - agno optional dependency
    from agno.models.base import Model as _AgnoModelBase
except ImportError:  # pragma: no cover
    _AgnoModelBase = object


class BudgetGuardedModel(_AgnoModelBase):
    """Agno ``Model`` wrapper implementing the harness model-call seam.

    Wraps ``response``, ``response_stream`` and async variants of the inner
    model. Everything else (provider primitives, ids, schemas, retry knobs)
    delegates to the inner model, so Agno 3.3.2 treats it as the model while
    every call passes the budget seam. The primary model AND every fallback
    model are wrapped by :func:`build_guarded_agno_agent`; a fallback model
    never gets raw provider access.
    """

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.invoke(*args, **kwargs)

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.ainvoke(*args, **kwargs)

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
        yield from self._inner.invoke_stream(*args, **kwargs)

    async def ainvoke_stream(self, *args: Any, **kwargs: Any):
        async for event in self._inner.ainvoke_stream(*args, **kwargs):
            yield event

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> Any:
        return self._inner._parse_provider_response(response, **kwargs)

    def _parse_provider_response_delta(self, response: Any) -> Any:
        return self._inner._parse_provider_response_delta(response)

    def __init__(
        self,
        inner: Any,
        runtime: AgnoBudgetRuntime,
        *,
        role: str = "primary",
        attempt: int = 0,
    ) -> None:
        if isinstance(inner, BudgetGuardedModel):
            raise BudgetError(
                "budget_invalid_arguments",
                "guarded models must not be nested",
            )
        self._inner = inner
        self._runtime = runtime
        self._role = role
        self._attempt = int(attempt)
        for attr in ("id", "name", "provider", "model_type"):
            value = getattr(inner, attr, None)
            if value is not None:
                setattr(self, attr, value)

    # -- identity plumbing --------------------------------------------------

    def __getattr__(self, item: str) -> Any:
        # Delegate everything the wrapper does not own to the inner model.
        inner = object.__getattribute__(self, "_inner")
        return getattr(inner, item)

    def __deepcopy__(self, memo: dict[int, Any]) -> "BudgetGuardedModel":
        # Agno's FallbackConfig.resolve_models() deep-copies models; the
        # budget runtime (owning the PostgreSQL connection) is shared by
        # reference and the inner model is copied as usual.
        new = object.__new__(type(self))
        new._runtime = self._runtime
        new._role = self._role
        new._attempt = self._attempt
        for key, value in self.__dict__.items():
            if key in ("_inner", "_runtime"):
                continue
            new.__dict__[key] = _copy.deepcopy(value, memo)
        new._inner = _copy.deepcopy(self._inner, memo)
        memo[id(self)] = new
        return new

    # -- seam helpers -------------------------------------------------------

    def _call_identity(
        self, messages: Any, kwargs: Mapping[str, Any]
    ) -> tuple[str, str]:
        # Budget identity is the harness (tenant_id, run_id) context; Agno's
        # per-invocation RunOutput.run_id / job ids are NEVER budget or
        # idempotency identity. The replay-stable step identity is the message
        # count of the bracketed call.
        runtime_ctx = self._runtime.ctx
        run_id = runtime_ctx.run_id if runtime_ctx is not None else "norun"
        return (run_id, _step_identity(messages))

    def _probe_cache(
        self,
        messages: Any,
        response_format: Any,
        tools: Any,
        *,
        stream: bool,
    ) -> bool:
        """Read-only probe of the inner model's own response cache."""
        try:
            if not getattr(self._inner, "cache_response", False):
                return False
            key = self._inner._get_model_cache_key(
                messages,
                stream=stream,
                response_format=response_format,
                tools=tools,
            )
            return self._inner._get_cached_model_response(key) is not None
        except Exception:  # noqa: BLE001 - probe failure is not a cache hit
            return False

    def _reserve(self, messages: Any, kwargs: Mapping[str, Any]) -> Any:
        run_id, step_id = self._call_identity(messages, kwargs)
        return self._runtime.reserve_model_call(
            model_id=self.id,
            run_id=run_id,
            step_id=step_id,
            attempt=self._attempt,
        )

    # -- sync seams ---------------------------------------------------------

    def response(
        self, messages: Any, response_format: Any = None, **kwargs: Any
    ) -> Any:
        hold = self._reserve(messages, kwargs)
        cached = self._probe_cache(
            messages, response_format, kwargs.get("tools"), stream=False
        )
        inner_call = self._inner.response
        if cached:
            self._runtime.settle_model_call(hold, cached=True)
            return inner_call(
                messages=messages, response_format=response_format, **kwargs
            )
        try:
            result = inner_call(
                messages=messages, response_format=response_format, **kwargs
            )
        except BaseException:
            self._runtime.fail_model_call(hold)
            raise
        self._runtime.settle_model_call(
            hold, usage_tokens=_response_usage(result)
        )
        return result

    def response_stream(
        self, messages: Any, response_format: Any = None, **kwargs: Any
    ) -> Iterator[Any]:
        hold = self._reserve(messages, kwargs)
        cached = self._probe_cache(
            messages, response_format, kwargs.get("tools"), stream=True
        )
        inner_stream = self._inner.response_stream(
            messages=messages, response_format=response_format, **kwargs
        )
        if cached:
            self._runtime.settle_model_call(hold, cached=True)
            yield from inner_stream
            return
        saw_usage = False
        usage_total = 0
        try:
            for event in inner_stream:
                usage = _event_usage(event)
                if usage is not None:
                    usage_total += usage
                    saw_usage = True
                yield event
        except BaseException:
            # Interrupted before stream completion: UNKNOWN / keep estimate.
            self._runtime.fail_model_call(hold)
            raise
        self._runtime.settle_model_call(
            hold, usage_tokens=usage_total if saw_usage else None
        )

    # -- async seams --------------------------------------------------------

    async def aresponse(
        self, messages: Any, response_format: Any = None, **kwargs: Any
    ) -> Any:
        hold = self._reserve(messages, kwargs)
        cached = self._probe_cache(
            messages, response_format, kwargs.get("tools"), stream=False
        )
        inner_call = self._inner.aresponse
        if cached:
            self._runtime.settle_model_call(hold, cached=True)
            return await inner_call(
                messages=messages, response_format=response_format, **kwargs
            )
        try:
            result = await inner_call(
                messages=messages, response_format=response_format, **kwargs
            )
        except BaseException:
            self._runtime.fail_model_call(hold)
            raise
        self._runtime.settle_model_call(
            hold, usage_tokens=_response_usage(result)
        )
        return result

    async def aresponse_stream(
        self, messages: Any, response_format: Any = None, **kwargs: Any
    ):
        hold = self._reserve(messages, kwargs)
        cached = self._probe_cache(
            messages, response_format, kwargs.get("tools"), stream=True
        )
        inner_stream = self._inner.aresponse_stream(
            messages=messages, response_format=response_format, **kwargs
        )
        if cached:
            self._runtime.settle_model_call(hold, cached=True)
            async for event in inner_stream:
                yield event
            return
        saw_usage = False
        usage_total = 0
        try:
            async for event in inner_stream:
                usage = _event_usage(event)
                if usage is not None:
                    usage_total += usage
                    saw_usage = True
                yield event
        except BaseException:
            self._runtime.fail_model_call(hold)
            raise
        self._runtime.settle_model_call(
            hold, usage_tokens=usage_total if saw_usage else None
        )


# ---------------------------------------------------------------------------
# Tool guard (Candidate B tool seam)
# ---------------------------------------------------------------------------


def make_budget_tool_hook(
    runtime: AgnoBudgetRuntime,
    *,
    authorize: Callable[..., None] | None = None,
    tool_id_of: Callable[[str | None], str] = DEFAULT_TOOL_IDENTITY,
) -> Callable[..., Any]:
    """Build an Agno 3.3.2 ``tool_hooks`` entry with budget enforcement.

    ``authorize(tool_id, args, run_context)`` is the T4 boundary; the harness
    composition supplies it (at minimum for effect-class tools). It runs
    BEFORE any budget reservation (frozen order: T4 authorization -> budget
    -> T5/T2 effects inside ``next_func``).

    The hook accepts Agno's hook contract parameters (``agent`` /
    ``run_context`` / ``name`` / ``func`` / ``args``) so both sync and async
    executions use it. Denials raise ``StopAgentRun`` wrapping the typed
    error, which Agno re-raises from ``FunctionCall.execute`` and turns into
    a run stop - the underlying tool never executes.
    """

    def budget_tool_hook(
        agent: Any = None,
        run_context: Any = None,
        name: str | None = None,
        func: Callable[..., Any] | None = None,
        args: Mapping[str, Any] | None = None,
    ) -> Any:
        tool_id = tool_id_of(name)
        # 1. T4 authorization. Identity is the frozen tool id only; arguments
        #    are the tool's own schema arguments (never budget-shaped input).
        if authorize is not None:
            try:
                authorize(tool_id, dict(args or {}), run_context)
            except Exception as exc:
                if isinstance(exc, BudgetExhausted):
                    raise
                raise _stop_run(exc) from exc
        if func is None:
            raise BudgetError(
                "budget_invalid_arguments",
                "tool hook requires a next-func to guard",
            )
        # 2. T6 budget reservation (run + tenant scopes, one transaction).
        runtime_ctx = runtime.ctx
        run_id = runtime_ctx.run_id if runtime_ctx is not None else "norun"
        step_id = _step_identity(getattr(run_context, "messages", None))
        try:
            hold = runtime.reserve_tool_call(
                tool_id=tool_id,
                tool_name=name,
                run_id=run_id,
                step_id=step_id,
            )
        except BudgetExhausted as exc:
            raise _stop_run(exc) from exc
        # 3. Execute the guarded chain; T5 approval / T2 effect transaction
        #    for effect tools happens inside ``next_func`` exactly as before.
        from agno.exceptions import StopAgentRun as _StopAgentRun

        try:
            result = func(**dict(args or {}))
        except BaseException as exc:
            if isinstance(exc, _StopAgentRun):
                raise
            # Side-effect outcome uncertain after a failure: keep UNKNOWN.
            runtime.fail_tool_call(hold)
            raise
        # 4. T6 settlement.
        runtime.settle_tool_call(hold)
        return result

    return budget_tool_hook


def _stop_run(exc: BaseException) -> Any:
    from agno.exceptions import StopAgentRun

    return StopAgentRun(exc)

# ---------------------------------------------------------------------------
# Agent composition
# ---------------------------------------------------------------------------


def build_guarded_agno_agent(
    *,
    model: Any,
    runtime: AgnoBudgetRuntime,
    tools: Sequence[Any] = (),
    authorize: Callable[..., None] | None = None,
    tool_hooks: Sequence[Callable[..., Any]] = (),
    fallback_config: Any | None = None,
    db: Any | None = None,
    **agent_kwargs: Any,
) -> Any:
    """Build an Agno 3.3.2 Agent whose model seam and tool seam are guarded.

    - The primary model is wrapped in :class:`BudgetGuardedModel`.
    - EVERY fallback model in ``fallback_config`` (on_error, on_rate_limit,
      on_context_overflow) is wrapped too, with an ``attempt`` index so the
      optional ``retry`` dimension is reserved per fallback attempt.
    - The budget tool hook is prepended to ``tool_hooks`` so no composed hook
      can bypass budget enforcement.
    """
    try:
        from agno.agent import Agent
        from agno.models.fallback import FallbackConfig
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "Install the agno optional dependency group to use this builder"
        ) from exc

    if db is not None and type(db).__name__ == "PostgresDb":
        raise RuntimeError(
            "raw PostgresDb is forbidden: use TenantAwarePostgresDb"
        )

    guarded_fallback = None
    if fallback_config is not None:
        if not isinstance(fallback_config, FallbackConfig):
            raise BudgetError(
                "budget_invalid_arguments",
                "fallback_config must be an Agno FallbackConfig",
            )
        guarded_fallback = FallbackConfig(
            on_error=[
                BudgetGuardedModel(
                    m, runtime, role=f"fallback-{i + 1}", attempt=i + 1
                )
                for i, m in enumerate(fallback_config.on_error or [])
            ],
            on_rate_limit=[
                BudgetGuardedModel(
                    m, runtime, role=f"rate-limit-fallback-{i + 1}",
                    attempt=i + 1,
                )
                for i, m in enumerate(fallback_config.on_rate_limit or [])
            ],
            on_context_overflow=[
                BudgetGuardedModel(
                    m, runtime, role=f"overflow-fallback-{i + 1}",
                    attempt=i + 1,
                )
                for i, m in enumerate(
                    fallback_config.on_context_overflow or []
                )
            ],
            callback=fallback_config.callback,
        )

    hooks = [make_budget_tool_hook(runtime, authorize=authorize)]
    hooks.extend(tool_hooks)

    return Agent(
        name=agent_kwargs.pop("name", "atlas-t6-budget-guarded-agent"),
        model=BudgetGuardedModel(model, runtime, role="primary"),
        tools=list(tools),
        db=db,
        tool_hooks=hooks,
        fallback_config=guarded_fallback,
        markdown=False,
        **agent_kwargs,
    )


# ---------------------------------------------------------------------------
# Recovery / queue retry / deployment affinity re-binding
# ---------------------------------------------------------------------------


class AgnoBudgetRecovery:
    """Recovery job over W1 BudgetService (never a budget reset).

    Budget identity stays ``(tenant_id, run_id)`` across worker restarts,
    queue retries and deployment affinity moves: the recovery job re-resolves
    the frozen context by that key, reclaims expired owner leases into
    verifier-gated UNKNOWN and lets the conservative sweep settle them. Agno
    job ids, attempt counters and queue fencing are never budget accounting.
    """

    def __init__(
        self,
        service: BudgetService,
        *,
        policy_id: str = DEFAULT_POLICY_ID,
        policy_version: str = DEFAULT_POLICY_VERSION,
    ) -> None:
        if not isinstance(service, BudgetService):
            raise BudgetError(
                "budget_invalid_arguments",
                "recovery requires a BudgetService instance",
            )
        self._service = service
        self._policy_id = policy_id
        self._policy_version = policy_version

    def recover(
        self,
        *,
        tenant_id: str,
        run_id: str,
        sweep_after_seconds: float | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        ctx = self._service.resolve_budget_context(
            tenant_id=tenant_id,
            run_id=run_id,
            policy_id=self._policy_id,
            policy_version=self._policy_version,
        )
        reclaimed = self._service.reclaim_expired_leases(
            tenant_id=tenant_id, run_id=run_id, limit=limit
        )
        swept = self._service.sweep_unknown(
            tenant_id=tenant_id,
            run_id=run_id,
            older_than_seconds=sweep_after_seconds,
            limit=limit,
        )
        return {
            "budget_id": ctx.budget_id,
            "tenant_id": ctx.tenant_id,
            "run_id": ctx.run_id,
            "policy_id": ctx.policy_id,
            "policy_version": ctx.policy_version,
            "reclaimed_leases": reclaimed,
            "swept_unknowns": [
                settlement.reservation_id for settlement in swept
            ],
        }
