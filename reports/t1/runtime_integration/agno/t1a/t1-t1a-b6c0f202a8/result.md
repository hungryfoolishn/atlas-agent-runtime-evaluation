# T1 runtime-integration run t1-t1a-b6c0f202a8

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=14768 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-b6c0f202a8", "persisted_steps": ["A"], "session_runs": [{"run_id": "cb4a08ba-d8c5-489e-b63a-aa014712e821", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-b6c0f202a8", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "cb4a08ba-d8c5-489e-b63a-aa014712e821", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "d7e0d337-0673-4d58-8c29-5bd870c9b753", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "141816c6-cf57-41bd-aa59-03fe0331f5bc", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
