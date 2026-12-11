# T1 runtime-integration run t1-t1b-ab92715b85

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 279dd9d9623363ec960319aa30b04028d73ebe9f (dirty=True)
- worker1: pid=11708 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-ab92715b85", "persisted_steps": ["A"], "session_runs": [{"run_id": "270b27f2-a11f-42b5-9809-d9a6ca6ebb18", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-ab92715b85", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "270b27f2-a11f-42b5-9809-d9a6ca6ebb18", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "285a9dba-85ef-4fe9-88d6-9c9e822508c1", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "7317c314-f5cd-46e4-b5d3-c184b0b01376", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
