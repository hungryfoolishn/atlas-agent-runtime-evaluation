# 实验路径与接线边界

E2 3ea87c7，路径相对 src/atlas_eval。H 自研，N 原生，F 模拟，B 业务语义，D 数据库。以下为静态路径，未复跑。

* H t1_controller / t2_controller → H t1_worker.py:435,455 分派 → H adapters/deepagents_langgraph.py:74 构图 → N graph.invoke (t1_worker:126–130) → F t1_runtime:738 脚本模型 → N 工具调度 → H :508,569 工具 → B 公共边界 → D PG。状态侧 H adapters/langgraph_tenant_checkpointer:112,150–169 包 N saver，重启由 H 重新构图，N invoke(None) 续跑 (:165–177)。
* 相同入口 → H t1_worker:185–235 **直接构造 Agent** → N Agent.run 每步一次 → F t1_runtime:1095 → N 调度 H :925 工具 → B 公共边界 → D PG。H adapters/agno_tenant_db:50,118–166 扩展 PostgresDb，H t1_runtime:1151 读会话，H worker:323–330,384–391 按工具名求剩余步骤。会话保存与恢复决策要分别计分。
* B t1_runtime:249,260–345,423–474 按场景执行只读授权或退款参数、权限、审批判断，effects/service:136,394 模拟核验与事务，effect_ledger:1–12 存储及 fencing。无真实支付回执。两栈各有工具绑定和状态适配两层，另有独立 T6 调用拦截层。
* adapters/agno_agentos:41 建应用不能证明请求经过 AgentOS。adapters/base:33 CandidateAdapter 仅定义，src 无统一调用。T6 schema 已在 pg:450 接入，但 src 未见导入 agno_budget 或 budget_integration 的统一 worker 路径，见 tests/test_t6_phase1_integration.py:57 与 tests/audit_t6_w3_streaming.py:30。不能据单测推断全路径。worker_proc:1–14、_t2_stub_worker 属模拟路径；batch、formal、evidence、preflight、crash 模块为实验驱动。真实供应商、生产队列与运营审批 UI 未见接线。