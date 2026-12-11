# T1 runtime-integration run t1-t1a-cbaef9c9d0

- candidate: `deepagents_langgraph`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=21104 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-cbaef9c9d0", "checkpoint_id": "1f1f5064-b973-6bc9-8003-731de7cab5e3", "checkpoint_ns": "", "persisted_messages": 3, "persisted_steps": ["A"], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-cbaef9c9d0", "checkpoint_id": "1f1f5064-c992-6b27-8009-fc99b54f353b", "checkpoint_ns": "", "persisted_messages": 8, "persisted_steps": ["A", "B", "C"], "exists": true}
- recovery exit: 0

## Assertions

- worker_killed_by_os: True
- marker_persisted_before_kill: True
- runtime_executed_steps: True
- step_a_persisted_before_recovery: True
- recovery_uses_same_run_identity: True
- recovery_via_runtime: True
- step_a_not_reexecuted: True
- unfinished_steps_not_skipped: True
- recovery_exit_zero: True
- run_completed: True
- final_result_correct: True
