# T1 runtime-integration run t1-t1a-33fafb5197

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=18564 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-33fafb5197", "persisted_steps": ["A"], "session_runs": [{"run_id": "4b2b2f09-2ec5-4a92-9d1e-c70ec13f069a", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-33fafb5197", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "4b2b2f09-2ec5-4a92-9d1e-c70ec13f069a", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "b1f411c6-5437-44d8-beeb-63e98e51b3ae", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "b72e2b4a-672b-4401-8495-fac45690b416", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
