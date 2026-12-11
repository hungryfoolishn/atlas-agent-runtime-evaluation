# T1 runtime-integration run t1-t1a-2181681fe8

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=20236 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-2181681fe8", "persisted_steps": ["A"], "session_runs": [{"run_id": "2fe6e4df-731d-4505-b864-eeb2e773deb6", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-2181681fe8", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "2fe6e4df-731d-4505-b864-eeb2e773deb6", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "8d99c971-5551-4e0d-a9d6-36a2e4669c4a", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "3ed7c318-f9bc-49b2-b5f8-f4402ea3e478", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
