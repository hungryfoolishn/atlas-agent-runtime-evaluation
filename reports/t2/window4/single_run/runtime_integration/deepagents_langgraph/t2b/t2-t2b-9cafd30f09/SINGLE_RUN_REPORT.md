# T2 Window 4 - single-run verification (controller + contract stub)

- run_id: `t2-t2b-9cafd30f09`
- verdict: **PASS** (window_holds: True)
- source: c2aad635d4e7f738f0d9977d32ccfd1228190b5f (dirty=False)
- worker_module: `atlas_eval._t2_stub_worker` (TEST-ONLY contract stub; formal runs use atlas_eval.t1_worker after Window 2 lands)
- window: {"marker_observed": true, "kill_verified": true, "effect_result_absent_before_recovery": true}
- worker1: exit=1 killed_properly=True marker_at=2026-12-11 11:45:56.457162+08:00
- worker2: exit=0
- counters: tool_calls=2 created=1 replayed=1 simulated_effects=0
- thread_id: `t1-t2-t2b-9cafd30f09`; db: PostgreSQL 16.16, compiled by Visual C++ build 1944, 64-bit

## Assertions

- marker_observed: True
- kill_verified: True
- effect_result_absent_before_recovery: True
- window_holds: True
- effect_count_is_one: True
- effect_status_committed: True
- effect_marker_operation_bound: True
- tool_calls_total_is_two: True
- tool_args_consistent: True
- step_contract: True
- result_reused_after_recovery: True
- effect_result_present_after_recovery: True
- run_completed: True

## Window成立性说明

三条件独立验证（非仅 marker）：1) marker 行已提交；2) OS kill 且 exit!=0；3) kill 后、Worker 2 前 graph.get_state 证明 checkpoint 无 effect 结果（framework_state_before_crash.json）。恢复后结果出现且效果数仍为 1。

## 注：simulated_effects=0

模拟效果日志表 simulated_effect_journal 的行由 EffectService 写入（协议 §2.2）。stub 经旧 EffectLedger 直写 ledger 行以验证 controller 证据链，故 journal 计数为 0。simulated_effects==1 的正式断言在 Window 1 服务实现 + pg 迁移落地后、由真实 t1_worker 运行时生效。
