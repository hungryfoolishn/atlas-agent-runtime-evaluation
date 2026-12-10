# T1 run t1-t1b-db99515708

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **FAIL**
- worker1: pid=7332 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-db99515708", "completed_steps": ["A"], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-db99515708", "completed_steps": ["A"], "exists": true}
- recovery exit: 1

## Assertions

- worker_killed_by_os: True
- marker_persisted_before_kill: True
- step_a_persisted_before_recovery: True
- recovery_uses_same_run_identity: True
- run_completed: False
- step_a_not_reexecuted: True
- unfinished_steps_not_skipped: False
- interrupted_b_not_completed: True
- recovery_exit_zero: False
- step_b_execution_observable: True
- final_result_correct: False
- agno_job_terminal_failed: False
