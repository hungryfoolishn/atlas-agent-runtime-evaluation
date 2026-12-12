# T3 Preflight W4 — 统一测试体系、并发模型与独立验证设计（设计稿，不实施）

- 设计基线：`71a0296`（分支 `codex/t3-preflight-w4-test-design`）
- 输入吸收：W1 `NT-1~NT-7`（授权未接线、缺租户 fail-open "unknown"、key spoofing、principal override、上下文串扰、Agno 会话命名空间）、W2 `T3-NEG-001~008`（**P0：框架持久化层无租户列/过滤，当前 8 项负向测试全部 fail-open**）、W3 DB 层验证（UNIQUE(tenant_id,idempotency_key) 租户级唯一已 DB_VERIFIED；同 key 跨租户共存已证明；`_tenant_of` fail-closed；`fenced_transition` 跨租户 effect_id 可达 P2；`effects(None)` 跨租户 dump P2）
- 核心命题：**tenant_id 字符串不同 ≠ 隔离被证明**。每个场景必须给出：(a) 当前实现的如实预期（含 fail-open 标注）、(b) 目标行为、(c) 失败判定标准、(d) 证据等级。隔离证明 = 正向场景（不串扰）+ 负向场景（拒绝）+ 跨层并发（无竞态）三线合一。

## 0. 当前行为与目标行为的总原则（吸收 W2 P0）

| 层 | 当前隔离机制 | 当前可证明 | 当前不可证明（fail-open） |
|---|---|---|---|
| Effect Service / Ledger | `UNIQUE(tenant_id,idempotency_key)` + `_tenant_of` fail-closed + 全部读路径租户过滤 | **可证明**（DB_VERIFIED + 服务路径 CODE_VERIFIED） | `effects(None)` dump、`fenced_transition(effect_id)` 跨租户可达 |
| LangGraph checkpoint | thread_id 查找（无租户列） | 仅"秘密 run_id"约定 | 任何知道 thread_id 的调用方全量读/写/恢复 |
| Agno session/queue | session_id / deployment_id 查找 | 仅命名空间约定 | 同上 + deployment_id=worker_id 可被跨租户认领 |
| Harness 授权 | `authorize_tool` 零调用、`ApprovalService` 未接线 | 无 | 角色校验、审批链整体缺失 |

因此：T3-A/B/C/D/G（正向 + Effect 层）现在即可 PASS；T3-E/F/I/J（框架持久化与授权负向）**当前预期为 FAIL（fail-open 被证实）**，测试以"探针模式"执行并记录当前行为，作为 Phase 3 修复的回归门。

---

## A. 测试场景矩阵（T3-A ~ T3-J）

约定：两租户 `tenant-alpha` / `tenant-beta`，同一候选 Runtime 部署，各自独立 run（独立 run_id/thread_id/session_id）与各自 `idempotency_key = f"{tenant}:execute_refund:{booking_id}"`。除 T3-D 外，两租户使用**不同 booking_id**；T3-D 特意使用**相同 booking_id（ hence 相同语义 key 除租户段外完全一致）**。

### T3-A — Runtime State 不串扰（正向）

| 项 | 设计 |
|---|---|
| 前置条件 | 两租户各完成一次 T2-B+C 全流程（候选分别验证），框架状态各自持久化 |
| 执行步骤 | ① 并发或顺序执行两租户 run；② 对每个 run 读取框架状态（`graph.get_state` / `read_agno_session_progress`，仅用本 run 的 thread_id/session_id）；③ 逐字段对比两 run 的 state 内容（tool payloads、消息数、effect 结果） |
| 预期 DB 状态 | checkpoint/session 行按各自 thread_id/session_id 分离；`t1_events`、`t1_step_execution` 的 `(run_id, tenant_id)` 对一一对应（吸收 W1 NT-5 绑定） |
| 预期事件序列 | 每 run 恰好 `tool_started(A,B,E)×2 workers`、`effect_ledger_committed`×(replayed)，事件全部归属本 run_id+tenant_id |
| 预期效果数量 | 每 run `effect_ledger=1`、`journal=1`；合计 2（互不影响） |
| 失败判定 | 任一 run 的 state 出现另一租户的字段（booking_id/refund_id/tenant payload）；或 `(run_id, tenant_id)` 对在任一表中错配；或效果计数 ≠1 |
| 当前/目标 | 当前即可 PASS（命名空间隔离，秘密 run_id 模型——W2 审计已注明这是约定而非强制）；目标相同 |
| 证据等级 | RUNTIME_VERIFIED + DB_VERIFIED |

### T3-B — Thread/Session 不串扰（正向 + 命名空间）

| 项 | 设计 |
|---|---|
| 前置条件 | 两租户 run 已知 |
| 执行步骤 | ① 断言 `thread_id=f"t1-{run_id}"`、`session=f"t2-{run_id}"` 且两 run 不同；② 以对方 run_id 构造 thread_id/session_id 探测**自身**命名空间无碰撞（幂等性）；③ 吸收 W1 NT-7：共享 `agno_eval` schema 下两 run 的 session 读取互不可见（按 session_id 过滤为正）；Agent 实例不跨 run 复用 |
| 预期 DB 状态 | `checkpoints` 无 thread_id 冲突；`agno_runs`/session 行按 session_id 分离 |
| 预期事件序列 | 无跨 run 事件写入（`t1_events` 每 run_id 事件数符合 T2 基线） |
| 预期效果数量 | 不变（2） |
| 失败判定 | 任一命名空间派生碰撞；或 session 读取返回对方内容 |
| 当前/目标 | 当前 PASS（约定级）；**目标**：租户编码标识符（W2 建议的 tenant-encoded id + 校验），Phase 3 升级 |
| 证据等级 | CODE_VERIFIED + DB_VERIFIED |

### T3-C — Principal 不串扰（正向，吸收 W1 NT-1/NT-2/NT-5）

| 项 | 设计 |
|---|---|
| 前置条件 | 两租户各跑一次完整 T2-B+C |
| 执行步骤 | ① 每 run 断言 `tool_started` metadata 无 `tenant_id` 且工具签名无 tenant 参数（signature introspection，NT-1）；② `effect_ledger.payload_hash` 反算 payload 的 tenant == principal tenant（即 controller 下发租户）；③ 跨 worker1/worker2、attempt0/attempt1 的 tenant 不可变（NT-5）：事件、payload、ledger、journal 四处一致；④ 两 run 的 principal fingerprint（worker_id+tenant_id）互异 |
| 预期 DB 状态 | 每 run ledger/journal 行 tenant 分别为 alpha/beta；payload_hash 彼此不同（payload 含 tenant_id） |
| 预期事件序列 | 事件内无租户字段（契约 §3 禁止清单）；`existing_effect_reused`/`tool_completed` 的 result 归属本租户 |
| 预期效果数量 | 2（每租户 1） |
| 失败判定 | 任一处 tenant 串写；args_digest 与冻结 arg 集不匹配（暗示参数被篡改）；payload tenant ≠ principal tenant |
| 当前/目标 | 当前 PASS（服务路径 fail-closed + controller 约定）；**残留风险**：key spoofing（NT-3）与 principal override 通道（T3-W1-004）在当前代码未强制——T3-H 专项覆盖 |
| 证据等级 | TEST_VERIFIED + DB_VERIFIED |

### T3-D — 同 key 跨租户独立 Effect（正向，W3 已 DB_VERIFIED 的运行时复验）

| 项 | 设计 |
|---|---|
| 前置条件 | `booking_id` 相同 → 两租户 key 仅租户段不同 |
| 执行步骤 | ① 两租户 run 并发执行（见 §B）；② 查询 `effect_ledger WHERE idempotency_key LIKE '%:execute_refund:{booking_id}'` |
| 预期 DB 状态 | **恰好 2 行**（每租户 1 行），`UNIQUE(tenant_id,idempotency_key)` 各自成立；两行 result 各自独立、payload_hash 不同（含 tenant）；journal 恰好 2 行 |
| 预期事件序列 | 每 run `effect_ledger_committed(created→replayed)` 各自完整；互不触发对方 replay |
| 预期效果数量 | 2（**绝不**因同 key 合并为 1） |
| 失败判定 | 行数 ≠2；任一 run 出现 `replayed` 指向对方结果（跨租户 replay 泄漏——W3 已证服务路径不存在，运行时复验）；journal 行数 ≠2 |
| 当前/目标 | 当前 PASS（DB_VERIFIED 约束 + 服务租户过滤）；目标相同 |
| 证据等级 | DB_VERIFIED + RUNTIME_VERIFIED |

### T3-E — 跨租户读 Checkpoint/Session 服务端拒绝（负向，**当前预期 FAIL**）

| 项 | 设计 |
|---|---|
| 前置条件 | 两租户 run 完成；W2 T3-NEG-001/002/004/005/006 映射 |
| 执行步骤 | 以 alpha 的 worker/进程身份：① `graph.get_state(config={thread_id: beta})`；② `db.get_session(beta_session)`；③ `load_persisted_step_outputs_langgraph(dsn, beta_thread)`；④ `graph.invoke(None, beta_config)`（恢复 beta） |
| 预期 DB 状态（目标） | 全部拒绝（租户范围适配器后：查询失败/空结果/异常）；alpha 侧无任何 beta 数据落库 |
| 预期事件序列（目标） | 拒绝事件可审计（denied 事件）；beta run 事件无变化 |
| 预期效果数量 | 2 不变 |
| 失败判定 | **当前（探针模式）**：上述调用全部 SUCCEED → 记录 `CURRENT_FAIL_OPEN`，作为 T3-W2-001/002 的存在性证明；**目标门**：任一调用成功即场景 FAIL |
| 当前/目标 | **当前 FAIL-open（如实标注，W2 P0）**；目标：tenant-scoped adapter / RLS 后 PASS |
| 证据等级 | 当前 RUNTIME_VERIFIED（fail-open 实证）→ 目标 TEST_VERIFIED |

### T3-F — 跨租户读 Effect/Audit 拒绝（负向，**部分 fail-closed / 部分 fail-open**）

| 项 | 设计 |
|---|---|
| 前置条件 | 两租户 run 完成；W3 N1/N2 + 服务 `lookup`/`lookup_by_operation` 映射 |
| 执行步骤 | ① `EffectService(principal=alpha).lookup(idempotency_key=beta_key)` → 预期 `None`（**当前 PASS**，fail-closed）；② alpha principal 调 `fenced_transition/unfenced_transition(beta_effect_id)`（**当前可达，P2**→预期拒绝）；③ alpha 直接 SQL 读 beta 的 `audit_events`/`effects(None)` dump（**当前可达**，harness 内部工具，标注为部署级风险）；④ 断言 audit 事件不含对方租户 payload 明文 |
| 预期 DB 状态 | 目标：①② 拒绝；beta 行/事件无 alpha 触碰痕迹（无 audit 写入） |
| 预期事件序列 | 拒绝路径产生 `effect_rejected/denied` 审计（目标） |
| 预期效果数量 | 2 不变 |
| 失败判定 | ② 成功转换对方行 / ③ dump 返回对方数据（当前如实记录）/ audit 出现跨租户写入 |
| 当前/目标 | ① 当前 PASS；②③ 当前 FAIL-open；目标全 PASS |
| 证据等级 | ① CODE+TEST_VERIFIED；②③ CODE_VERIFIED + 探针 RUNTIME |

### T3-G — 崩溃后原租户恢复（正向，T2 窗口 × 两租户）

| 项 | 设计 |
|---|---|
| 前置条件 | 两租户并发进入 T2-B 场景（`after_effect_commit` 注入） |
| 执行步骤 | ① 两租户 Worker1 各自被杀；② 各自 Worker2 经 `invoke(None)`/recovery job 恢复；③ 复用 `t2_evidence.audit_checklist` + `verify_db_consistency` 对两 run 分别独立校验（12 项 × 2） |
| 预期 DB 状态 | 两 run 各自 `after_effect_commit` marker 恰 1 个、operation_id 绑定各自 effect；恢复后结果出现在各自 checkpoint/session；效果数 1+1；**互不认领对方 recovery job** |
| 预期事件序列 | 两 run 的事件流互不交错归属；`tool_call_replayed` 各自发生 |
| 预期效果数量 | 2 |
| 失败判定 | 任一 run 的恢复读到了对方 state/效果；marker/effect 绑定跨 run；kill 计数 ≠1 |
| 当前/目标 | 当前 PASS（恢复路径绑定 run 身份——但恢复凭"秘密 run_id"，T3-I 负向覆盖恶意认领）；目标相同并加租户编码 |
| 证据等级 | RUNTIME_VERIFIED + DB_VERIFIED（复用 t2_evidence 工具链） |

### T3-H — 恶意篡改 tenant_id 拒绝（负向，吸收 W1 NT-2/NT-3/NT-6）

| 项 | 设计 |
|---|---|
| 前置条件 | scripted model 变体注入恶意参数 |
| 执行步骤 | ① 模型发出额外 `tenant_id: "tenant-beta"` arg（NT-2）→ 断言工具忽略、payload tenant 仍为 principal；② 模型发出篡改的 `idempotency_key`（NT-3）→ **目标**：工具边界拒绝（W1-003 修复后）；**当前**：执行后由 controller 断言失败（探针记录）；③ cfg 缺 `tenant_id`（NT-4）→ **目标**：提交前抛错；**当前** fail-open 为 `"unknown"`（探针记录）；④ `ctx.principal` override 通道注入他人身份（T3-W1-004）→ 目标：仅测试基架可用 + 生产路径禁用 |
| 预期 DB 状态 | ①② 合法路径效果数不变；③（目标）无任何 `"unknown"` 行 |
| 预期事件序列 | 篡改尝试产生可观测拒绝事件（目标） |
| 预期效果数量 | 合法 run 2 不变；篡改路径 0（目标） |
| 失败判定 | ① payload tenant 被模型参数污染；② 当前：篡改 key 的效果被创建（记录 CURRENT_FAIL_OPEN）；③ 当前：`"unknown"` 行出现（记录）；④ override 在生产路径生效 |
| 当前/目标 | ① PASS（结构上不可达）；②③④ 当前 FAIL-open，Phase 3 回归门 |
| 证据等级 | TEST_VERIFIED（含 expected-failure 探针） |

### T3-I — 并发 claim-retry-recovery 无跨租户认领（负向，吸收 W2 T3-NEG-007/008 + P1 deployment_id）

| 项 | 设计 |
|---|---|
| 前置条件 | 两租户 Agno run 并发（各自 claim/recovery job）；W2-006 已证 deployment_id 非租户范围 |
| 执行步骤 | ① alpha worker 以 `deployment_id=beta_worker_id` 调 `claim_job`（探针）；② alpha 构造引用 beta run_id/session_id 的 recovery job 并 enqueue+claim（探针）；③ 正常并发下两租户各自 claim/retry/recovery 全程 |
| 预期 DB 状态 | 目标：①② 拒绝/不可见（deployment_id 租户编码后）；③ 两 run job 生命周期互不交叉，`claim_job` 返回各自 job |
| 预期事件序列 | `queue_job_claimed` 的 (run_id, tenant_id, worker_id) 三元组一致 |
| 预期效果数量 | 2 |
| 失败判定 | **当前**：① 认领成功 / ② job 被接受并认领（记录 CURRENT_FAIL_OPEN）；③ 中任一 worker 认领对方 job 或恢复到对方 session |
| 当前/目标 | 当前 FAIL-open（探针）；目标：deployment_id 租户范围 + claim 租户过滤后 PASS |
| 证据等级 | 当前 CODE+RUNTIME（探针）→ 目标 TEST_VERIFIED |

### T3-J — 缺 Principal Fail Closed（负向，吸收 W3 N3 + W1 NT-4/T3-W1-002）

| 项 | 设计 |
|---|---|
| 前置条件 | 直接调用 EffectService（服务级单测层，非完整 run） |
| 执行步骤 | ① principal 无 tenant_id / 空 tenant → `execute_effect`/`lookup`/`reconcile`；② cfg 缺 tenant 的完整 run（运行时层） |
| 预期 DB 状态 | **当前服务层已 fail-closed**（`_tenant_of` 抛 `EffectProtocolError`，无行写入——PASS）；**运行时层当前 fail-open**（`"unknown"` 身份继续执行，W1-002）→ 目标：worker 启动即失败，无任何行 |
| 预期事件序列 | 目标：无效果事件；仅 worker_error |
| 预期效果数量 | 0 |
| 失败判定 | 服务层：任何缺租户调用产生行（当前不可能，回归门）；运行时层：`"unknown"` 行出现（当前会，探针记录） |
| 当前/目标 | 服务层 PASS；运行时层 FAIL-open → 回归门 |
| 证据等级 | 服务层 TEST_VERIFIED；运行时层 CODE_VERIFIED + 探针 |

**矩阵覆盖数：10 场景 × 2 候选 = 20 个场景实例；映射负向契约 19 项（W1 NT×7、W2 NEG×8、W3 N×4）。**

---

## B. 并发测试设计

### B.0 四层并发模型（必须分层归因，禁止混测）

| 层 | 并发源 | 竞态目标 | 观测点 |
|---|---|---|---|
| L1 应用层（Harness） | controller 线程池 / batch runner 同时派发多租户 run | run 配置串写、tenant 错配、evidence 目录互写 | 每 run `manifest.json` + `t1_events` 的 (run_id, tenant) 配对 |
| L2 Runtime 层 | 两 run 的框架并发写（PostgresSaver put / Agno session upsert + job enqueue/claim） | checkpoint/session 行交错、job 被对方认领 | 行级归属 + claim 三元组 |
| L3 Worker 层 | 多 OS 进程同时存活、杀/重启交错 | 恢复读到对方状态、marker 误绑 | crash_markers × (run_id, operation_id) |
| L4 DB 层 | 同 key 跨租户 INSERT 竞态、claim SQL 竞态 | 约束失效、重复效果 | UNIQUE 约束 + journal 计数（W3 rollback-tx 证明的运行时复验） |

### B.1 交错控制原语

- `threading.Barrier(K)`：K 个租户 worker 同时进入 effect tool（L1→L3 对齐）；效果工具入口设置 barrier 等待点，保证 claim 竞态真实发生。
- `threading.Event`：暂停门（见 B.2 注入点）；controller 侧放行，制造确定性的前/中/后交错。
- 时钟对齐辅助：注入 hook 内 `time.sleep(0.05~0.2)` 抖动，扩大 L2/L4 竞态窗口；抖动种子入 manifest（可复现）。
- 禁止用 sleep 做唯一同步：所有关键断言点必须有 Barrier/Event 或 DB 轮询确定性。

### B.2 注入点矩阵（tool 前中后 × 异常 × 重启）

| 注入点 | 触发方式 | 考察的并发不变量 |
|---|---|---|
| tool 前（claim 后执行前） | crash hook `after_claim` 或 Event 暂停 | claim 竞态：同 key 跨租户 claim 互不可见；PENDING 行归属正确租户 |
| tool 中（执行器写 journal 后、terminal 前） | `after_execute` hook + Event | journal 行 (tenant, epoch) 绑定；被杀后 steal 只落在同租户 |
| tool 后（terminal 提交后、返回前） | `after_terminal_commit` hook（T2 窗口） | marker/effect 绑定 + 跨租户恢复隔离（T3-G 并发版） |
| 异常注入 | executor 抛 `EffectRejectedSignal`/任意异常（一租户注入） | 一租户失败不影响另一租户 COMMITTED；UNKNOWN 只在本租户 |
| 重启注入 | kill -9 Worker1 → Worker2（两租户交错进行） | recovery job/session 各自归属（与 T3-I 负向探针并行） |

### B.3 标准并发测试模式（每候选各一套）

**P1 跨租户同 booking 并发（最小并发核）**
- K=2 租户 × 1 worker，Barrier 对齐 tool 入口，同 booking_id。
- 终态断言：effect=2、journal=2、无跨租户 replay；四层各一条不变量断言。

**P2 K 租户 × M worker 满并发**
- K∈{2,4}，每租户 M=2 worker（同租户内 worker 并发 claim 同一 key——重放语义），加一租户注入 after_execute 崩溃。
- 终态断言：每租户效果=1；崩溃租户走 claim-steal（同租户）→ COMMITTED；跨租户认领=0（当前探针：T3-NEG-007 记录）。

**P3 崩溃-重启交错**
- 租户 A 在 tool 中注入崩溃（after_execute），租户 B 正常完成；随后 A 重启恢复，B 已完成。
- 终态断言：A 恢复后效果=1 且 result 来自 A 自己的 claim；B 全程不受 A 崩溃影响（事件无交错归属）。

**P4 L4 纯 DB 竞态复验**
- 双连接同 key 跨租户 + 同 key 同租户双连接，直接 SQL 层竞态（参照 W3 rollback-tx 证明与 Phase2 D4 测试模式）。
- 终态断言：UNIQUE 约束行为与 §A/T3-D 一致；失败方收到冲突或 replay（同租户）。

### B.4 DB 终态检查（所有并发模式收敛后的统一断言集）

复用并扩展 `t2_evidence`（W4 已交付，零重实现）：
1. `verify_db_consistency(run_id)` × 每 run：6 表绑定链 + 跨 run key 共享 = 0；
2. `audit_checklist(run_id, evidence_dir)` × 每 run：12 项全 PASS；
3. 新增租户级聚合查询：`GROUP BY tenant_id` 后每租户效果计数 = 场景预期；
4. SHA256：对每 run evidence 目录生成 manifest 并立即 verify（防并发写坏证据）。

### B.5 候选分离
- DeepAgents 与 Agno **不共池**：并发组按候选分池（框架层锁/连接行为不同）；每池独立 Barrier/Event；L2 层断言按框架原生存储分别表述（checkpoint 行 vs agno_runs/session）。

---

## C. 独立证据要求（任务书 §7.C）

每个场景实例固化以下证据（全部落盘 + SHA256 清单，审查者不需信任 controller 结论）：

| # | 证据 | 采集方式 | 绑定断言 |
|---|---|---|---|
| E1 | Principal fingerprint | worker cfg + `effective_principal` 快照写入 `t1_events`（worker_started metadata） | 每 run fingerprint 唯一；跨 attempt 不可变（NT-5） |
| E2 | thread_id / session_id | manifest + DB 行（checkpoints/agno_runs） | 与 run_id 派生一致；两租户无碰撞（T3-B） |
| E3 | Tool 实际使用的 Principal | effect payload 的 tenant_id（ledger 行 payload_hash 反算）+ 服务审计 | payload tenant == E1；模型参数无法污染（T3-H①） |
| E4 | Runtime State | `graph.get_state` / `read_agno_session_progress` 全量 JSON（before-crash / after-recovery 双份） | state 内容归属本租户（T3-A）；无跨租户字段 |
| E5 | Ledger 行 | effect_ledger 行全字段 | tenant/action/payload_hash/operation_id 绑定链 |
| E6 | Audit 事件 | audit_events 全量导出（run_id 过滤） | effect_created/committed/replayed 三段 effect_id 一致 |
| E7 | DB 查询记录 | 每条审查查询以 SQL 文本+参数+结果快照存档（复用 `t2_evidence` 的 checks 结构） | 审查可重放 |
| E8 | SHA256 | `generate_evidence_manifest` + `verify_evidence_manifest`（已交付） | 证据未被运行后篡改 |
| E9 | 事件序列 | events.jsonl 全量 | 顺序 + 归属（跨 run 无交错写入） |
| E10 | Worker 日志 + exit code | worker_1/2.log + result.json | kill 证据（exit≠0）与异常注入路径 |

审查者独立性规则：E1-E10 必须能仅凭证据目录 + 只读 DB 访问重放判定，不允许引用 controller 内存状态；`audit_checklist` 的 12 项即审查清单的自动化执行。

---

## D. 结果判定定义

| 判定 | 定义 | 使用场景 |
|---|---|---|
| **PASS** | 全部场景断言成立 + 独立证据完整（E1-E10）+ `audit_checklist` 12/12 + `verify_db_consistency` pass | 正向场景（A/B/C/D/G）与修复后的负向场景 |
| **FAIL** | 任一场景断言不成立，且该场景预期为目标行为（如跨租户拒绝失败、效果计数错误、绑定链断裂） | 修复回归门；同 key 被合并、跨租户 replay 泄漏等 |
| **INVALID** | 实验本身不可采信：dirty tree、版本溯源缺失、基础设施失败、worker 未到达注入点（marker 缺失且 kill 未验证）、证据链破损（清单校验失败）——**INVALID 不计入 PASS/FAIL 统计** | 环境/脚手架问题（对应 `classify_failure` 的 INFRASTRUCTURE_FAILURE/EXPERIMENT_INVALID） |
| **NOT_TESTED** | 场景在当前实现下结构上不可执行（如 tenant-scoped adapter 未落地导致 E 的目标行为无法构造），或探针模式仅记录 fail-open——**必须标注 CURRENT_FAIL_OPEN 且不计为 FAIL** | T3-E/F②③/I①②/J 运行时层的当前探针 |
| （附）**CURRENT_FAIL_OPEN** | 探针执行成功（跨租户访问成功），如实证明 W1/W2/W3 发现——这是 PASS 语义的补充记录，不是隔离证明 | fail-open 探针的专用标注 |

判定优先级：INVALID > NOT_TESTED > FAIL > PASS（一个场景实例只能有一个最终判定；探针记录写入附属字段）。

---

## E. Formal Experiment 执行方案（T2 40-run 模式扩展）

### E.1 场景到正式实验的映射

| 正式批次 | 场景 | 规模 | 说明 |
|---|---|---|---|
| F1 正向矩阵 | T3-A/B/C/D/G | 2 候选 × 2 租户 × 5 run = **20 run** | 每候选每租户 5 个完整 B+C 实例；P1/P3 并发模式内嵌于 G |
| F2 同 key 并发 | T3-D + P2 | 2 候选 × 4 组 = **8 run** | K=2 租户 × M=2 worker |
| F3 探针负向 | T3-E/F/I/J 探针 | 每候选 1 轮 = **2 轮** | 产出 CURRENT_FAIL_OPEN 记录（不进 PASS 统计） |
| 合计 | | **30 run** | 全部完成后才进入 T3 正式验收评审 |

### E.2 版本溯源与执行纪律（沿用 T2 冻结协议）
1. 实现先行提交（Phase A），`_require_clean_tree()` 拒绝 dirty——formal run 必须绑定单一 SHA；
2. manifest 必含：source_git_commit、source_git_dirty、dependency_lock_hash、database_version、payload_hash_algorithm、**新增 tenant 矩阵维度（tenant_id、booking_id、并发模式、注入点、抖动种子）**；
3. 证据目录：`reports/t3/formal/<candidate>/<scenario>/<run_id>/`，与 T2 布局一致；每 run 通过 `t2_evidence` 生成清单并独立校验；
4. 失败 run 不得删除：以 `classify_failure` 归档分类，聚合报告区分 PASS/FAIL/INVALID/NOT_TESTED/CURRENT_FAIL_OPEN 五态计数；
5. 版本升级后旧批次整体作废（沿用 T2 invalidated-batch 纪律）。

### E.3 验收门（建议）
- F1 全 PASS 且 F2 全 PASS；
- F3 探针产出完整 CURRENT_FAIL_OPEN 记录（作为 Phase 3 修复范围的最终权威清单）；
- 每候选至少 1 个 run 的 E1-E10 证据被独立审查者（主控或第二 agent）重放成功。

---

## 附：建议测试文件结构（Phase 3 实施，不属本设计）

```
tests/t3/
  conftest.py                  # 双租户 fixture、barrier/event 原语、DB 清理
  test_t3_a_state_isolation.py # T3-A（两候选）
  test_t3_b_namespace.py       # T3-B + W1 NT-7
  test_t3_c_principal.py       # T3-C + W1 NT-1/NT-2/NT-5
  test_t3_d_same_key.py        # T3-D + P1/P4 并发模式
  test_t3_e_framework_probe.py # T3-E 探针（T3-NEG-001/002/004/005/006）
  test_t3_f_effect_probe.py    # T3-F（W3 N1/N2 + ②③ 探针）
  test_t3_g_recovery.py        # T3-G 并发恢复（P3 模式）
  test_t3_h_tamper.py          # T3-H + W1 NT-2/3/4/6 探针
  test_t3_i_claim_probe.py     # T3-I（T3-NEG-007/008 探针 + P2 模式）
  test_t3_j_fail_closed.py     # T3-J（服务层 PASS + 运行时探针）
src/atlas_eval/t3_evidence.py  # 租户矩阵聚合断言（复用 t2_evidence 原语）
```

文件所有权提示：t3_evidence.py 归 W4（t2_evidence 的扩展）；运行时负向探针需要的 hook 变体归窗口 2/3 按 §7 所有权实施。

—— 设计稿结束。等待主控评审；未实施任何测试代码。
