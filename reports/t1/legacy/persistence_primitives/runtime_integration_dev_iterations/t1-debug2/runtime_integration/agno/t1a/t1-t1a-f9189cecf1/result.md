# T1 runtime-integration run t1-t1a-f9189cecf1

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 279dd9d9623363ec960319aa30b04028d73ebe9f (dirty=True)
- worker1: pid=22752 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-f9189cecf1", "persisted_steps": ["A"], "session_runs": [{"run_id": "ce53a144-9389-4c21-9aa6-129c5edce0ee", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-f9189cecf1", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "ce53a144-9389-4c21-9aa6-129c5edce0ee", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "91679912-ea44-4945-883f-30c8f471b46a", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "65405572-1b27-44ec-9ad8-329c55b8aa77", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
