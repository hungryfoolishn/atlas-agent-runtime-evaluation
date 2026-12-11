# T1 runtime-integration run t1-t1b-bda28d088c

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 8b479eefe860da4c431e840f4e5527aaf32c1480 (dirty=False)
- worker1: pid=14792 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-bda28d088c", "persisted_steps": ["A"], "session_runs": [{"run_id": "ff39502d-6828-4559-b282-6154c22198bb", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-bda28d088c", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "ff39502d-6828-4559-b282-6154c22198bb", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "854c6652-a02d-4b12-a0a6-9968a525f07d", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "7968f2b1-8bee-40d3-8508-0ed267c9a234", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
