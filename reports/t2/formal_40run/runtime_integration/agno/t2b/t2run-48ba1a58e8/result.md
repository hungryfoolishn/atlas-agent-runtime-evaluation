# T2 crash-window run t2run-48ba1a58e8

- profile: `formal` (T2_RUNTIME_CONTRACT_V1); candidate: `agno`; scenario: `t2b`; crash_point: `after_effect_commit`
- verdict: **FAIL**; window_holds: **False**
- source: eedb020d0749a9821a341215c698496621461548 (dirty=False)
- worker1: pid=23884 exit=1 killed_properly=True
- worker2 exit=1; run_completed=False
- counters: tool_calls=0 created=0 committed=0 replayed=0 simulated_effects=0 kill=0 recovery=0

## Assertions

- marker_observed: False
- kill_verified: True
- effect_result_absent_before_recovery: False
- window_holds: False
- effect_count_is_one: False
- effect_status_committed: False
- effect_action_is_execute_refund: False
- operation_id_not_the_key: False
- payload_hash_binding: False
- effect_marker_operation_bound: False
- tool_calls_total_is_two: False
- tool_args_consistent: False
- step_contract: False
- created_audit_is_one: False
- committed_audit_is_one: False
- replayed_audit_is_one: False
- ledger_committed_events: False
- tool_completion_replay: False
- result_digest_binding: False
- kill_count_is_one: False
- recovery_count_is_one: False
- simulated_effects_is_one: False
- result_reused_after_recovery: False
- effect_result_present_after_recovery: False
- run_completed: False
