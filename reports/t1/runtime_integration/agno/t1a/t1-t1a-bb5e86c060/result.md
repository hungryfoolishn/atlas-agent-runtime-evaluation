# T1 runtime-integration run t1-t1a-bb5e86c060

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=22588 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-bb5e86c060", "persisted_steps": ["A"], "session_runs": [{"run_id": "522b0ae1-8fa5-4ee8-9733-0e5810c0c11c", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-bb5e86c060", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "522b0ae1-8fa5-4ee8-9733-0e5810c0c11c", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "734ab2ae-ba36-46d7-923a-560c439dfce0", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "a5ac74fc-f5b7-4309-a47a-61edefd40467", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
