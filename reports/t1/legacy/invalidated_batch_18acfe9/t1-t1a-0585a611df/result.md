# T1 runtime-integration run t1-t1a-0585a611df

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=17056 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-0585a611df", "persisted_steps": ["A"], "session_runs": [{"run_id": "f3e19044-5e57-4d97-a192-8da42e45a7cf", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-0585a611df", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "f3e19044-5e57-4d97-a192-8da42e45a7cf", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "93dc4bde-b655-425e-a686-46518a96de72", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "20d50c12-0ccd-48f9-b2e3-82ef97b47580", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
