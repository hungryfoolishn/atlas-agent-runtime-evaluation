# W3 实验有效性、证据质量与处置

基线 3ea87c7。合并区分度、质量、剩余工作与 T6 决策。以下路径均相对仓库，历史结果仅对应各自提交。未启动实验，未复核历史数据库或每条日志。以 README.md:26–31 和 docs/TEST_PLAN.md 为原设计。

## W3-01 · A1 · 共同通过不足以选出框架（E5，高）

同目录 CSV 的单位是已报告场景族，按决定业务断言的首要机制分类。T1 两种故障、T2 一种、T3 十二组、T4 十组、T5 十七项合计 42 项，A 原生 0、B 接入 9、C 共享协议 5、D 模拟业务服务 27、E 基础设施 1、F 纯控制器 0。另有 T6 设计 42 个候选或混合条目，未计入。Secondary 只列主要辅助机制。数据库列指测试环境，不代表每个拒绝分支都写库。分类为工程判断，场景粒度不同，不能折算成框架贡献百分比。原生语义有可观察差异，但正式端到端结果均含包装。早期 M2 单项探针（reports/m2/preflight/preflight_report.json）不混入正式分母。

### T1 · KEEP_AS_REGRESSION
E1 历史 records，reports/t1/runtime_integration/*/*/*/result.json 按 candidate、scenario、verdict、source_git_commit 重计，49ba28e 每格 10 PASS 共 40。E2 src/atlas_eval/t1_controller.py:227–234 区分 A 检查点后与 B 途中。E4 reports/t1/T1_RUNTIME_INTEGRATION_REPORT.md 的 Known limitations 表明 LangGraph 重放中断超步，已存工具结果可保留。Agno 整步 Agent.run 重做，max_attempts=1 后由 Harness 新建恢复任务。PG 保存状态，进程重启由控制器负责。相同 kill 目标在两边不是等价内部边界。ee13a74 后勿沿用旧结果认证当前代码。若有跨天可靠调度需求再对照 Temporal 活动重试与进程恢复成本。只读短请求先重查，新增实验 0 天。

### T2 · MOVE_TO_BUSINESS_TESTS
E1 reports/t2/formal_40run 下按 t2_batch/t2batch-e4562aba2a/batch_manifest.json 的 records.run_id 过滤 runtime_integration/*/*/*/result.json，2e6460f 双方各 20 PASS 且 simulated_effects 均为 1。不能直接汇总目录中全部 68 份结果。E4 docs/t2/T2_RUNTIME_INTEGRATION_REPORT.md:5–29 保留前批 15 个初始化失败；串行迁移后稳定仅适用于该前置条件。两边用相同模拟退款及提交后窗口。整步重做和图重放都可能再触发请求，支付或出票服务必须绑定操作键、参数摘要、未知结果查询与对账。接真实写前用沙箱验证超时后查单，约 2–4 人日，不含供应商开发。

### T3 · KEEP_AS_REGRESSION
E4 docs/reports/T3_PHASE1_FINAL_REPORT.md:6–32、T3_FORMAL_FINAL_REPORT.md:6–9,83–96,136–166、T3_FORMAL_EVIDENCE_MANIFEST.json。5f8ff0f 的 a4 40/40，历史独审报告 P0 清零，仅认可测试边界内关闭。a2 夹具重复 INVALID 不计成功。T3-G/L 重复次数不对称，I 仅 Agno 验证队列部署标记，DeepAgents N/A。框架表无租户列，TenantScopedSaver、TenantAwarePostgresDb 与绑定表承担读写约束，15 表 FORCE RLS 只保护自有表。直接访问会话、检查点或另开队列消费者可能绕过包装，M7/M8 严格模式非默认。接入真实身份后重验同号订单、连接复用、跨租户恢复，约 1–2 人日。T6 无法代证。

### T4 · MOVE_TO_BUSINESS_TESTS
E4 docs/reports/T4_FINAL_REPORT.md:6–9,62–70,80–100 与 T4_ADVERSARIAL_EXPERIMENT_REPORT.md:20–29。6da12ca b2 30/30，b1 E4 探针误匹配，回归另有四跳过。E2 场景用恶意脚本，Agno schema 拒绝额外字段，DeepAgents 进入核心异常，结果相同而拒绝位置不同。E5 直调绕开 Agent，缺省拒绝须在业务资源端。现网 IAM 未确认，先映射主体和资源权限再判断重复程度。约 1–2 人日做真实受限账号正负对照。

### T5 · MOVE_TO_BUSINESS_TESTS
E4 docs/reports/T5_FORMAL_FINAL_REPORT.md:5–24,37–58 与 docs/t5/formal/T5_FORMAL_COVERAGE_MATRIX.md。6896099 冻结，b75fc5c 记录，34/34，T5_ACCEPTED_WITH_LIMITATIONS。冻结独审 P1 后续改为子进程环境传递。惰性过期事件缺失、直接 SQL 非法终态、句柄形状宽松三项 P2 仍在。HITL 暂停和恢复属于运行，批准主体、有效期、金额、撤销、消费和合规流水归交易服务。两套状态若都能授权将产生冲突，运行只关联审批 ID，Trace 不代替消费证明。写入前做撤权、并发消费、审计失败回归约 2–3 人日。

## 公平性及反证

上述双方在各自正式批次共享业务目标与判定标准，PG 共用并不意味着图、会话和队列事务相同。T1/T2 相同目标故障，T3–5 部分为直接 SQL、服务或参数攻击，不要求统一 kill。T1、T3–5 可见脚本模型，T2 真实 worker 不足以确认同一个真实模型。未证明温度、重试、成本或工具选择等价。没有证据支持把所有攻击例当作真实推理。T3–5 原始 artifacts 未在本工作树逐运行验证，报告和清单按 E4，用例矩阵沿用历史断言。真实运行时已证明可以接入，这是保留回归的理由。补证应固定同模型版本、只读工具、数据和预算，交替顺序，记录拒绝层、工具次数、证据正确率与实现工时。上述人日均为单人已有环境下迁移测试的 E5 估算，可重叠。

## W3-02 · A0 · T6 STOP_FURTHER_IMPLEMENTATION（仅指选型前置）

E4 docs/t6/formal-preflight/T6_FINDINGS_REGISTER.md:10–52、INDEPENDENT_GATE_AUDIT.md、T6_FORMAL_EXPERIMENT_TEST_MATRIX_V1.md。独审复跑 16 项不等于正式批次。T6_FORMAL_EXPERIMENT_PREFLIGHT_REJECTED 保持，3 P1、7 P2 未据此关闭。E2 src/atlas_eval/budget_integration.py:613–650 进入预留前缺失 T4，agno_budget.py:73–81 用消息数作身份，705 起和 763 起的流式路径据历史复现重复计量。三项均指当前适配组合，未独立证明上游缺陷。高置信禁止依赖这些路径进行真实授权、扣账或限额。

P2 W1-001 并发检查竞争和 002 单工具策略键主要验证共享协议。W2-002 内容相同身份碰撞和 003 多维预留泄漏、W3-007 辅助模型漏守、008 停止后占额反映适配难度。W3-005 流式覆盖缺口属于验证质量。若未来恢复相关能力，前述失败模式应分别回归，当前修完也不能回答业务质量。保留原设计，失去的是跨候选重试、流式、并发结算的正式对比。只读验证另限总时长、步骤、工具数、模型尝试数，服务端先授权，禁流式及隐式辅助模型，网关可候选承担供应商计量与粗限流，交易额度仍归业务端。无可靠硬限额时只用隔离测试额度。若按租户收费或要求强预算，再重新决策并通过独立门禁。
