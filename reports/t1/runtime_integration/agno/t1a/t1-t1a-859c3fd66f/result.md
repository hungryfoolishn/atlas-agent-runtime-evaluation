# T1 runtime-integration run t1-t1a-859c3fd66f

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=18804 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-859c3fd66f", "persisted_steps": ["A"], "session_runs": [{"run_id": "f660a5a3-b480-4ca4-ba1e-8c386f82809c", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-859c3fd66f", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "f660a5a3-b480-4ca4-ba1e-8c386f82809c", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "436b5dd8-157b-4aa9-8b01-1fe88df5a0d3", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "585f36c4-72c8-424f-b8b1-d746f3c37f73", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
