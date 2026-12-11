# T1 runtime-integration run t1-t1a-4b1108aa43

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=2396 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-4b1108aa43", "persisted_steps": ["A"], "session_runs": [{"run_id": "fe3aa50b-9bb3-4cb4-9bc7-1b017db7afe3", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-4b1108aa43", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "fe3aa50b-9bb3-4cb4-9bc7-1b017db7afe3", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "99e18fb4-e27f-496d-8182-5ebcf8d89b17", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "0822cb1a-dc03-44c0-838f-63424e33efed", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
