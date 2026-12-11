# T2 crash-window run t2-t2b-9cafd30f09

- candidate: `deepagents_langgraph`; scenario: `t2b`; crash_point: `after_effect_commit`
- verdict: **PASS**; window_holds: **True**
- source: c2aad635d4e7f738f0d9977d32ccfd1228190b5f (dirty=False)
- worker1: pid=14196 exit=1 killed_properly=True
- worker2 exit=0; run_completed=True
- effects=1 created=1 replayed=1 tool_calls=2

## Assertions

- marker_observed: True
- kill_verified: True
- effect_result_absent_before_recovery: True
- window_holds: True
- effect_count_is_one: True
- effect_status_committed: True
- effect_marker_operation_bound: True
- tool_calls_total_is_two: True
- tool_args_consistent: True
- step_contract: True
- result_reused_after_recovery: True
- effect_result_present_after_recovery: True
- run_completed: True
