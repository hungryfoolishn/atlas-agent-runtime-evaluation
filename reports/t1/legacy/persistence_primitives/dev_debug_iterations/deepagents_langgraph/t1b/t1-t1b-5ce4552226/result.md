# T1 run t1-t1b-5ce4552226

- candidate: `deepagents_langgraph`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- worker1: pid=23664 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1b-5ce4552226", "checkpoint_id": "1796895735935130600-3ec41385", "checkpoint_ns": "", "completed_steps": ["A"], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1b-5ce4552226", "checkpoint_id": "1796895736834890100-3a6d3962", "checkpoint_ns": "", "completed_steps": ["A", "B", "C"], "exists": true}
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
