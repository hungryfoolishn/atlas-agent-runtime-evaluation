# T2 Phase 2 Gate Report — Runtime Integration Readiness

**Verdict: `T2_PHASE2_GATE_PASSED_WITH_LIMITATIONS`** — 正式 40 次实验已批准启动（2026-12-12）。

- Base: `162ea9e`（Phase 0/1 集成）→ Gate HEAD: `81effde`
- 四个子窗口（独立 worktree + 独立分支）全部交付并经主控集成
- 双候选真实单次实验 **PASS（各 25/25 断言）**

## 1. 统一契约（主控冻结）

`docs/t2/T2_RUNTIME_CONTRACT_V1.md` @ `eda3caa`：
- Tool 名统一 `execute_refund`（DeepAgents 显式命名）；step_id 统一 `E`；
- 业务参数六键 payload（tenant 来自 principal，不信任 model args）；
- 事件契约（tool_started/tool_completed/effect_ledger_committed 全字段）；
- EffectService 独立连接（修复 `EffectService(ctx.conn)` 违规）；
- run_id 规范 `t2run-{hex}`（消除 t2-t2- 双前缀）；
- 文件所有权表 + 8 项集成缺口闭环。

## 2. 子窗口交付

| 窗口 | 分支 @ Commit | 内容 | 测试 |
|---|---|---|---|
| W1 | `codex/t2p2-w1-effects` @ `70550da` | EffectService.for_worker 独立连接工厂、close() 生命周期、_settle（executor 事务外运行）、_public_exit 出口纪律、7 个生命周期测试 | 协议 34/34 + 全量 94 |
| W2 | `codex/t2p2-w2-deepagents` @ `07339f4` | DeepAgents 区段契约修复（tool 名/args 五键/事件字段/独立连接） | 14/14 + 回归 |
| W3 | `codex/t2p2-w3-agno` @ `1c095d7` | Agno 区段契约修复（args 五键/事件字段/step_id E/session 规范） | 16/16 + 回归 24/24 |
| W4 | `codex/t2p2-w4-controller` @ `3a1329f` | `run_t2_formal_scenario` 正式入口（真实 t1_worker）、三条件窗口判定、§4 计数断言、t2run- run_id、幂等清理 | 10/10 + 全量 89 |

## 3. 主控集成与修复

- 合并顺序 W1→W2→W3→W4，唯一冲突 `T1RuntimeContext.principal`（property vs field）→ field + `effective_principal` accessor（统一接口）
- 共享 venv 污染修复（窗口 worktree 的 pip install -e 覆盖 → 重装指向主检出）
- W4 formal 入口补 Agno 队列终态化 + initial_job_id 交接（`agno_job_after_loss`）
- DeepAgents effect tool 修复：payload 六键（含 idempotency_key）、journal executor（make_simulated_executor）、marker 绑定 effect.operation_id、service 生命周期 close
- Agno 修复：execute_refund→E 进度映射、hook marker 绑定 service 派生 operation_id
- 测试适配：W2 mock 断言更新（独立连接/effective_principal/marker 绑定）、W4 D4 显式提交、CI importorskip

## 4. 单次正式实验（真实 t1_worker，绑定 `f4787e5`/`7713bf5` 树）

| 候选 | Run ID | 断言 | 关键计数 |
|---|---|---:|---|
| DeepAgents + LangGraph | `t2run-de2d1bd891` | **25/25 PASS** | Tool Calls=2, Created=1, Replayed=1, Simulated Effects=1, Kill=1, Recovery=1, completed |
| Agno AgentOS | `t2run-6827f3f2a7` | **25/25 PASS** | 同上 |

窗口三条件独立成立（marker 提交 → OS kill exit≠0 → 框架状态独立验证"结果不在 Runtime"）；恢复后 Runtime 重发同 args 工具调用、EffectService replay 复用原结果、模拟效果恰好 1 次、最终 completed。

## 5. 测试结果

| 套件 | 结果 |
|---|---|
| 全量 pytest（本地 PG 16.16） | **101/101 PASS** |
| 其中 T2 新增 | effects protocol 27 + W2 tool 14 + W3 tool 16 + W4 controller 10 = 67 |
| CI | unit/framework-smoke 随最新推送核验（PG 测试 SKIPPED） |

## 6. 证据路径

- `reports/t2/single_formal/runtime_integration/deepagents_langgraph/t2b/t2run-de2d1bd891/`
- `reports/t2/single_formal/runtime_integration/agno/t2b/t2run-6827f3f2a7/`
- 各含 manifest/config/worker_1/2.json+log/events.jsonl/crash_markers/checkpoint 前后状态/step_execution/assertions/result.json+md

## 7. 未解决问题（不阻断正式批次，须在报告中披露）

1. CI 无 PostgreSQL：PG 依赖测试 SKIPPED，正式证据以本地实跑为准。
2. LangGraph `put_writes` 异步提交假设：单 tool call per super-step 下不影响断言（3号审计）。
3. 模拟效果与 Ledger 同事务（伪两步）——真实供应商需 outbox/reconciliation（协议边界）。
4. W4 stub 保留为 TEST-ONLY 契约验证。

## 8. 正式 40 次实验批准

**批准启动**：按 T1 验证过的版本溯源协议（实现提交 → clean tree → 单 SHA 绑定 → dirty 拒绝）执行 40 次（DeepAgents 20 + Agno 20，场景 B+C 配对），证据目录 `reports/t2/runtime_integration/`，完成后产出 `docs/t2/T2_RUNTIME_INTEGRATION_REPORT.md` 与 T2 验收结论。
