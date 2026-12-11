# T1 runtime-integration run t1-t1b-3a6274f580

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=5908 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-3a6274f580", "persisted_steps": ["A"], "session_runs": [{"run_id": "915a1621-483d-43fd-80ec-b9e63a31162c", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-3a6274f580", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "915a1621-483d-43fd-80ec-b9e63a31162c", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "2c0e0399-29b5-4db0-ae51-003869baa4ba", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "1ef5fae7-dd3b-44ae-b660-9cd5f7207a71", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
