# T1 runtime-integration run t1-t1b-07c4d649ee

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 49ba28ec6990ed932263e5c7fd5450b0be00bc62 (dirty=False)
- worker1: pid=3096 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-07c4d649ee", "persisted_steps": ["A"], "session_runs": [{"run_id": "b546b6ff-595e-4f9c-b7b7-b433531f27de", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-07c4d649ee", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "b546b6ff-595e-4f9c-b7b7-b433531f27de", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "7a944f29-19be-496c-a440-00f83ffb6e27", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "e5e56ecb-99ad-4e87-8807-663f6ea4e3d6", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
