# 从选型到安全实验平台
README.md:3–31、b151f07 docs/TEST_PLAN.md、4a1a31a docs/ARCHITECTURE.md:3–20（E4）明确比较 DeepAgents + LangGraph 与 Agno AgentOS 在相同故障下的可恢复性与安全归属。期望复用执行、工具、图快照或会话与服务入口。共同协议、故障注入、持久化、模拟副作用、审批、授权、预算、证据从首版就在范围内（e8fee3e、4346b42、bb14452）。真实交易被明确排除。委托方更高层目标是单人快速交付航空 AI，仓库只承接其中风险验证一环。

阶段与证据 | 新模块、依赖及复杂度 | 新保证与选型增量 | 业务价值及边界
---|---|---|---
M1/M2 docs/PREFLIGHT.md | 构造器、SQLite 到 PG，pyproject.toml:14–18 固定框架与 psycopg | 构造和数据库就绪 | 排除不可运行组合
T1 reports/t1/T1_RUNTIME_INTEGRATION_REPORT.md:1–16 | worker/controller、子进程 kill、PG saver | 进度与 session 恢复语义可区分 | 长任务有用，短查询可重查
T2 docs/t2/T2_PHASE2_GATE_REPORT.md、effects/ | 模拟退款、账本与崩溃窗口 | 工具重入可比较，去重归业务 | 写前必需，未验证供应商
T3 4c8a3a0、docs/t3/T3_PREFLIGHT_REPORT.md | 预检拒绝后引入主体、注册、M1–9、RLS、两存储包装 | 租户反例推动修正，暴露扩展成本 | 真实读也需要隔离
T4 2adc6cd→b3789c7 | authorization.py 与对抗 runner，依赖可信上下文 | 共同授权负例，区分度低 | 拦截越权应保留
T5 8c7e02f→2cc7bba | approval.py、重启与令牌生命周期，依赖账本 | 防重放，报告记录明文配置整改 | 有写操作才需完整协议
T6 0cc5bf→411f5ce→4840153 | 预算表、模型包装、流式结算与调用身份，依赖框架内部接口 | 发现接入缺陷，尚无正式结论 | 限额有用，精细分摊需求未证
当前 a273ac8→3ea87c7 | pg.py、t1_worker.py 共 +3/−1，另增修复契约 | 未改预算实现 | 尚缺四源业务闭环

E5 判定：安全研究目标连续，范围扩张集中在实现深度。T3 有具体失败驱动；T6 从 README 的超限停止推进到精确流式核算，未见业务计费需求或把双适配器批准为生产底座的决定。不能据此断言组织从未决策。距离选型仍差同题任务质量、接入工时与升级验证，距离上线另差 IAM 和真实数据契约。
