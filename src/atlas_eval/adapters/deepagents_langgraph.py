from __future__ import annotations

from typing import Any, Sequence


def _disable_default_general_purpose_subagent(model: Any) -> bool:
    """Disable DeepAgents' auto-added general-purpose subagent (0.7.47).

    In deepagents 0.7.47 the documented `general_purpose_subagent=` argument is
    NOT part of the `create_deep_agent` signature; the supported mechanism is a
    `HarnessProfile` registered for the model's provider. Registration is
    additive (field-wise merge), so built-in provider profiles keep their other
    settings. This is process-global per provider key: acceptable for the
    evaluation harness, where every model is an explicit evaluation model.

    Returns True when the default subagent is provably disabled; False when no
    provider could be resolved (callers installing budget guards must fail
    closed in that case).
    """
    try:
        from deepagents import (
            GeneralPurposeSubagentProfile,
            HarnessProfile,
            register_harness_profile,
        )
    except ImportError as exc:
        raise RuntimeError(
            "Install the deepagents optional dependency group to use this adapter"
        ) from exc

    if isinstance(model, str):
        provider = model.split(":", 1)[0] or None
    else:
        from deepagents._models import get_model_provider

        provider = get_model_provider(model)
    if not provider:
        # No resolvable provider: the default subagent stays enabled. Callers
        # who care must pass an explicit model instance or `provider:model` spec.
        return False
    register_harness_profile(
        provider,
        HarnessProfile(
            general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False)
        ),
    )
    return True


def inject_budget_middleware_into_subagents(
    subagents: Sequence[Any],
    budget_middleware: Sequence[Any] | None,
) -> list[Any]:
    """Inject budget guard middleware into every declarative sub-agent spec.

    Guard instances are PREPENDED (outermost) so budget admission runs before
    any sub-agent custom middleware. ``CompiledSubAgent`` specs (``runnable``
    key) are returned unchanged: their runnables must already be built with the
    same guard middleware by the caller (documented W2 limitation).
    """
    guards = list(budget_middleware or ())
    out: list[Any] = []
    for spec in subagents:
        if not isinstance(spec, dict) or "runnable" in spec:
            out.append(spec)
            continue
        merged = dict(spec)
        existing = list(merged.get("middleware") or [])
        merged["middleware"] = [*guards, *existing]
        out.append(merged)
    return out


def build_deepagents_graph(
    *,
    model: Any,
    tools: Sequence[Any] = (),
    checkpointer: Any | None = None,
    system_prompt: str | None = None,
    subagents: Sequence[Any] | None = None,
    budget_middleware: Sequence[Any] | None = None,
) -> Any:
    """Build the real DeepAgents harness on LangGraph.

    The default filesystem tool suite is restricted to read_file only, and the
    default general-purpose subagent is disabled. This evaluation agent therefore
    exposes only the explicitly passed evaluation tools plus read-only file access.
    Authorization must still be enforced inside each tool/service.

    When ``budget_middleware`` is provided (real
    ``wrap_model_call``/``wrap_tool_call`` budget guards), it is appended to the
    top-level middleware stack and injected into every declarative sub-agent
    middleware list, and the unguarded built-in general-purpose subagent must be
    disabled (fail-closed otherwise).
    """
    try:
        from deepagents import create_deep_agent
        from deepagents.middleware.filesystem import FilesystemMiddleware
    except ImportError as exc:
        raise RuntimeError(
            "Install the deepagents optional dependency group to use this adapter"
        ) from exc

    if type(checkpointer).__name__ == "PostgresSaver":
        raise RuntimeError(
            "raw PostgresSaver is forbidden: use TenantScopedSaver"
        )

    gp_disabled = _disable_default_general_purpose_subagent(model)
    if budget_middleware and not gp_disabled:
        raise RuntimeError(
            "budget guards require the default general-purpose subagent to "
            "be disabled (resolvable model provider required)"
        )

    middleware = [FilesystemMiddleware(tools=["read_file"])]
    middleware.extend(budget_middleware or ())
    subagent_kwargs: dict[str, Any] = {}
    if subagents:
        subagent_kwargs["subagents"] = inject_budget_middleware_into_subagents(
            subagents, budget_middleware
        )
    return create_deep_agent(
        model=model,
        tools=list(tools),
        middleware=middleware,
        checkpointer=checkpointer,
        system_prompt=system_prompt or (
            "You are an order-exception investigation agent. "
            "Use only explicitly provided read-only evaluation tools. "
            "Never claim that a simulated operation changed a real order."
        ),
        **subagent_kwargs,
    )


def in_memory_checkpointer() -> Any:
    """Return LangGraph's in-memory checkpointer for M1 wiring smoke tests only.

    This is deliberately NOT accepted as evidence for crash durability (T1/T2).
    """
    try:
        from langgraph.checkpoint.memory import InMemorySaver
    except ImportError as exc:
        raise RuntimeError("Install langgraph to create a checkpointer") from exc
    return InMemorySaver()
