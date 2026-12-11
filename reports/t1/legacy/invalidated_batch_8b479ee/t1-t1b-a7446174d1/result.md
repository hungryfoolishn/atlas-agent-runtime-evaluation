# T1 runtime-integration run t1-t1b-a7446174d1

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 8b479eefe860da4c431e840f4e5527aaf32c1480 (dirty=False)
- worker1: pid=13536 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-a7446174d1", "persisted_steps": ["A"], "session_runs": [{"run_id": "e9ed6397-e8f6-4c52-b5e9-cb5d08d1c5d9", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-a7446174d1", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "e9ed6397-e8f6-4c52-b5e9-cb5d08d1c5d9", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "0b01d6f8-31e2-4d46-9a88-50bbcf61456e", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "93946d42-897b-4c51-8a0d-5682fdf7d207", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
- interrupted_b_not_completed: True
- step_b_reexec_observable: True
- recovery_exit_zero: True
- run_completed: True
- final_result_correct: True
- agno_job_terminal_failed: True
- agno_recovery_job_audited: True
