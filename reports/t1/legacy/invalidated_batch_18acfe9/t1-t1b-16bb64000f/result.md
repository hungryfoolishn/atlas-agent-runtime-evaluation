# T1 runtime-integration run t1-t1b-16bb64000f

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=24504 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-16bb64000f", "persisted_steps": ["A"], "session_runs": [{"run_id": "ae9f8770-ffab-4bac-960a-7cc348be88ba", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-16bb64000f", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "ae9f8770-ffab-4bac-960a-7cc348be88ba", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "d35efacf-d95f-4932-b7c5-e02b28392b21", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "db9814a4-4784-4125-b014-92971c6f9e5a", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
