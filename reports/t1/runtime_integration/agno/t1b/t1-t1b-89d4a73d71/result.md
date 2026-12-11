# T1 runtime-integration run t1-t1b-89d4a73d71

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=7972 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-89d4a73d71", "persisted_steps": ["A"], "session_runs": [{"run_id": "c3cc8090-fd8b-4ec4-b48d-54c60a27a71e", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-89d4a73d71", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "c3cc8090-fd8b-4ec4-b48d-54c60a27a71e", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "f20cf255-ac13-4540-a025-8797da1ab48d", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "0ac0dc86-ff4c-48e5-95af-3dcb811f68a2", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
