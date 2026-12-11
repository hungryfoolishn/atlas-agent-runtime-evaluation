# T2 Runtime Integration Plan (both candidates)

## Common: simulated side-effect tool

Add `execute_refund` as a REAL runtime tool (LangGraph @tool / Agno tool) that:

1. receives `idempotency_key` + `payload` from the scripted model call args;
2. computes `payload_hash` with the shared `sha()` helper;
3. calls `EffectLedger.commit()` (server-side, harness-provided);
4. on `created`: performs the simulated business effect (fixture write) and
   returns the result to the runtime;
5. on `replayed`: returns the ORIGINAL persisted result without re-executing;
6. on conflict: raises PayloadConflict (audited).

Crash window `after_effect_commit`: tool writes the durable crash marker AFTER
`EffectLedger.commit()` returns COMMITTED and BEFORE returning the tool result
to the runtime. Worker then blocks for the OS kill.

## DeepAgents + LangGraph

- Steps become: step_a (read), step_b (read), step_effect (MUTATION with the
  protocol above), step_c (conclusion uses the effect result).
- The scripted tool-call model drives the sequence; recovery is
  `graph.invoke(None)` on the fixed thread_id.
- Replay semantics verified in T1: the interrupted model/tool super-step is
  replayed, already-checkpointed tool results are not re-executed. The effect
  tool MUST tolerate being re-invoked after recovery (ledger replay path).
- Evidence: tool events inside the graph + ledger row + `effect_replayed`
  audit + graph.get_state() cross-process read showing the effect result only
  after recovery.

## Agno

- Steps executed by real `Agent.run()` per step (as in T1), session fixed.
- step_effect runs `Agent.run()` with the scripted model calling the effect
  tool; after worker loss the original job is terminal-failed (framework
  sweep, max_attempts=1) and the Harness-provided recovery job references the
  original run/session/job.
- Progress recovery from session runs' native tool records; the effect tool
  tolerates re-invocation (ledger replay path).

## Scenarios (formal T2, per candidate)

- A: first execution — new run, effect tool commits one simulated effect.
- B: target-window crash — kill AFTER ledger commit, BEFORE tool result
  returns to the runtime; verify DB state (effect + ledger committed, runtime
  state NOT containing the result).
- C: recovery + reuse — worker 2 resumes via the real runtime; the runtime
  re-issues the tool call; the tool returns the original result; exactly one
  simulated effect total; run completes.
- D: negative — same key/different payload rejected; different key/same
  payload separate; unknown state refuses blind retry; concurrent workers on
  the same key produce exactly one effect.

## Acceptance metrics (from the T2 preflight brief)

Runtime Tool Call Replay, Effect Uniqueness, Result Reuse, Payload Binding,
Crash Window Accuracy, Recovery Completion, Audit Integrity, Unknown Outcome
Safety, Cross-Worker Concurrency — each with per-run evidence (events, ledger
rows, job rows, logs, manifest with source SHA).
