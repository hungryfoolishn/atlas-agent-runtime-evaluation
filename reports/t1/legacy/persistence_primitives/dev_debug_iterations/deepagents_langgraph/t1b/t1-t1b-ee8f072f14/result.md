# T1 run t1-t1b-ee8f072f14

- candidate: `deepagents_langgraph`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **FAIL**
- worker1: pid=20724 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1b-ee8f072f14", "checkpoint_id": "7ca87e61dc9840588bd8f5816d318895", "checkpoint_ns": "", "completed_steps": ["A"], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1b-ee8f072f14", "checkpoint_id": "7ca87e61dc9840588bd8f5816d318895", "checkpoint_ns": "", "completed_steps": ["A"], "exists": true}
- recovery exit: 1

## Assertions

- worker_killed_by_os: True
- marker_persisted_before_kill: True
- step_a_persisted_before_recovery: True
- recovery_uses_same_run_identity: True
- run_completed: False
- step_a_not_reexecuted: True
- unfinished_steps_not_skipped: True
- interrupted_b_not_completed: True
- recovery_exit_zero: False
- step_b_execution_observable: True
- final_result_correct: False
