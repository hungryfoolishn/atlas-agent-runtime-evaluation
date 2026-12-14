# 源码判断与架构风险登记

建议收缩双栈运行维护范围，保留实验资产与业务不变量。早期 docs/ARCHITECTURE.md 已要求故障、预算及模拟服务，规模增加本身不足以判定偏航。最明显的额外成本来自在两个不同恢复模型和模型拦截面上实现一致语义。详见 CODE_SIZE_AND_COMPLEXITY、CODEBASE_INVENTORY.csv、RUNTIME_CALL_GRAPH 与 CAPABILITY_OWNERSHIP_MATRIX（含处置）。

ID | 3ea87c7 E2（src/atlas_eval） | 影响与反证 | 建议 E5 / 信心
---|---|---|---
W1-01 A1 | t1_worker.py:177,384–391 | 同一完成结果隐藏自研续跑，Agno 确有持久会话 | 独立核算恢复代码与升级测试，高
W1-02 A2 | adapters/deepagents_langgraph.py:34 引 deepagents._models，agno_budget.py:583–587,659–665 调私有解析与缓存 | 升级可能破坏计量，锁版本可推迟风险，未观察升级失败 | 单栈版本锁及缓存、流式契约回归，高
W1-03 A1 | pg.py:27–28,244–248 | 默认兼容模式不实施 M7 复合外键和 M8 REVOKE，严格模式可启用，其余检查仍存在 | 不得仅凭迁移成功推定生产完整性，上线核验实际权限和约束，高
W1-04 A2 | pg.py:450 与 t1_worker.py:126,226，见调用图 | 建表与接线覆盖不同，已有独立集成测试 | 预算能力按实际入口验收，禁止把局部覆盖当完整保护，高

以上为静态审计，未查实库或运行正式实验。