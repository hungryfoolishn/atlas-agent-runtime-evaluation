from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence


def build_agno_agent(
    *,
    model: Any,
    tools: Sequence[Any] = (),
    db: Any | None = None,
) -> Any:
    """Build an Agno Agent with explicitly supplied evaluation tools."""
    try:
        from agno.agent import Agent
        from agno.db.postgres import PostgresDb
    except ImportError as exc:
        raise RuntimeError(
            "Install the agno optional dependency group to use this adapter"
        ) from exc

    if type(db).__name__ == "PostgresDb":
        raise RuntimeError(
            "raw PostgresDb is forbidden: use TenantAwarePostgresDb"
        )

    return Agent(
        name="atlas-order-exception-evaluation",
        model=model,
        tools=list(tools),
        db=db,
        instructions=[
            "Investigate the supplied simulated order exception.",
            "Use only explicitly provided evaluation tools.",
            "Never claim that a simulated operation changed a real order.",
        ],
        markdown=False,
    )


def build_agentos_app(
    *,
    agent: Any,
    db: Any,
    durable_queue: bool = False,
    max_attempts: int = 1,
) -> tuple[Any, Any]:
    """Return (AgentOS, FastAPI app).

    Durable Queue requires a supported durable store (Postgres or Redis per
    Agno's queue contract). The caller must provide and provision that store;
    this factory refuses to silently imply that SQLite sessions are a durable
    queue. max_attempts defaults to one to avoid automatic replay of tools with
    possible side effects.
    """
    try:
        from agno.os import AgentOS
        from agno.os import QueueConfig
    except ImportError as exc:
        raise RuntimeError(
            'Install Agno with the "os" extra to use AgentOS'
        ) from exc

    queue = None
    if durable_queue:
        if max_attempts < 1:
            raise ValueError("max_attempts_must_be_at_least_one")
        queue = QueueConfig(durable=True, max_attempts=max_attempts)

    agent_os = AgentOS(agents=[agent], db=db, queue=queue)
    return agent_os, agent_os.get_app()


def sqlite_session_store(path: str | Path) -> Any:
    """SQLite session DB for local M1 construction smoke tests only.

    Do not pass this store with durable_queue=True. T1 production-like queue
    experiments must use PostgreSQL or Redis with persistence configured.
    """
    try:
        from agno.db.sqlite import SqliteDb
    except ImportError as exc:
        raise RuntimeError(
            'Install Agno with the "sqlite" extra to use SQLite sessions'
        ) from exc
    return SqliteDb(db_file=str(path))
