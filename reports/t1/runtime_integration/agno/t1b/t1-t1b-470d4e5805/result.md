# T1 runtime-integration run t1-t1b-470d4e5805

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=22520 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-470d4e5805", "persisted_steps": ["A"], "session_runs": [{"run_id": "eded7028-f75d-419d-b4f2-405a5f58c899", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-470d4e5805", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "eded7028-f75d-419d-b4f2-405a5f58c899", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "60608e79-c0f1-46a4-a132-1a40a9ddc71a", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "f130e57d-e69f-4500-b85d-b4eea05eaead", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
