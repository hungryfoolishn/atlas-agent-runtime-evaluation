# T1 runtime-integration run t1-t1a-1325ee3e2a

- candidate: `deepagents_langgraph`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **FAIL**
- source: 279dd9d9623363ec960319aa30b04028d73ebe9f (dirty=True)
- worker1: pid=24072 exit=1 killed_properly=True
- state before recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-1325ee3e2a", "checkpoint_id": "1f1f5039-da47-6f4f-8003-ec7dd944457c", "checkpoint_ns": "", "persisted_steps": [], "exists": true}
- state after recovery: {"framework": "langgraph", "thread_id": "t1-t1-t1a-1325ee3e2a", "checkpoint_id": "1f1f5039-da47-6f4f-8003-ec7dd944457c", "checkpoint_ns": "", "persisted_steps": [], "exists": true}
- recovery exit: 1

## Assertions

- worker_killed_by_os: True
- marker_persisted_before_kill: True
- runtime_executed_steps: True
- step_a_persisted_before_recovery: False
- recovery_uses_same_run_identity: True
- recovery_via_runtime: False
- step_a_not_reexecuted: True
- unfinished_steps_not_skipped: False
- recovery_exit_zero: False
- run_completed: False
- final_result_correct: False
