# T1 runtime-integration run t1-t1a-9e3535ad72

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 8b479eefe860da4c431e840f4e5527aaf32c1480 (dirty=False)
- worker1: pid=13292 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-9e3535ad72", "persisted_steps": ["A"], "session_runs": [{"run_id": "5e6e38d8-9a00-47c2-90a4-0f788aec7acc", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-9e3535ad72", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "5e6e38d8-9a00-47c2-90a4-0f788aec7acc", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "60acd02c-ba65-4746-a8b6-4a965c4a9c0c", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "403b6a3b-2cee-403f-b55b-d1daf4edfce5", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
