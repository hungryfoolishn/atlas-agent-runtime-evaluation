# W2 开源选型、成熟度及源码索引

2026-12-14，3ea87c7，pyproject.toml:16–17。E2 用 docker-host 主仓 .venv/lib/python*/site-packages 中同版本安装源码与 METADATA 核查，以下均为包内行号。E3 通过服务器 gh api repos/{owner}/{repo} 及 /releases?per_page=50、/commits、/pulls 抽样，按包过滤发布，未校验 wheel 与标签逐字相同。动态信息仅为查询快照。

|包及源码入口|许可、星、开放事项含 PR|近期发布和变更，未回填基线|近期提交者样本、开放 PR|
|---|---|---|---|
|[D DeepAgents 0.7.47](https://github.com/langchain-ai/deepagents/blob/deepagents%3D%3D0.7.47/libs/deepagents/deepagents/graph.py) [文档](https://docs.langchain.com/oss/python/deepagents/overview)|MIT 31987 260|[0.7.48](https://github.com/langchain-ai/deepagents/pull/8320) 技能列表定制，[0.7.49](https://github.com/langchain-ai/deepagents/pull/8337) 提高 LangGraph 和 LangSmith 依赖下限|12/13 mdrxy、jkennedyvz，[8459](https://github.com/langchain-ai/deepagents/pull/8459)|
|[G LangGraph 1.3.1](https://github.com/langchain-ai/langgraph/tree/1.3.1/libs/langgraph/langgraph) [持久执行](https://docs.langchain.com/oss/python/langgraph/durable-execution)|MIT 46284 525|12/10 至 12/12 三版，[1.3.3](https://github.com/langchain-ai/langgraph/releases/tag/1.3.3) 弃用 v3 事件流并修复同线程并发问题|12/12 eliornl，亦有机器人，[10136](https://github.com/langchain-ai/langgraph/pull/10136)|
|[A Agno 3.3.2](https://github.com/agno-agi/agno/tree/v3.3.2/libs/agno/agno) [文档](https://docs.agno.com/)|Apache-2.0 43493 2096|12/02 至 12/11 四版，[3.3.3](https://github.com/agno-agi/agno/releases/tag/v3.3.3) 增加 MCP elicitation 暂停|12/14 ashpreetbedi、12/11 kausmeows，[12391](https://github.com/agno-agi/agno/pull/12391)|

## 原生矩阵（同格逐项同级）

R NATIVE_READY 仅指可直接调用的基础操作，L NATIVE_LIMITED，X EXTENSION_REQUIRED，E EXTERNAL_COMPONENT_REQUIRED，C CUSTOM_REQUIRED，? NOT_VERIFIED。没有证据断言 NOT_SUPPORTED。均未在此窗口执行。D 行指 graph.py:create_deep_agent 296 起，A 行默认 agent/agent.py。

|能力|D+G|A|依据与 Atlas 限制|
|---|---|---|---|
|Agent Loop、Tools、结构化输出|R|R|D 296、1074 response_format，A 197、323、1529 run。输出仍校验订单证据|
|ReAct / Planning|L|L|以上循环可迭代调工具，无规划正确率证据|
|工具注册|X|X|传工具列表与 A Toolkit，需可信白名单和版本|
|MCP|X|L|D 注入外部封装，A tools/mcp/mcp.py:296 MCPTools，禁动态信任|
|Skills、上下文、压缩、Memory|L|L|D 990、1012、1018，A 103–122、191、383。摘要不可覆盖交易事实|
|Sub-agent、Multi-agent|L|L|D 975–998，A team/team.py:86 Team，委托不授予权限|
|Workflow|R|R|G graph/state.py:1181 compile，A workflow/workflow.py:655 Workflow，另做状态一致性|
|Filesystem、Sandbox|L、E|?、E|D 967 文件中间件不提供主机隔离，MVP 禁执行|
|Checkpoint、Durable Execution|L、L|?、?|G checkpoint/postgres/__init__.py:45,268 PostgresSaver.put (3.2.1)，D 1076，需稳定 thread、同步保存与可重放节点。A os/checkpoints.py:17 构造消息条目不足以证明任意步骤恢复|
|HITL、Session|L|L|G types.py:976 interrupt，D 1029，A 102–122 及下述 continuation。服务校验审批摘要、期限与归属|
|Streaming、Async、Concurrency|R、R、L|R、R、L|G pregel/main.py:2768 stream、3176 astream，A 1529 run、1636 arun，未证同订单串行|
|Retry、Fallback|L、X|L、L|D 669 ToolRetryMiddleware，A 312、88–90。切换模型与重试均需重新准入|
|API Server、Worker、Background Tasks|E、E、X|R、L、L|按当前嵌入方式。A os/app.py:447 AgentOS、2172 get_app，os/job_queue.py:60 apply_queue_config、350 aenqueue_ticket，需验证持久存储、租约及故障恢复|
|Observability、Evaluation、Deployment|X、X、E|X、X、E|接流事件、指标与业务金标，另供托管环境。未计商业控制台|
|Authentication、Authorization、Multi-tenancy|E、C、C|L、L、C|A os/auth.py:26 verify_internal_service_request、83 resolve_authorization_provider。均需 IAM、资源策略与租户分区|
|Budget、Model Usage、Cost|C、X、X|C、L、L|A metrics.py:37 BaseMetrics 等见下。记录不保证跨进程硬上限|

A agent/agent.py:1726 continue_run，1810 acontinue_run，metrics.py:40–49 cost 可空，80–81 合并。未知金额不可按零结算。

## 替代矩阵、接入成本与短名单

E5 单人 Python 3.11+，复用一个应用及现成 PG 实例（可用性 E6），每个配置或接口含回归约 50–100 行、0.5–1 日。按接口数估算，排除共用业务工具、IAM 和真实联调。列示新增常驻服务/逻辑库，组件按增量计算。链接为 E3 滚动文档，2026-12-14，未锁特定发行版，非部署验收。

|选项|接口数、行数、服务/库|替代与保留|部署、运维、学习、升级、定位风险及取舍|
|---|---|---|---|
|D+G|4–6，200–600，0/1|图、存储、恢复、路由、暂停、事件，保留业务账本|中、中、高、高、中。适合确有中断续跑要求，防图状态格式锁定|
|A+AgentOS|3–5，150–500，0/1|Agent、API、会话、权限映射、指标，暂关队列和跨会话记忆|低、中、中、中、中。独立 API 首试，已有 API 则收益下降，防会话表锁定|
|[Temporal](https://docs.temporal.io/activities)|5–9，250–900，2+/1+|替换队列、重试、编排、恢复协调。Activity 外部效果需业务键和未知结果对账|均高。只有跨日任务、补偿和积压成为主问题才考虑，避免双重调度|
|[LiteLLM](https://docs.litellm.ai/docs/proxy/users)|3–6，150–600，1/1|代理路由、用量、价格及键预算。另控直连、并发预留、失败退款和流去重|中、中、中、高、高。多供应商治理时再测，增加网络故障点|
|[OPA](https://www.openpolicyagent.org/docs/integration)|3–5，150–500，1/0|抽出规则、决策和策略版本。调用方绑定 principal、查订单归属、拒绝异常|中、中、高、中、中。多服务共享复杂策略前保留小型本地规则|
|[OpenTelemetry](https://opentelemetry.io/docs/languages/python/)|2–3，100–300，0/0|已有接收端时接脱敏 trace，另存不可篡改业务凭证|低、低、中、中、中。无后端时先用结构日志|
|[MCP SDK](https://github.com/modelcontextprotocol/python-sdk)|2–4，100–400，1/0|复用协议与发现，注册审批、签名和授权仍归 Atlas|中、中、中、高、中。同进程四查询优先函数|

W2-01 A2（中置信）。上述 E2/E3 支持两套 SDK 都能承担只读循环。AgentOS 可减少独立服务的 API 和会话工作，反证是若已有受控 API 或要求精确图恢复，G 的持久化路径可能更省工。建议同模型同输入计时比较一次接入、一轮接口变更和重启回归，按正确率与越权硬门槛后再选一个。未发现必须扩到第三候选的已证缺口。把 DTO、业务鉴权、证据 ID 放在 SDK 外。

维护判断（E5）。发布密集且存在依赖下限和事件弃用变化，锁传递依赖，升级前回放流、续跑、权限及历史会话。G 文档能解释重放边界，A 需结合实现确认队列配置。开源包许可仅适用于核查对象，不推及云托管或商业控制面。公开事项数含 PR，不反映修复速度。三者 CI 覆盖率、安全修复时效、生产案例可迁移性、商业 SLA 与旧状态跨版本兼容均 NOT_VERIFIED，不据此加分。
