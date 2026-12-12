# T2 crash-window run t2run-b5816ec57b

- profile: `formal` (T2_RUNTIME_CONTRACT_V1); candidate: `agno`; scenario: `t2b`; crash_point: `after_effect_commit`
- verdict: **FAIL**; window_holds: **True**
- source: 9f3c3acca385caf9617e189debea8d4caa5523b5 (dirty=False)
- worker1: pid=17280 exit=1 killed_properly=True
- worker2 exit=1; run_completed=False
- counters: tool_calls=1 created=1 committed=1 replayed=0 simulated_effects=1 kill=1 recovery=0

## Assertions

- marker_observed: True
- kill_verified: True
- effect_result_absent_before_recovery: True
- window_holds: True
- effect_count_is_one: True
- effect_status_committed: True
- effect_action_is_execute_refund: True
- operation_id_not_the_key: True
- payload_hash_binding: True
- effect_marker_operation_bound: False
- tool_calls_total_is_two: False
- tool_args_consistent: False
- step_contract: False
- created_audit_is_one: True
- committed_audit_is_one: True
- replayed_audit_is_one: False
- ledger_committed_events: False
- tool_completion_replay: False
- result_digest_binding: False
- kill_count_is_one: True
- recovery_count_is_one: False
- simulated_effects_is_one: True
- result_reused_after_recovery: False
- effect_result_present_after_recovery: False
- run_completed: False
