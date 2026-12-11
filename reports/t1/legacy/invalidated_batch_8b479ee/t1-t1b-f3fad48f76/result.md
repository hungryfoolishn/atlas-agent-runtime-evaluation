# T1 runtime-integration run t1-t1b-f3fad48f76

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 8b479eefe860da4c431e840f4e5527aaf32c1480 (dirty=False)
- worker1: pid=15464 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-f3fad48f76", "persisted_steps": ["A"], "session_runs": [{"run_id": "367d6081-545f-458e-bafa-23243dda1054", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-f3fad48f76", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "367d6081-545f-458e-bafa-23243dda1054", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "0d035496-870c-4317-a0ea-fe7dc69cf536", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "05dce77d-eaf8-4492-bb8c-bb41a0531f2c", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
