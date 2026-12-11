# T1 runtime-integration run t1-t1b-2deadbd01d

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=6124 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-2deadbd01d", "persisted_steps": ["A"], "session_runs": [{"run_id": "e7a8d9e5-3ced-4977-a5a7-a65f28ae76d4", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-2deadbd01d", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "e7a8d9e5-3ced-4977-a5a7-a65f28ae76d4", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "9d7bc8fb-a179-4742-aa49-818fa0072e3d", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "d91e6971-db6e-4dbe-90cd-fd6cfcb9c1c4", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
