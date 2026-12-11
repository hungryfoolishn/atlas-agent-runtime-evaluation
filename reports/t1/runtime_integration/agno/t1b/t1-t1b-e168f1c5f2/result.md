# T1 runtime-integration run t1-t1b-e168f1c5f2

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=18028 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-e168f1c5f2", "persisted_steps": ["A"], "session_runs": [{"run_id": "70bd8960-0a91-4b3a-99a6-a067afe31927", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-e168f1c5f2", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "70bd8960-0a91-4b3a-99a6-a067afe31927", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "872a7dbc-613d-4dce-b7f0-63502c3e6967", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "7c272349-29f7-4b44-9547-700ed18ca61b", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
