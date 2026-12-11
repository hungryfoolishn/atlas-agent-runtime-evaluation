# T1 runtime-integration run t1-t1a-d4a533316f

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=18988 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-d4a533316f", "persisted_steps": ["A"], "session_runs": [{"run_id": "c4572d20-4f7e-4fe0-b243-510f6c024157", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-d4a533316f", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "c4572d20-4f7e-4fe0-b243-510f6c024157", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "3206a512-4f8a-49a3-83f5-b808c6a24213", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "830491f5-3b26-4969-9733-f64b4a5da982", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
