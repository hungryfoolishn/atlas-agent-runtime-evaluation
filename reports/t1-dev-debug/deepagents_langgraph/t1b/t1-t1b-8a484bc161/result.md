# T1 run t1-t1b-8a484bc161

- candidate: `deepagents_langgraph`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **FAIL**
- worker1: pid=10328 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1b-8a484bc161", "checkpoint_id": "c415b871f37940d58fb7339b115dbba6", "checkpoint_ns": "", "completed_steps": ["A"], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1b-8a484bc161", "checkpoint_id": "c415b871f37940d58fb7339b115dbba6", "checkpoint_ns": "", "completed_steps": ["A"], "exists": true}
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
