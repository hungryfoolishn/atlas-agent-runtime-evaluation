# T1 runtime-integration run t1-t1b-e290864515

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=23456 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-e290864515", "persisted_steps": ["A"], "session_runs": [{"run_id": "cfc2b133-6680-47c6-9fc6-751085bb5a41", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-e290864515", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "cfc2b133-6680-47c6-9fc6-751085bb5a41", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "48972bc1-1b53-4b06-b8a1-01454ce6028d", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "775a9e54-b198-40f7-ac70-c74a1eddbf63", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
