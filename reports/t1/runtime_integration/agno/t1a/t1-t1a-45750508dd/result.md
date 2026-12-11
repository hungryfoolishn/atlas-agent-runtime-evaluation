# T1 runtime-integration run t1-t1a-45750508dd

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=23072 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-45750508dd", "persisted_steps": ["A"], "session_runs": [{"run_id": "9b92c5e5-ee45-4a7f-9144-0e155d55a916", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-45750508dd", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "9b92c5e5-ee45-4a7f-9144-0e155d55a916", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "ab4ae936-a76f-444e-a427-eea868aec1c8", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "ad29f9a9-9c30-461e-9cd1-1c3af5dd3555", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
