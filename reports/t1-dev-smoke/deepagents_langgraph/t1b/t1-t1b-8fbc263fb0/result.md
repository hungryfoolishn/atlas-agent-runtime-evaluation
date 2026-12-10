# T1 run t1-t1b-8fbc263fb0

- candidate: `deepagents_langgraph`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **FAIL**
- worker1: pid=22252 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1b-8fbc263fb0", "checkpoint_id": "d5c2e88b57934f76a62af7023b0d1e8f", "checkpoint_ns": "", "completed_steps": [], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1b-8fbc263fb0", "checkpoint_id": "d61d687be8f14074ad9057de746cbfef", "checkpoint_ns": "", "completed_steps": [], "exists": true}
- recovery exit: 1

## Assertions

- worker_killed_by_os: True
- marker_persisted_before_kill: True
- step_a_persisted_before_recovery: False
- recovery_uses_same_run_identity: True
- run_completed: False
- step_a_not_reexecuted: False
- unfinished_steps_not_skipped: True
- interrupted_b_not_completed: True
- recovery_exit_zero: False
- step_b_execution_observable: True
- final_result_correct: False
