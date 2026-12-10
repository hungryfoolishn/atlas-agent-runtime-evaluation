# T1 run t1-t1a-b1a3692493

- candidate: `deepagents_langgraph`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **FAIL**
- worker1: pid=17736 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-b1a3692493", "checkpoint_id": "20762e04141449c19fcd3775737ed6d2", "checkpoint_ns": "", "completed_steps": [], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-b1a3692493", "checkpoint_id": "724df77b51b04c2ea0cfa5e19c5bd74c", "checkpoint_ns": "", "completed_steps": [], "exists": true}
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
