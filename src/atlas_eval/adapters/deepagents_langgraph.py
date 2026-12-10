from __future__ import annotations

from typing import Any, Sequence


def build_deepagents_graph(
    *,
    model: Any,
    tools: Sequence[Any] = (),
    checkpointer: Any | None = None,
    system_prompt: str | None = None,
) -> Any:
    """Build the real DeepAgents harness on LangGraph.

    The default filesystem tool suite is restricted to read_file only, and the
    default general-purpose subagent is disabled. This evaluation agent therefore
    exposes only the explicitly passed evaluation tools plus read-only file access.
    Authorization must still be enforced inside each tool/service.
    """
    try:
        from deepagents import GeneralPurposeSubagentProfile, create_deep_agent
        from deepagents.middleware.filesystem import FilesystemMiddleware
    except ImportError as exc:
        raise RuntimeError(
            "Install the deepagents optional dependency group to use this adapter"
        ) from exc

    middleware = [FilesystemMiddleware(tools=["read_file"])]
    return create_deep_agent(
        model=model,
        tools=list(tools),
        middleware=middleware,
        general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
        checkpointer=checkpointer,
        system_prompt=system_prompt or (
            "You are an order-exception investigation agent. "
            "Use only explicitly provided read-only evaluation tools. "
            "Never claim that a simulated operation changed a real order."
        ),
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
