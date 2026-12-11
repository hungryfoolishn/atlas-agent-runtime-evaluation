# T1 runtime-integration run t1-t1a-182cd07612

- candidate: `deepagents_langgraph`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=10628 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-182cd07612", "checkpoint_id": "1f1f5052-87c9-629d-8003-cdbc54a13500", "checkpoint_ns": "", "persisted_messages": 3, "persisted_steps": ["A"], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-182cd07612", "checkpoint_id": "1f1f5052-9778-63b7-8009-e2d814697f15", "checkpoint_ns": "", "persisted_messages": 8, "persisted_steps": ["A", "B", "C"], "exists": true}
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
