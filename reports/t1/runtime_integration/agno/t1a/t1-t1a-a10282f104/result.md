# T1 runtime-integration run t1-t1a-a10282f104

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=15456 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-a10282f104", "persisted_steps": ["A"], "session_runs": [{"run_id": "e3d15828-4af6-411d-8de8-781889549d44", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-a10282f104", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "e3d15828-4af6-411d-8de8-781889549d44", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "5465dc83-c8a0-4ef8-bd1d-aa48d2c22f57", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "42466d11-b8e0-4546-869b-0d52adf914b1", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
