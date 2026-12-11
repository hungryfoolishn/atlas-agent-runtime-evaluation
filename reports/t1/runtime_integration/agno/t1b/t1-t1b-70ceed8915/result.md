# T1 runtime-integration run t1-t1b-70ceed8915

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=6004 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-70ceed8915", "persisted_steps": ["A"], "session_runs": [{"run_id": "b406fa85-84a4-49ae-ab55-e6b2ad664f94", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-70ceed8915", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "b406fa85-84a4-49ae-ab55-e6b2ad664f94", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "067a004b-7a71-4b1c-9f3e-bec5237ecd28", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "a292ab93-45d8-4c83-af30-1e5b85167a3e", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
