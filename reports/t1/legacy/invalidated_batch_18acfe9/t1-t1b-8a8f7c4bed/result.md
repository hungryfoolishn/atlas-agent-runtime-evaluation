# T1 runtime-integration run t1-t1b-8a8f7c4bed

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=22596 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-8a8f7c4bed", "persisted_steps": ["A"], "session_runs": [{"run_id": "ffb13bbc-ec68-49f3-b84e-798e572437c6", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-8a8f7c4bed", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "ffb13bbc-ec68-49f3-b84e-798e572437c6", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "99a592b4-0146-4a60-b70b-a72146b4c0ba", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "245c1af3-286c-43fa-a186-aed113d76890", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
