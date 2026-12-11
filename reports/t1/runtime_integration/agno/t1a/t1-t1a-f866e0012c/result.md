# T1 runtime-integration run t1-t1a-f866e0012c

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=21976 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-f866e0012c", "persisted_steps": ["A"], "session_runs": [{"run_id": "398ca10c-b3e2-4424-bd7c-4b18e70bbe16", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-f866e0012c", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "398ca10c-b3e2-4424-bd7c-4b18e70bbe16", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "0846ef86-c54f-4c1b-8373-b5357c543457", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "2105d400-fa1c-41c8-bd61-0b0f4c477b64", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
