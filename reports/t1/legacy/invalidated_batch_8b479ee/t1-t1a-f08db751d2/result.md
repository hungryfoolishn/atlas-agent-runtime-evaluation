# T1 runtime-integration run t1-t1a-f08db751d2

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 8b479eefe860da4c431e840f4e5527aaf32c1480 (dirty=False)
- worker1: pid=20576 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-f08db751d2", "persisted_steps": ["A"], "session_runs": [{"run_id": "e54258dc-5fa8-47d9-a0b7-e5ff427516ae", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-f08db751d2", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "e54258dc-5fa8-47d9-a0b7-e5ff427516ae", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "99c6eac5-0577-428e-b1e2-d701b572cd94", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "d463ff42-2d88-4e62-9e22-fd649ad0e670", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
