import pytest


def test_deepagents_langgraph_factory_builds_compiled_graph():
    pytest.importorskip("deepagents")
    pytest.importorskip("langgraph")
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    from atlas_eval.adapters.deepagents_langgraph import (
        build_deepagents_graph,
        in_memory_checkpointer,
    )

    graph = build_deepagents_graph(
        model=FakeListChatModel(responses=["Investigation complete."]),
        checkpointer=in_memory_checkpointer(),
    )
    assert callable(graph.invoke)
    graph_nodes = graph.get_graph().nodes
    assert graph_nodes


def test_agno_agentos_factory_builds_fastapi_app(tmp_path):
    pytest.importorskip("agno")
    from agno.models.openai import OpenAIChat

    from atlas_eval.adapters.agno_agentos import (
        build_agno_agent,
        build_agentos_app,
        sqlite_session_store,
    )

    db = sqlite_session_store(tmp_path / "agno.db")
    agent = build_agno_agent(model=OpenAIChat(id="gpt-5.5"), db=db)
    agent_os, app = build_agentos_app(agent=agent, db=db)

    assert agent_os is not None
    assert app is not None
    paths = {route.path for route in app.routes}
    assert any(path.startswith("/agents/") for path in paths)
