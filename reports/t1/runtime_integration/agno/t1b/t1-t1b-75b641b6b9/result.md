# T1 runtime-integration run t1-t1b-75b641b6b9

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=18784 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-75b641b6b9", "persisted_steps": ["A"], "session_runs": [{"run_id": "5f5f341c-c3e7-46a7-bbeb-ba4c2fa2e2c6", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-75b641b6b9", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "5f5f341c-c3e7-46a7-bbeb-ba4c2fa2e2c6", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "08b9c9f2-85f2-4fbb-889c-25d26e5917fd", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "2b3ea828-b4d1-4c98-89cc-1083591b4c34", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
