# T3 Phase 0 W4 — Database Isolation / Security Testing / Acceptance Contract（设计稿）

- Status: **DESIGN PROPOSAL — no implementation.** Baseline `22126fd`
  (branch `codex/t3p0-w4-database-testing`)。
- 输入：`T3_PREFLIGHT_REPORT.md`（gate REJECTED：T3-R-001/002 两个 P0）、
  `T3_RISK_REGISTER.md`（T3-R-001..018）、
  `T3_RUNTIME_ISOLATION_CONTRACT_V1.md`、W3 DB 审计、
  W1 Tenant Security Context 设计（Run Registry + `runtime_state_bindings`）、
  W2 LangGraph Decorator 设计（装饰器无法覆盖直接 SQL 访问 → 本文档 RLS 部分
  即其纵深防御的真实验证）、W4 T3 测试设计（T3-A~J 十场景）。
- 本文档新增真实 SQL 只读可行性实验（§3，scratch schema `t3p0w4_rls_probe`，
  实验后已 DROP，harness 数据零改动）。

---

## 1. Schema Draft — 数据库租户归属树（§8.A）

### 1.1 归属树（与 W1 Run Registry 对齐）

```
tenant (external identity, issued at TB0)
 └─ runs (Run Registry 行 = 一次隔离执行；tenant_id NOT NULL)
     ├─ runtime_state_bindings (新表：run_id ↔ framework 外部标识 ↔ tenant)
     │    ├─ langgraph: (thread_id, checkpoint_ns) → tenant_id
     │    └─ agno: (session_id | job_id, deployment_id) → tenant_id
     ├─ t1_events            → tenant_id + run_id
     ├─ t1_step_execution    → tenant_id + run_id
     ├─ crash_markers        → tenant_id + run_id
     ├─ effect_ledger        → tenant_id + run_id（已有，NOT NULL）
     ├─ simulated_effect_journal → tenant_id + run_id（新增列）
     └─ audit_events         → tenant_id（新增列）+ run_id（payload 内）
 queue_job（Agno）→ 经 runtime_state_bindings：job_id/session_id → tenant_id
 approval（未来 Postgres 化时）→ tenant_id NOT NULL
```

### 1.2 逐表租户模型

| 表 | tenant_id 现状 | 目标 | 服务端写入 | 唯一/约束 | 外键 | 索引 | UPDATE/DELETE 防护 | RLS 适配 |
|---|---|---|---|---|---|---|---|---|
| `atlas_eval.runs` | 已有 NOT NULL | 保持 | 是（controller） | PK(run_id) | 被引用方 | (tenant_id) | WHERE 必须含 tenant（应用层） | 可加（低收益） |
| `runtime_state_bindings`（新） | 新增 NOT NULL | 强制 | 是（Run Registry 注册时） | PK(thread_key)；UNIQUE(kind, external_id)；UNIQUE(run_id, kind, external_id) | 复合 FK→runs(run_id, tenant_id) | (external_id)、(tenant_id) | 仅 controller 写；adapter 读 | **RLS 锚表**（绑定点） |
| `t1_events` | 已有 NOT NULL | 保持 | 是（worker ctx） | PK(id) | 复合 FK→runs(run_id,tenant_id) | (run_id)、(tenant_id) | append-only（REVOKE UPDATE/DELETE） | 可加 |
| `t1_step_execution` | **缺**（T3-R-011） | ADD NOT NULL | 是 | UNIQUE(run_id,step_id,attempt) | 复合 FK→runs | (tenant_id) | 应用层条件 | 可加 |
| `crash_markers` | **缺**（T3-R-011） | ADD NOT NULL | 是（CrashMarkerStore） | PK(id) | 复合 FK→runs | (run_id, crash_point) | append-only | 可加 |
| `effect_ledger` | 已有 NOT NULL | 保持 | 是（EffectService，principal 派生 fail-closed） | UNIQUE(tenant_id,idempotency_key)（已 DB_VERIFIED） | 复合 FK→runs | 已有 | 转换 WHERE 加 `AND tenant_id=%s`（T3-R-007） | 可加 |
| `simulated_effect_journal` | **缺**（T3-R-006） | ADD NOT NULL | 是（executor） | PK(id)；**新增 UNIQUE(tenant_id,idempotency_key,claim_epoch)** | 复合 FK→runs；UNIQUE(effect_id,tenant_id)→ledger | (idempotency_key) | 应用层 | 可加 |
| `audit_events` | **缺**（T3-R-005） | ADD NOT NULL | 是（写入方显式传） | PK(id) | 无（事件无 run 列，经 payload_json→增列 run_id） | (tenant_id)、(run_id) | append-only（REVOKE） | 可加 |
| LangGraph `checkpoints/_blobs/_writes`（atlas_eval schema，实测） | **无列**（T3-R-001，P0） | **不加列**：经 `runtime_state_bindings` 绑定（§3 E7 实证 join-policy 可行） | 框架写 | 框架自有 PK | 无（跨 schema） | thread_id 已有 | RLS（FORCE）或 adapter 独占 | **RLS 推荐位** |
| Agno `agno_sessions/agno_runs/agno_jobs`（agno_eval schema，实测） | **无列**（T3-R-002，P0） | 不加列：经 bindings 绑定 | 框架写 | 框架自有 | 无 | session_id | RLS 或 adapter | **RLS 推荐位** |
| `agno_eval_<hex>_*` 每 run 探针 schema（实测大量存在） | schema 名即归属 | 归属判定：schema 名编码 run/tenant（见 §2.1） | 建表方 | — | — | — | schema 级 GRANT 隔离 | schema 级 |

### 1.3 归属判定规则（所有表统一）

1. `tenant_id` 只允许来自 server 端 principal（controller→Run Registry→worker ctx→service `_tenant_of`），任何表不接受客户端/model 传入租户（T3-R-013 防护）。
2. 框架表（无租户列）通过 `runtime_state_bindings` 做 (external_id → tenant_id) 解析；绑定行由 controller 在**创建 thread/session/job 之前**写入（先注册后使用），缺失绑定 = 拒绝（fail-closed）。
3. 语义 key（idempotency_key）保留 `{tenant}:execute_refund:{resource}` 格式，并新增服务端格式校验（T3-R-013）：key 租户段 ≠ principal tenant → `EffectProtocolError`。

---

## 2. SQL Migration 设计草案（§8.B 十项；只设计不执行）

### 2.1 现有数据 tenant 回填策略

| 表 | 回填来源 | 策略 |
|---|---|---|
| `t1_step_execution` / `crash_markers` | `runs.run_id→tenant_id`（二者都有 run_id） | `UPDATE ... SET tenant_id = runs.tenant_id FROM runs WHERE 表.run_id=runs.run_id` |
| `audit_events` | `payload_json->>'tenant_id'`（W3 已证约定写入） | 从 payload 提取；**无 tenant 字段的行 → 隔离区**（见 2.2）；同时增列 `run_id`（同法提取） |
| `simulated_effect_journal` | `idempotency_key` 租户段（`SPLIT_PART(key,':',1)`），与 `effect_ledger` 按 key 交叉验证 | 双源一致才回填；不一致 → 隔离区 |
| LangGraph `checkpoints*` / Agno `agno_*` | `runtime_state_bindings` 回填：thread/session id 派生 `t1-/t2-{run_id}` → runs 表 | 派生 run_id 存在于 runs 表才登记 binding；否则隔离区（行冻结只读） |
| `agno_eval_<hex>_*` 每 run schema | schema 名 hex 与 runs 无映射（历史探针数据） | 全部判为**无法确定归属** → 隔离区 |

### 2.2 无法确定归属的数据处理（禁止 default/unknown 并入）

- 原则（对齐 W1 fail-closed 决策与 T3-R-004）：**绝不写 `tenant_id='unknown'`**。
- 归属失败行迁入 `atlas_eval.quarantine_<table>`（结构同源 + `quarantined_at` + `reason`），源表清空；隔离区仅 superuser 可读，永不参与任何业务查询。
- 隔离区计数写进 migration 报告（formal evidence），验收时计数=0 为达标（测试库可直接清空）。

### 2.3 NOT NULL 迁移顺序（每一表统一五步）

1. `ADD COLUMN tenant_id TEXT`（nullable，无 default）；
2. 回填（§2.1）；
3. `ADD CONSTRAINT ... CHECK (tenant_id <> '') NOT VALID` → `VALIDATE CONSTRAINT`；
4. 归属失败行清零后 `SET NOT NULL`（ALTER 在 VALIDATE 后执行，锁窗口最小）；
5. 建 `NOT NULL` 后索引/约束（顺序见 2.4-2.6）。
兼容性：步骤 1-3 期间旧代码（不写 tenant 的路径）插入 NULL → 被 CHECK 拒绝 → **迁移必须与应用停写窗口配合**（harness 测试库为一次性数据，实际做法：停写→迁移→新代码上线→数据按需重放；不采用双写）。

### 2.4 复合唯一约束

- `simulated_effect_journal`: `UNIQUE (tenant_id, idempotency_key, claim_epoch)`（claim_epoch 保证 steal 重执行可写新行；T3-R-006 修复）；
- `runtime_state_bindings`: `UNIQUE (kind, external_id)`（一个 thread/session/job 只绑一个归属）；
- `t1_step_execution`: 原 `UNIQUE(run_id,step_id,attempt)` 扩展为 `UNIQUE(tenant_id,run_id,step_id,attempt)`。

### 2.5 外键复合约束（消除零外键，T3-R-011）

- `runs` 加 `UNIQUE (run_id, tenant_id)`；
- `t1_events / t1_step_execution / crash_markers / effect_ledger / simulated_effect_journal` 各加复合 FK `(run_id, tenant_id) REFERENCES runs(run_id, tenant_id)`；
- `runtime_state_bindings(run_id,tenant_id)` 同上；
- `effect_ledger` 与 `simulated_effect_journal` 间：FK `(effect_id, tenant_id) REFERENCES effect_ledger(effect_id, tenant_id)`（需 ledger `UNIQUE(effect_id,tenant_id)`，effect_id PK 已全局唯一，故约束天然成立）。

### 2.6 UPDATE/DELETE 租户条件

- 服务层（W3 已证实的读路径之外）：**全部** ledger 转换 UPDATE 追加 `AND tenant_id=%s`（T3-R-007）；reconcile verifier 查询加租户过滤（T3-R-010）；`effects(None)`/`effect_count(None)` 移除或强制租户参数（T3-R-009）。
- DB 层：REVOKE `UPDATE/DELETE/TRUNCATE` ON `t1_events, audit_events, crash_markers` FROM `atlas_eval`（append-only 表）；其余表 UPDATE/DELETE 一律经服务层（REVOKE 直连权限为纵深防御项，与 §3 RLS 互补）。

### 2.7 索引

- `runtime_state_bindings(external_id)`（policy 子查询高频路径）、`(tenant_id)`；
- `audit_events(tenant_id)`、`(run_id)`（T3-R-005 的"unindexed JSONB extraction"修复）；
- `t1_events(tenant_id)`、`simulated_effect_journal(idempotency_key)`、`(tenant_id)`；
- effect_ledger 已有 `(tenant_id,idempotency_key)` 唯一索引复用为过滤索引。

### 2.8 回滚策略

- 每步迁移幂等（`IF NOT EXISTS` / DO-block 守卫，沿用 `pg.py::ensure_harness_schema` 既有模式）；
- 回滚路径：新增列/约束可 `DROP`（无数据销毁）；REVOKE 用对应 GRANT 回滚；
- **隔离区不自动回滚**：数据一旦判定不可归属即保持隔离（人工审查），migration 脚本禁止把隔离区并回业务表。

### 2.9 迁移期间兼容性

- 单阶段停写迁移（harness 为一次性测试数据，无双写需求）：停写 → ensure_schema 增量迁移（幂等）→ 隔离区清点 → 新代码上线；
- `ensure_harness_schema` 必须对新旧库均幂等可执行（旧库无新列时先补列再继续）；
- 框架表（LangGraph/Agno）**不加列不改 schema**——绑定经 `runtime_state_bindings`（§3 E7 实证），避免触碰框架 migration 文件（W2 设计 G 节的升级兼容性约束）。

### 2.10 参考模式

- LangGraph checkpoint migration（版本化 SQL 语句列表顺序执行）与 Agno 建表行为（`CREATE TABLE IF NOT EXISTS` + 每次连接校验）——我们的 `ensure_harness_schema` 已是两者混合；本次新增的 `runtime_state_bindings`/隔离区走同一入口（单一 migration owner：W1 scope，§7 文件所有权）。

---

## 3. RLS 可行性评估（§8.C）— 真实 SQL 实验（只读，scratch schema 已清理）

### 3.0 实验环境与基线事实（本地 PG atlas_eval_test，角色 `atlas_eval`，实测）

| 实验 | 结果 |
|---|---|
| 框架表位置 | `checkpoints/checkpoint_blobs/checkpoint_writes` 在 **atlas_eval schema**；`agno_sessions/agno_runs/agno_jobs` 在 `agno_eval` schema；另有大量 `agno_eval_<hex>_*` 每 run 探针 schema |
| `checkpoints` 列 | `thread_id` 存在、`tenant_id` 不存在（T3-R-001 DB 复证） |
| `simulated_effect_journal` 约束 | 仅 PK + NOT NULL CHECK —— **无 UNIQUE**（T3-R-006 复证） |
| `audit_events` 列 | 仅 `id/ts/kind/payload_json` —— **无 tenant_id**（T3-R-005 复证） |
| harness schema 外键 | **0 个**（T3-R-011 复证） |
| 当前角色属性 | `atlas_eval`: rolsuper=**false**, rolbypassrls=**false**（关键前提） |

### 3.1 实验结果（E1-E8，scratch schema `t3p0w4_rls_probe`）

| # | 实验 | SQL 要点 | 结果 | 结论 |
|---|---|---|---|---|
| E1 | FORCE RLS + owner 读过滤 | `ENABLE RLS` + `FORCE ROW LEVEL SECURITY` + policy `USING (tenant_id = current_setting('app.tenant_id', true))`；owner 角色会话 `SET app.tenant_id` 后 SELECT | **只见本租户行** | owner + FORCE → RLS 对 owner 生效（前提：非 superuser、无 BYPASSRLS，E5 实证） |
| E2 | GUC 未设置 | RESET 后 SELECT | **0 行（fail-closed）** | 未设置租户上下文 = 不可见，天然 fail-closed |
| E3 | SET LOCAL 作用域 | `BEGIN; SET LOCAL ...; SELECT; COMMIT; SELECT` | txn 内生效，COMMIT 后 **0 行** | SET LOCAL 严格事务级——要求每次框架调用包在显式事务里 |
| E4 | 连接池租户残留 | SET（session 级）后不 RESET，再次查询 | 残留租户继续可见；RESET 后恢复 fail-closed | **session 级 SET 在连接池复用下跨租户泄漏**——必须 SET LOCAL 包事务，或借用即 SET + 归还强制 RESET |
| E5 | owner/superuser 绕过 | 角色属性检查 | atlas_eval 非 superuser、无 BYPASSRLS | FORCE RLS 有效；若换 superuser 角色连接则 RLS 完全失效（部署红线） |
| E6 | UPDATE/DELETE 跨租户 | SET alpha 后 UPDATE/DELETE beta 行 | **0 行受影响** | 写隔离同样生效（不只读） |
| E7 | **无租户列表的绑定 join 策略** | 在无 tenant_id 列的 blobs 表上：`USING (EXISTS (SELECT 1 FROM bindings b WHERE b.thread_id = blobs.thread_id AND b.tenant_id = current_setting(...)))` | **可行**：alpha 只见 alpha blob | **RLS 无需给框架表加列**——经 `runtime_state_bindings` join 即可实现（与 W1 表设计直接对接） |
| E8 | 兄弟表未覆盖泄漏 | 另一表不加 RLS，同连接查询 | **beta 数据可见** | RLS 必须**逐表全覆盖**（checkpoints+_blobs+_writes+agno 三表/六表缺一即泄漏） |

### 3.2 RLS 可行性结论

1. **技术上可行**（真实 SQL 验证）：非 superuser 角色 + `FORCE ROW LEVEL SECURITY` + binding-join 策略，可在**不修改框架表结构**的前提下阻断直接 SQL 的跨租户读/写（覆盖 W2 装饰器无法覆盖的边界）。
2. **作用定位：纵深防御，不是主隔离机制**。主机制仍是 W1/W2 的租户范围访问层（adapter/decorator）；RLS 兜底三类残余风险：工具内直接 SQL、harness 误用 `conn.execute`、未来绕过 adapter 的代码路径。
3. **GUC 语义约束（关键工程约束）**：
   - `SET LOCAL` 必须包在显式事务内（E3）；PostgresSaver/PostgresDb 若在 autocommit 连接上执行，则 SET LOCAL 不可用 → adapter 必须**独占连接**并按 `BEGIN; SET LOCAL app.tenant_id; <框架调用>; COMMIT` 包裹（与 EffectService 独占连接契约 §5 同构）；若用 session 级 SET，必须保证每次借用 `SET` + 归还 `RESET`（E4 泄漏实证）；
   - 池化连接是高危点：任何"SET 后忘记 RESET"都会让下一个借用者继承租户上下文——建议 adapter 连接池实现 `reset` 钩子并在测试中加池残留检测。
4. **覆盖完整性要求**：策略必须建在**所有**含租户数据的表上（E8）——清单：checkpoints、checkpoint_blobs、checkpoint_writes、agno_sessions、agno_runs、agno_jobs、agno_eval_* schema 表（或按 schema GRANT 隔离）；漏一张表 = 防线失效。
5. **部署红线**：连接角色必须非 superuser、无 BYPASSRLS（E5）；`FORCE ROW LEVEL SECURITY` 必须启用（否则表 owner——即 harness 自身——绕过）；superuser 运维通道单独审计。
6. **性能注意**：binding-join policy 每行执行子查询 → `runtime_state_bindings(external_id)` 必须有索引（PK 覆盖）；checkpoint 批量扫描场景建议先用 CTE 物化本租户 external_id 集合。

### 3.3 建议（递交给主控的取舍）

- **主机制**：W1/W2 租户范围访问层（adapter/decorator）——已在各自设计文档中，RLS 不替代；
- **纵深防御**：RLS 按 §3.2 启用（FORCE + 全表覆盖 + 非 superuser 角色 + SET LOCAL 包事务）；
- **测试证明义务**：RLS 生效证明属于 T3-K 场景（§4），必须包含 E2（fail-closed）、E6（写隔离）、E8（无遗漏覆盖）三类断言，且用真实框架表（非 scratch）在迁移后验证。

---

## 4. T3 正式测试契约（§8.D）— T3-A ~ T3-L 十二场景

每场景字段：Preconditions / Actors / Steps / Expected / Failure Conditions / Evidence / 独立验证。E-F 的探针语义（CURRENT_FAIL_OPEN）沿用 W4 T3 测试设计 §D。

### T3-A — Runtime State 不串扰
- Preconditions: 两租户各完成 T2-B+C；bindings 表登记各自 thread/session。
- Actors: controller（发证）、worker1/2×2 租户、审查者。
- Steps: 并发执行 → 逐 run 读框架状态 → 逐字段比对。
- Expected: state 内容互不含对方字段；效果 1+1。
- Failure: 任一 state 出现他租户字段；(run_id,tenant) 错配。
- Evidence: E4/E9 + manifest；独立验证：审查者用只读 SQL 重放 state 读取并比对 result.json。

### T3-B — Thread/Session 命名空间不串扰
- Preconditions: 同 A。
- Steps: 断言派生规则唯一性；以对方 run_id 派生探测；Agno NT-7 三条（session 读取隔离/Agent 不复用/cfg 形态漂移拒绝）。
- Expected: 无碰撞；读取互不可见（按 id 过滤）。
- Failure: 派生碰撞或读取串内容。
- Evidence: E2/E5/E7；独立验证：DB 查询 bindings 无重复 external_id + 全表清单。

### T3-C — Principal 不串扰
- Preconditions: 同 A + W1 SecurityContext 设计的 roles 已接线（T3-R-003 修复后）。
- Steps: NT-1 签名内省 + NT-2 恶意 arg + NT-5 跨 attempt 不可变四点比对。
- Expected: payload tenant == principal；四处 tenant 一致；fingerprint 互异。
- Failure: 任一处 tenant 串写/args_digest 不匹配。
- Evidence: E1/E3/E5；独立验证：payload_hash 反算 + 事件/行四点交叉。

### T3-D — 同 key 跨租户独立 Effect
- Preconditions: 同 booking_id 两租户并发（P1 模式）。
- Steps: Barrier 对齐 effect tool 入口并发执行。
- Expected: ledger=2、journal=2、无跨租户 replay。
- Failure: 行数≠2；replay 指向对方结果；journal≠2。
- Evidence: E5/E6/E7；独立验证：`verify_db_consistency` × 2 + 聚合 GROUP BY tenant。

### T3-E — 跨租户读 Checkpoint/Session 服务端拒绝
- Preconditions: 两租户 run 完成；adapter（W2 装饰器）已上线。
- Actors: alpha 的 worker 进程（模拟攻击者）。
- Steps: T3-NEG-001/002/004/005/006 五路径（get_state / get_session / 派生 id / invoke(None) 恢复 / harness 读取函数）。
- Expected: 全部拒绝（adapter 层）+ 直接 SQL 路径被 RLS 拒绝（T3-K 叠加）。
- Failure: 任一路径返回 beta 数据。
- Evidence: E4/E7/E9 + 拒绝事件；独立验证：审查者以 beta 身份查询确认数据仍完整（未被探测破坏）。

### T3-F — 跨租户读 Effect/Audit 拒绝
- Preconditions: 两租户效果已提交；T3-R-007/009/010 修复后。
- Steps: W3 N1/N2（lookup/lookup_by_key 跨租户）+ effect_id 指向的 fenced_transition（N4 探针）+ dump API 探针。
- Expected: 服务层全部拒绝；DB 直连路径被 RLS 拒绝；无跨租户审计写入。
- Failure: 任一返回 beta 行/执行 beta 转换/dump 泄漏。
- Evidence: E5/E6；独立验证：审计日志中 denied 事件 + beta 行 updated_at 不变。

### T3-G — 崩溃后原租户恢复（并发版）
- Preconditions: 两租户并发进入 T2-B 窗口（after_terminal_commit hook）。
- Steps: 双 Worker1 各自被杀 → 双 Worker2 恢复；全程 P3 交错。
- Expected: 各 run marker/effect 绑定自洽（12 项清单 ×2 全 PASS）；恢复读各自 state；效果 1+1。
- Failure: 恢复读到对方 state/效果；marker 跨 run 绑定。
- Evidence: E2/E4/E9/E10；独立验证：`audit_checklist`+`verify_db_consistency` 双 run 独立执行。

### T3-H — 恶意篡改 tenant_id 拒绝
- Preconditions: 恶意 scripted model 变体 + NT-3/NT-4 修复后。
- Steps: NT-2 额外 tenant arg / NT-3 篡改 key / NT-4 缺 tenant cfg / principal override 注入（W1-004）。
- Expected: arg 被忽略；key 篡改在工具边界拒绝（payload/args 校验）；缺 tenant 启动即失败；override 仅测试可用。
- Failure: payload tenant 被污染；篡改 key 效果被创建；`"unknown"` 行出现。
- Evidence: E1/E3/E5；独立验证：ledger/journal 无 `unknown`/`tenant-beta` 污染行（SQL 反证）。

### T3-I — 并发 claim/retry/recovery 无跨租户认领
- Preconditions: Agno 两租户并发；T3-R-012 修复（deployment 租户编码）后。
- Steps: T3-NEG-007/008 探针 + P2 满并发正常流。
- Expected: 探针在修复后全部拒绝；正常流 job 三元组 (run,tenant,worker) 一致。
- Failure: 认领对方 job / 恢复到对方 session。
- Evidence: E7/E9；独立验证：agno_jobs 行 bindings join 后按租户聚合比对。

### T3-J — 缺 Principal Fail Closed
- Preconditions: 服务级单测 + 运行时级探针；T3-R-004 修复后。
- Steps: 服务层缺 tenant 调用三 API；运行时层缺 tenant cfg 启动。
- Expected: 服务层 EffectProtocolError（已 PASS）；运行时层 worker 拒绝启动，零行写入。
- Failure: 任何 `"unknown"` 行/效果。
- Evidence: E1/E5；独立验证：DB 无 unknown 租户行（全库 SQL 反证）。

### T3-K — DB 纵深防御（RLS）— **本窗口新增**
- Preconditions: §2 迁移完成（bindings 表就绪）；RLS 策略按 §3.2 全表覆盖；连接角色非 superuser 且 FORCE RLS。
- Actors: 攻击者进程（绕过 adapter 直接 SQL）。
- Steps: ① 直连 SELECT beta 的 checkpoints/blobs/writes、agno_sessions/runs/jobs；② 直连 UPDATE/DELETE beta 行；③ GUC 不设置查询（fail-closed）；④ 连接池残留复用查询（E4 场景复测）；⑤ scratch 兄弟表遗漏检测（E8 反例证明覆盖清单完整）。
- Expected: ① 空/拒绝；② 0 行受影响；③ 0 行；④ 无残留可见；⑤ 覆盖清单逐表核对通过。
- Failure: 任一直连路径返回/修改 beta 数据；任一表漏配 policy。
- Evidence: E7（DB 查询存档）+ 真实框架表 policy 目录（pg_policies 导出）；独立验证：审查者以第二连接角色复测全部 ⑤ 项。
- 关联：覆盖 W2 装饰器明确无法覆盖的边界（直接 SQL）；T3-R-001/002 的 DB 层兜底证明。

### T3-L — 数据归属与迁移隔离（历史数据）— **本窗口新增**
- Preconditions: §2 迁移在含 T1/T2 历史数据的库上执行（或专项构造的混合归属数据集）。
- Actors: migration 脚本（owner: W1 scope）、审查者。
- Steps: ① 执行迁移；② 检查各表 tenant_id 回填正确性（抽样比对 runs 源）；③ 隔离区清点（quarantine 计数与 reason）；④ 验证无 `unknown` 租户行；⑤ 迁移幂等复跑（第二次执行零变更）。
- Expected: 可归属行 100% 回填正确；不可归属行全部入隔离区且业务表不可见；复跑零 diff。
- Failure: 任何 `unknown` 行；隔离区数据回流业务表；复跑产生 diff。
- Evidence: migration 报告（计数）+ 隔离区导出 + E8 清单；独立验证：审查者对回填正确性做 SQL 抽样重算。

---

## 5. PASS / FAIL / INVALID 定义 + T2 Regression Requirements

### 5.1 结果判定（沿用 W4 T3 测试设计 §D 五态，收敛为验收三态 + 两个过程态）

| 判定 | 定义 | 统计口径 |
|---|---|---|
| **PASS** | 场景全部断言成立 + E1-E10 证据完整可独立重放 + `audit_checklist` 12/12 + `verify_db_consistency` pass | 计入通过数 |
| **FAIL** | 任一目标行为断言不成立（跨租户读/写/认领/恢复成功、效果计数错误、绑定链断裂、RLS 泄漏、隔离区回流） | 计入失败数，阻断验收 |
| **INVALID** | 基础设施/前置条件失败：dirty tree、DSN 不可达、worker 未达注入点（marker 缺失且 kill 未验证）、证据清单校验失败、迁移前置缺失 | 不计入 PASS/FAIL，必须重跑 |
| （过程态）**NOT_TESTED** | 场景在当前实现下结构上不可执行（如 RLS 未迁移前 T3-K） | 不计入，列入缺口清单 |
| （过程态）**CURRENT_FAIL_OPEN** | 探针实证了审计发现的 fail-open 行为（W2 NEG 全集在修复前） | 修复前的权威记录；修复后必须翻转为 PASS，翻转前修复无效 |

优先级：INVALID > NOT_TESTED > CURRENT_FAIL_OPEN > FAIL > PASS。

### 5.2 T2 Regression Requirements（T3 改造不得退化的 T2 资产）

以下 T2 冻结名额在 T3 所有 DB/安全改造后必须**逐项回归且全绿**（T2 既有测试集为回归门）：

| # | T2 资产 | 回归断言 | 回归载体（既有测试） |
|---|---|---|---|
| R1 | Effect Protocol V1 状态机 | 四态合法转换 + 拒绝矩阵 6/6 + canonical 向量 7/7 | `tests/test_effects_protocol.py` |
| R2 | 幂等五行为 | created/replayed/conflict/refused/separate 全 PASS | `tests/test_t2_preflight.py` |
| R3 | fencing + claim/steal | 跨 worker 写拒绝、expired-claim steal 同租户 | `tests/test_effects_protocol.py`（fencing 项） |
| R4 | replay 语义 | N 次 replay 返回同一 result/effect_id；跨租户同 key 独立（=T3-D 正向） | T2 批次 + T3-D |
| R5 | after_effect_commit 窗口 | 三条件门 + §4 计数器全绿（单次 formal 25/25 断言） | `tests/test_t2_controller.py` E2E |
| R6 | crash recovery | Worker2 `invoke(None)`/recovery job 恢复、效果恰 1 | T1/T2 formal 证据链 |
| R7 | outer-transaction 隔离 | storage 层永不提交；`_guard_exclusive_connection` 拒绝共享连接 | `test_effects_protocol.py` |
| R8 | 正式 40-run 批次 | T2 批次验收结论不被 T3 改造推翻（重跑抽样 ≥10 run 全 PASS） | `t2_batch_runner`（批次 A） |

约束映射：RLS 策略不得拦截 EffectService 的合法同租户读写（回归 R1-R4 的 DB 层路径）；`runtime_state_bindings` 登记不得改变 thread/session 派生规则（回归 R5/R6 的 thread_id 兼容）；REVOKE 权限不得回收 EffectService 所需 DML 权限（回归 R7）。

### 5.3 验收门（建议）

1. T3-A/B/C/D/G/J 正向场景全 PASS（含并发矩阵）；
2. T3-E/F/H/I/K 负向场景在修复后全 PASS（探针 CURRENT_FAIL_OPEN 全部翻转）；
3. T3-L 迁移隔离 PASS（隔离区计数、幂等复跑）；
4. T2 回归 R1-R8 全绿；
5. 每候选至少 1 个 run 的证据被独立审查者重放成功。

---

## 6. 与其他窗口设计的边界与依赖

| 依赖 | 来源 | 本文档消费点 |
|---|---|---|
| Run Registry + `runtime_state_bindings` 表 | W1 §4/§5 | §1.1 归属树锚点、§3 E7 join-policy、§4 T3-K |
| Tenant-Aware Checkpointer Decorator（无法覆盖直接 SQL） | W2 §E | §3.2 定位（纵深防御）、T3-K 场景 |
| EffectService 租户过滤现状（正/负证据） | W3 审计 + Risk Register | §1.2 各表现状、§2.6 服务层条件、T3-F |
| 文件所有权 | Runtime Contract §7 | migration/RLS 实施 owner：W1（pg.py/新表）+ W2（decorator）；本窗口只拥有测试契约与证据工具 |

—— 设计稿结束。未执行任何 migration；RLS 实验为 scratch schema 只读验证（已清理）。
