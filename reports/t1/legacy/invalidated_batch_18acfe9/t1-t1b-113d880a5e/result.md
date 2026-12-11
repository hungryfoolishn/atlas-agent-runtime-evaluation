# T1 runtime-integration run t1-t1b-113d880a5e

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **PASS**
- source: 18acfe99ee267c2bc963b5fece18393f327cccb6 (dirty=False)
- worker1: pid=9592 exit=1 killed_properly=True
- state before recovery: {"framework": "agno", "session_id": "t1-t1-t1b-113d880a5e", "persisted_steps": ["A"], "session_runs": [{"run_id": "33453b27-d23e-46b6-9ac7-46078bad865a", "status": "RunStatus.completed", "tools": ["step_a"]}], "exists": true}
- state after recovery: {"framework": "agno", "session_id": "t1-t1-t1b-113d880a5e", "persisted_steps": ["A", "B", "C"], "session_runs": [{"run_id": "33453b27-d23e-46b6-9ac7-46078bad865a", "status": "RunStatus.completed", "tools": ["step_a"]}, {"run_id": "c404269b-4a20-46e5-9e85-773df731c351", "status": "RunStatus.completed", "tools": ["step_b"]}, {"run_id": "0a09eb56-0347-49eb-892d-2664a1e3af42", "status": "RunStatus.completed", "tools": ["step_c"]}], "exists": true}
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
