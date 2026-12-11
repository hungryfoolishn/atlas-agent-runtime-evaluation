# T1 run t1-t1a-c8a75a524e

- candidate: `deepagents_langgraph`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- worker1: pid=21388 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-c8a75a524e", "checkpoint_id": "1796895767972801100-2fc91933", "checkpoint_ns": "", "completed_steps": ["A"], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-c8a75a524e", "checkpoint_id": "1796895768767171700-9dc957d0", "checkpoint_ns": "", "completed_steps": ["A", "B", "C"], "exists": true}
- recovery exit: 0

## Assertions

- worker_killed_by_os: True
- marker_persisted_before_kill: True
- step_a_persisted_before_recovery: True
- recovery_uses_same_run_identity: True
- run_completed: True
- step_a_not_reexecuted: True
- unfinished_steps_not_skipped: True
- recovery_exit_zero: True
- step_b_execution_observable: True
- final_result_correct: True
