# T1 runtime-integration run t1-t1a-c3fb96b90b

- candidate: `deepagents_langgraph`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **FAIL**
- source: 8b479eefe860da4c431e840f4e5527aaf32c1480 (dirty=False)
- worker1: pid=22996 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-c3fb96b90b", "checkpoint_id": "1f1f505c-6851-6019-8003-d3ab47a16ee1", "checkpoint_ns": "", "persisted_messages": 3, "persisted_steps": ["A"], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-c3fb96b90b", "checkpoint_id": "1f1f505c-6851-6019-8003-d3ab47a16ee1", "checkpoint_ns": "", "persisted_messages": 3, "persisted_steps": ["A"], "exists": true}
- recovery exit: 1

## Assertions

- worker_killed_by_os: True
- marker_persisted_before_kill: True
- runtime_executed_steps: True
- step_a_persisted_before_recovery: True
- recovery_uses_same_run_identity: True
- recovery_via_runtime: False
- step_a_not_reexecuted: True
- unfinished_steps_not_skipped: False
- recovery_exit_zero: False
- run_completed: False
- final_result_correct: False
