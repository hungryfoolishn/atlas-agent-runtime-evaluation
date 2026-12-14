# 责任与处置矩阵（合并自研组件处置）

3ea87c7，E2 来源沿用 RUNTIME_CALL_GRAPH，处置 E5。Atlas 现有服务覆盖度全部待确认。下表列出删除代价与维护面。框架完整供给见 W2，未接入不等于上游缺失。

能力 / 模块 | 已接线责任或缺口 | 只读阶段处置、损失与维护
---|---|---
Agent Loop、Tool Calling、Registration | 两栈原生循环和调度，自研显式工具列表与脚本 | KEEP_BUT_SIMPLIFY 单栈白名单，失去绑定则无法限制工具集，升级复测签名
Planning、MCP、Skills、Sub-agent | 脚本不能验证规划，未证实前两种扩展进入业务，Deep 默认子代理有限制，adapters/deepagents_langgraph:6–74 | DEFER 通用扩展，暂失开放任务覆盖，避免权限传播
Context、Memory | security_context 自研身份，模型输入脚本，无长记忆业务证据 | MUST_KEEP 可信上下文，持续维护主体映射，延后记忆避免串租
Checkpoint、Session、Recovery | 两种存储扩展、PG 与 worker，见调用图 | KEEP_BUT_SIMPLIFY 短请求可重查，长任务恢复延后，保留隔离测试，减少双存储升级
Durable Queue、Worker Lifecycle、Retry | controller 子进程与重启，未证实通用队列 | EVALUATION_ONLY 保留故障复现，放弃后台续跑，业务需跨天再评估工作流引擎
Authorization、Tenant Isolation | authorization:303、run_registry:318,490,552、PG 约束和两端包装 | MUST_KEEP 服务端对象授权与隔离，删则越权风险，IAM 仅可供身份，策略回归持续
Approval、Effect Idempotency、State Machine | approval:436,780，effects/ 与 ledger 业务模拟，PG 事务 | MOVE_TO_BUSINESS_SERVICE 写前必须，缺则重复执行或绕审批，业务维护对账与状态迁移，框架暂停不足
Budget、Metering、Cost | budget:641、budget_schema 与两端自研，非全路径 | KEEP_BUT_SIMPLIFY 保留超时、次数及限额，延后精算损失分摊，网关可候选计量，业务配额仍归服务端
Streaming、Invocation Identity、Fallback | agno_budget:705,763,844,929–947 与 budget_integration:330,521–575 独立扩展 | DEFER 禁用未证实链路，损失流式体验与切换，避免重复结算，重启前需验证并发和重试
Audit、Observability | run_registry:802、pg:413、实验事件与证据 | MUST_KEEP 脱敏决策记录，删则无法追责，通用追踪可替代展示，留存与访问控制自管
models、security、store、controller、fixtures、formal、batch、crash | 共享类型、早期 SQLite 与故障注入 | EVALUATION_ONLY 历史可复现，删则失回归，按需维护环境
pg、run_registry | 数据结构、绑定和恢复校验 :671 | KEEP_BUT_SIMPLIFY 保留租户绑定约束，迁移脚本限实验，失去绑定则恢复对象不可信，需兼容性测试
