# T1 runtime-integration run t1-t1b-7dfa91014f

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 8b479eefe860da4c431e840f4e5527aaf32c1480 (dirty=False)
- worker1: pid=10024 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-7dfa91014f", "persisted_steps": ["A"], "session_runs": [{"run_id": "48ccbd49-a8b2-491a-84d8-94f55fc00e33", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-7dfa91014f", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "48ccbd49-a8b2-491a-84d8-94f55fc00e33", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "5c368af3-df97-44aa-a331-30d3ef3be8a3", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "bb8132ef-db11-4b71-b97b-70ff1b11eb45", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
