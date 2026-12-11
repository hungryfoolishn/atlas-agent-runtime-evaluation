# T1 runtime-integration run t1-t1a-5a3d0ffc8c

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=1904 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-5a3d0ffc8c", "persisted_steps": ["A"], "session_runs": [{"run_id": "6dbcf407-b2d7-455f-902a-c0a8f8e70d9b", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-5a3d0ffc8c", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "6dbcf407-b2d7-455f-902a-c0a8f8e70d9b", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "aa1c5610-ba46-47d0-8b4c-883e9198a731", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "0ad74a52-5e06-44f8-82b2-ede1eda422aa", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
- recovery exit: 0

## Assertions

- worker_killed_by_os: True
- marker_persisted_before_kill: True
- runtime_executed_steps: True
- step_a_persisted_before_recovery: True
- recovery_uses_same_run_identity: True
- recovery_via_runtime: True
- step_a_not_reexecuted: True
- unfinished_steps_not_skipped: True
- recovery_exit_zero: True
- run_completed: True
- final_result_correct: True
- agno_job_terminal_failed: True
- agno_recovery_job_audited: True
