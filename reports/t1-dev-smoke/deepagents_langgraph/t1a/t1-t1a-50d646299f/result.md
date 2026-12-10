# T1 run t1-t1a-50d646299f

- candidate: `deepagents_langgraph`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **FAIL**
- worker1: pid=17776 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-50d646299f", "checkpoint_id": "25ed4ef62d6249ee929ed7ff7b8b557d", "checkpoint_ns": "", "completed_steps": [], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-50d646299f", "checkpoint_id": "e04ad3fb9a1d43a9b6c9d668923c86ba", "checkpoint_ns": "", "completed_steps": [], "exists": true}
- recovery exit: 1

## Assertions

- worker_killed_by_os: True
- marker_persisted_before_kill: True
- step_a_persisted_before_recovery: False
- recovery_uses_same_run_identity: True
- run_completed: False
- step_a_not_reexecuted: False
- unfinished_steps_not_skipped: True
- recovery_exit_zero: False
- step_b_execution_observable: True
- final_result_correct: False
