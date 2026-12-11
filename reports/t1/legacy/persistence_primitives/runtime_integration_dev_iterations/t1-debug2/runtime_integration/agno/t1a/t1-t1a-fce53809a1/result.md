# T1 runtime-integration run t1-t1a-fce53809a1

- candidate: `agno`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **FAIL**
- source: 279dd9d9623363ec960319aa30b04028d73ebe9f (dirty=True)
- worker1: pid=22864 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1a-fce53809a1", "persisted_steps": ["A"], "session_runs": [{"run_id": "d6eccbcf-2fb2-4b1e-bafb-979c30e83f24", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1a-fce53809a1", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "d6eccbcf-2fb2-4b1e-bafb-979c30e83f24", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "4fd577ea-ee68-4f60-92d2-09ca545af977", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "a96b8ba3-8bd1-4e05-8a45-4a8615284d0d", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
- final_result_correct: False
- agno_job_terminal_failed: True
- agno_recovery_job_audited: True
