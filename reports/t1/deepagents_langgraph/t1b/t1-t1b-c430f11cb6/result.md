# T1 run t1-t1b-c430f11cb6

- candidate: `deepagents_langgraph`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- worker1: pid=19224 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1b-c430f11cb6", "checkpoint_id": "1796895784917972500-0de37b3e", "checkpoint_ns": "", "completed_steps": ["A"], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1b-c430f11cb6", "checkpoint_id": "1796895785612898900-e3321678", "checkpoint_ns": "", "completed_steps": ["A", "B", "C"], "exists": true}
- recovery exit: 0

## Assertions

- worker_killed_by_os: True
- marker_persisted_before_kill: True
- step_a_persisted_before_recovery: True
- recovery_uses_same_run_identity: True
- run_completed: True
- step_a_not_reexecuted: True
- unfinished_steps_not_skipped: True
- interrupted_b_not_completed: True
- recovery_exit_zero: True
- step_b_execution_observable: True
- final_result_correct: True
