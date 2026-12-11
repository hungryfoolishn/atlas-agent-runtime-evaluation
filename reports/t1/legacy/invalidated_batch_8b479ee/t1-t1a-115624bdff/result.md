# T1 runtime-integration run t1-t1a-115624bdff

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 8b479eefe860da4c431e840f4e5527aaf32c1480 (dirty=False)
- worker1: pid=7704 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-115624bdff", "persisted_steps": ["A"], "session_runs": [{"run_id": "1f339c52-fbaf-46a1-91e0-a2343d754278", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-115624bdff", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "1f339c52-fbaf-46a1-91e0-a2343d754278", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "b08275f8-2e70-4e3d-a3e8-3dc17b65d1de", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "6b0701f5-3019-49bb-9a26-2214af2811e0", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
