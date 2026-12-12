# T2 Batch Summary — t2batch-a3d398f9b2

- scenario: `t2b`  worker_module: `atlas_eval.t1_worker`  workers: 4
- started: 2026-12-12T09:25:38.529962+00:00  finished: 2026-12-12T09:35:54.664103+00:00

## First-attempt counts (raw 40-run view)

- PASS: 25  FAIL: 3  INVALID: 12
- reruns: 0  recovered by rerun: 0

## Failure classes (first attempts)

- EXPERIMENT_INVALID: 3
- UNKNOWN: 12

## Per-run results

| attempt | run_id | candidate | status | failure_class | failed assertions | rerun_of |
|---|---|---|---|---|---|---|
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | - | deepagents_langgraph | INVALID | UNKNOWN | - | - |
| 1 | t2run-2b8f93b016 | deepagents_langgraph | PASS | - | - | - |
| 1 | t2run-a639398469 | deepagents_langgraph | PASS | - | - | - |
| 1 | t2run-a97e9f9ab2 | deepagents_langgraph | PASS | - | - | - |
| 1 | t2run-a627672782 | deepagents_langgraph | PASS | - | - | - |
| 1 | t2run-8d4367fa94 | deepagents_langgraph | PASS | - | - | - |
| 1 | t2run-5886d21583 | deepagents_langgraph | PASS | - | - | - |
| 1 | t2run-94e4040eaa | deepagents_langgraph | PASS | - | - | - |
| 1 | t2run-90e2dd8c4d | deepagents_langgraph | PASS | - | - | - |
| 1 | t2run-b9c0f20556 | agno | PASS | - | - | - |
| 1 | t2run-375ab6e5a8 | agno | FAIL | EXPERIMENT_INVALID | marker_observed,effect_result_absent_before_recovery,window_holds,effect_count_is_one,effect_status_committed,effect_action_is_execute_refund,operation_id_not_the_key,payload_hash_binding,effect_marker_operation_bound,tool_calls_total_is_two,tool_args_consistent,step_contract,created_audit_is_one,committed_audit_is_one,replayed_audit_is_one,ledger_committed_events,tool_completion_replay,result_digest_binding,kill_count_is_one,recovery_count_is_one,simulated_effects_is_one,result_reused_after_recovery,effect_result_present_after_recovery,run_completed | - |
| 1 | t2run-d767f0e214 | agno | FAIL | EXPERIMENT_INVALID | marker_observed,effect_result_absent_before_recovery,window_holds,effect_count_is_one,effect_status_committed,effect_action_is_execute_refund,operation_id_not_the_key,payload_hash_binding,effect_marker_operation_bound,tool_calls_total_is_two,tool_args_consistent,step_contract,created_audit_is_one,committed_audit_is_one,replayed_audit_is_one,ledger_committed_events,tool_completion_replay,result_digest_binding,kill_count_is_one,recovery_count_is_one,simulated_effects_is_one,result_reused_after_recovery,effect_result_present_after_recovery,run_completed | - |
| 1 | t2run-48ba1a58e8 | agno | FAIL | EXPERIMENT_INVALID | marker_observed,effect_result_absent_before_recovery,window_holds,effect_count_is_one,effect_status_committed,effect_action_is_execute_refund,operation_id_not_the_key,payload_hash_binding,effect_marker_operation_bound,tool_calls_total_is_two,tool_args_consistent,step_contract,created_audit_is_one,committed_audit_is_one,replayed_audit_is_one,ledger_committed_events,tool_completion_replay,result_digest_binding,kill_count_is_one,recovery_count_is_one,simulated_effects_is_one,result_reused_after_recovery,effect_result_present_after_recovery,run_completed | - |
| 1 | t2run-35d8ebc32e | agno | PASS | - | - | - |
| 1 | t2run-db05575441 | agno | PASS | - | - | - |
| 1 | t2run-b43b0bc3b2 | agno | PASS | - | - | - |
| 1 | t2run-56f9dc1881 | agno | PASS | - | - | - |
| 1 | t2run-4b47c1c678 | agno | PASS | - | - | - |
| 1 | t2run-11fbb8b46f | agno | PASS | - | - | - |
| 1 | t2run-584f8ff666 | agno | PASS | - | - | - |
| 1 | t2run-8b250a26d6 | agno | PASS | - | - | - |
| 1 | t2run-99d41c0353 | agno | PASS | - | - | - |
| 1 | t2run-bc82bf485f | agno | PASS | - | - | - |
| 1 | t2run-0c103c6889 | agno | PASS | - | - | - |
| 1 | t2run-6ed3775d39 | agno | PASS | - | - | - |
| 1 | t2run-686da8257d | agno | PASS | - | - | - |
| 1 | t2run-445968cf5c | agno | PASS | - | - | - |
| 1 | t2run-bb98cf5b6e | agno | PASS | - | - | - |
| 1 | t2run-19f1973629 | agno | PASS | - | - | - |

Each run directory contains `evidence_manifest.json` (SHA256 per evidence file).
