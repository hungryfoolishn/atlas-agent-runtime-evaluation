# T2 crash-window run t2run-a2bd1d84b3

- profile: `formal` (T2_RUNTIME_CONTRACT_V1); candidate: `deepagents_langgraph`; scenario: `t2b`; crash_point: `after_effect_commit`
- verdict: **FAIL**; window_holds: **True**
- source: b79e88f6781141bccc1ececb5329faabdc955eff (dirty=False)
- worker1: pid=352 exit=1 killed_properly=True
- worker2 exit=0; run_completed=True
- counters: tool_calls=2 created=1 committed=1 replayed=1 simulated_effects=0 kill=1 recovery=1

## Assertions

- marker_observed: True
- kill_verified: True
- effect_result_absent_before_recovery: True
- window_holds: True
- effect_count_is_one: True
- effect_status_committed: True
- effect_action_is_execute_refund: True
- operation_id_not_the_key: True
- payload_hash_binding: False
- effect_marker_operation_bound: False
- tool_calls_total_is_two: True
- tool_args_consistent: True
- step_contract: True
- created_audit_is_one: True
- committed_audit_is_one: True
- replayed_audit_is_one: True
- ledger_committed_events: True
- tool_completion_replay: True
- result_digest_binding: True
- kill_count_is_one: True
- recovery_count_is_one: True
- simulated_effects_is_one: False
- result_reused_after_recovery: True
- effect_result_present_after_recovery: True
- run_completed: True
