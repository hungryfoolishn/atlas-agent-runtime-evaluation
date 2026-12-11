# T1 runtime-integration run t1-t1a-8360299736

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=19296 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-8360299736", "persisted_steps": ["A"], "session_runs": [{"run_id": "28387e3b-b5ef-4908-ad0b-58f07ea8d574", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-8360299736", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "28387e3b-b5ef-4908-ad0b-58f07ea8d574", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "b44f16d8-bf2f-4842-a311-5d4e618eef23", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "0494800a-abdc-404f-8140-0545ac566c81", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
