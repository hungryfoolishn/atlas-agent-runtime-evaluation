# T1 runtime-integration run t1-t1a-ae494f88a2

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **FAIL**
- source: 279dd9d9623363ec960319aa30b04028d73ebe9f (dirty=True)
- worker1: pid=8432 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-ae494f88a2", "persisted_steps": ["A"], "session_runs": [{"run_id": "f05e52e4-c002-49ba-9b83-e1bae8e7b234", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-ae494f88a2", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "f05e52e4-c002-49ba-9b83-e1bae8e7b234", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "8ee3ec81-42af-4e31-a9be-a311f84a6089", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "c82964ee-8419-43c9-931d-42f553c26a60", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
- final_result_correct: False
- agno_job_terminal_failed: True
- agno_recovery_job_audited: True
