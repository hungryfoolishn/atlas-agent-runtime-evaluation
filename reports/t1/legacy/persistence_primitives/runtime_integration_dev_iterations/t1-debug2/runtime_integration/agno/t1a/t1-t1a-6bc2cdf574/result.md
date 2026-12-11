# T1 runtime-integration run t1-t1a-6bc2cdf574

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 279dd9d9623363ec960319aa30b04028d73ebe9f (dirty=True)
- worker1: pid=18840 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-6bc2cdf574", "persisted_steps": ["A"], "session_runs": [{"run_id": "6dd5a9ce-3140-4265-b5be-1df4318d83dc", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-6bc2cdf574", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "6dd5a9ce-3140-4265-b5be-1df4318d83dc", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "036e5833-b446-41b0-a9ea-76018d391a36", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "b605e6ee-45c7-4c68-bd2a-57f699308353", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
