# T1 runtime-integration run t1-t1b-f9cd4964b8

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 8b479eefe860da4c431e840f4e5527aaf32c1480 (dirty=False)
- worker1: pid=18852 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-f9cd4964b8", "persisted_steps": ["A"], "session_runs": [{"run_id": "24e83125-1d47-4619-8dbc-8ba9d8802d1d", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-f9cd4964b8", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "24e83125-1d47-4619-8dbc-8ba9d8802d1d", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "85d4309a-9f5a-4fa7-a3a5-f150569f63b3", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "de5a4b76-da4d-4bd3-92a8-97344e394fb1", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
