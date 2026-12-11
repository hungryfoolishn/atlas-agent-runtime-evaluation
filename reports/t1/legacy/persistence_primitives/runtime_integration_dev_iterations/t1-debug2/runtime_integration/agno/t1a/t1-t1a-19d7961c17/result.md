# T1 runtime-integration run t1-t1a-19d7961c17

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **FAIL**
- source: 279dd9d9623363ec960319aa30b04028d73ebe9f (dirty=True)
- worker1: pid=12204 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-19d7961c17", "persisted_steps": ["A"], "session_runs": [{"run_id": "abe92c86-490b-4b59-bc41-af4e9f97b17c", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-19d7961c17", "persisted_steps": ["A"], "session_runs": [{"run_id": "abe92c86-490b-4b59-bc41-af4e9f97b17c", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- recovery exit: 1

## Assertions

- worker_killed_by_os: True
- marker_persisted_before_kill: True
- runtime_executed_steps: True
- step_a_persisted_before_recovery: True
- recovery_uses_same_run_identity: True
- recovery_via_runtime: True
- step_a_not_reexecuted: True
- unfinished_steps_not_skipped: False
- recovery_exit_zero: False
- run_completed: False
- final_result_correct: False
- agno_job_terminal_failed: True
- agno_recovery_job_audited: False
