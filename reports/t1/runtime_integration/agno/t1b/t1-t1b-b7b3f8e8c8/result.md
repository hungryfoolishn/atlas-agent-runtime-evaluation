# T1 runtime-integration run t1-t1b-b7b3f8e8c8

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=24440 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-b7b3f8e8c8", "persisted_steps": ["A"], "session_runs": [{"run_id": "4d6800f8-047c-4299-91c6-ff3fde4db57e", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-b7b3f8e8c8", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "4d6800f8-047c-4299-91c6-ff3fde4db57e", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "f66c254f-0802-4f12-9eea-5cb465d07c42", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "c61bf13e-cd78-4f30-9ae7-cb2b08de72cc", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
