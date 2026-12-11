import json, os, uuid
os.environ["ATLAS_EVAL_PG_DSN"] = "postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test"
from langchain_core.messages import ToolMessage
from langgraph.checkpoint.postgres import PostgresSaver
from atlas_eval.adapters.deepagents_langgraph import build_deepagents_graph
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

class Noop(BaseChatModel):
    @property
    def _llm_type(self): return "noop"
    def bind_tools(self, tools, **kw): return self.bind(tools=tools, **kw)
    def _generate(self, messages, stop=None, run_manager=None, **kw):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=""))])

tid = f"t2-debug-{uuid.uuid4().hex[:8]}"
msgs = [
    ToolMessage(content=json.dumps({"order_snapshot": {"orders": []}}), tool_call_id="call-step-a", name="step_a_tool"),
    ToolMessage(content=json.dumps({"payment_snapshot": {}}), tool_call_id="call-step-b", name="step_b_tool"),
]
ck = {
    "v": 1, "id": uuid.uuid4().hex, "ts": "2026-12-11T00:00:00Z",
    "channel_values": {"messages": msgs, "run_id": "debug"},
    "channel_versions": {"messages": 1, "run_id": 1},
    "versions_seen": {}, "updated_channels": ["messages", "run_id"],
}
cm = PostgresSaver.from_conn_string(os.environ["ATLAS_EVAL_PG_DSN"])
saver = cm.__enter__()
try:
    saver.setup()
    config = {"configurable": {"thread_id": tid, "checkpoint_ns": ""}}
    saver.put(config, ck, {"source": "input"}, {})
    got = saver.get_tuple(config)
    cv = got.checkpoint.get("channel_values", {})
    print("get_tuple channel_values keys:", list(cv.keys()))
    m = cv.get("messages")
    print("messages type:", type(m), "len:", len(m) if hasattr(m, "__len__") else "?")
    if m:
        print("first msg:", type(m[0]), repr(getattr(m[0], 'content', m[0]))[:120])
    graph = build_deepagents_graph(model=Noop(), tools=[], checkpointer=saver, system_prompt="x")
    state = graph.get_state(config)
    print("state.values keys:", list((state.values or {}).keys()) if state else None)
    sm = (state.values or {}).get("messages") if state else None
    print("state messages:", type(sm), len(sm) if sm is not None else None)
    if sm:
        for x in sm[:3]:
            print("  ->", type(x), repr(getattr(x, 'content', x))[:100], "type attr:", getattr(x, 'type', None))
finally:
    cm.__exit__(None, None, None)
