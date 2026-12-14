# 处置建议 · 未执行
src/atlas_eval 相对路径。价值/复用/维护按高、中、低，为 W1 规模与 W3 业务边界的 E5 判断。

资产 | 当前职责 | 价值/复用/维护 | 处置
---|---|---|---
adapters 两工厂 | 候选构造 | 高/中/中 | SIMPLIFY 仅保留获选配置，另一份 ARCHIVE
tenant_db、tenant_checkpointer | 持久隔离 | 高/中/高 | KEEP_AS_REFERENCE_IMPLEMENTATION，按真实存储重验
security_context、authorization | 主体/规则 | 高/高/中 | MOVE_TO_BUSINESS_SERVICE，保留负例
models、adapters/base | 实验协议 | 中/中/低 | SIMPLIFY 为只读 DTO
approval、effects、effect_ledger | 模拟审批交易 | 写高/高/高 | MOVE_TO_BUSINESS_SERVICE 仅迁移不变量，代码作参考
pg、run_registry、store | 迁移与运行记录 | 中/中/高 | KEEP_AS_TEST_HARNESS，生产依真实库重定
budget、budget_schema、budget_integration、agno_budget | 预留结算 | 首版低/中/高 | DEFER，限次另验，禁缺陷路径
controller、worker、crash、预检、T1–5、fake、tests | 注入和回归 | 高/高/中 | KEEP_AS_TEST_HARNESS，抽取权限与重查用例
reports、docs、冻结配置和依赖 | 可追溯性 | 高/高/低 | KEEP_AS_RESEARCH_EVIDENCE，禁止覆盖

无直接认定生产可用的模块。逐项能力另见 CAPABILITY_OWNERSHIP_MATRIX。
