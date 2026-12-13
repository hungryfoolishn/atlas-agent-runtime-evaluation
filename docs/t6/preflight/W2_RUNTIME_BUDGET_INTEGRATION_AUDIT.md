# T6 W2 — Runtime Budget Integration Audit (DeepAgents+LangGraph, Agno)

Status: preflight audit (documentation only; no production/runtime code or tests changed).
Baseline: branch `codex/t6-w2-runtime`, base `7434e00` (`docs(t5): record final integration SHA`).
Framework pins (frozen baseline, `docs/FRAMEWORK_VERSIONS.md`): deepagents 0.7.47, langgraph 1.3.1, langgraph-checkpoint-postgres 3.2.1, langchain 1.5.3 / langchain-core 1.9.3, agno[os] 3.3.2, psycopg 3.3.10, PostgreSQL 16.

Evidence method: every claim below was traced against (a) the harness source in this worktree and (b) the installed framework packages pinned by the harness venv (`deepagents/`, `langchain/`, `langgraph/`, `agno/` under site-packages). `file:line` references are from the pinned versions above.

Related inputs:

- `docs/t6/T5_P2_TO_T6_MAPPING.md` (P2-01/P2-02/P2-03 carry-over requirements).
- `docs/t2/T2_RUNTIME_CONTRACT_V1.md`, `docs/t4/T4_AUTHORIZATION_CONTRACT.md`, `docs/t5/T5_APPROVAL_CONTRACT.md` (invariants that must be preserved).

---

## 1. DeepAgents + LangGraph: actual execution trace

### 1.1 Graph construction

- The harness builds the graph only through `build_deepagents_graph` (`src/atlas_eval/adapters/deepagents_langgraph.py:45-85`), which calls `create_deep_agent(model, tools, middleware, checkpointer, system_prompt)`. It refuses a raw `PostgresSaver` (`deepagents_langgraph.py:67-70`) and restricts the filesystem middleware to `read_file` (`deepagents_langgraph.py:74`).
- `create_deep_agent` accepts `checkpointer` and a typed `context_schema` (`site-packages/deepagents/graph.py:296-316`); `context_schema` is the typed plumbing for runtime context.
- The middleware stack has protected scaffolding: `FilesystemMiddleware` and `SubAgentMiddleware` cannot be excluded (`deepagents/graph.py:266-289`). Custom middleware is merged by name into the base stack (`deepagents/graph.py:223-263`); a custom middleware with a new name lands after the last core entry, i.e. inside the loop-relevant stack.
- DeepAgents delegates the agent loop to LangChain `create_agent` (`deepagents/graph.py:12`; `deepagents/middleware/subagents.py:9`). The loop wiring (entry -> before_model -> model -> tool node -> after_model -> loop) is built in `site-packages/langchain/agents/factory.py:1718-1872`.

### 1.2 Model invocation and middleware hooks (viable budget injection)

- Every model call in the loop executes through the composed `wrap_model_call` handler chain: middleware with `wrap_model_call` is collected and chained at `langchain/agents/factory.py:1190-1216`, and the core model execution (`_execute_model_sync`) is invoked *through* that handler at `factory.py:1499-1546`. A middleware that reserves before calling `handler(request)` and settles after it returns wraps exactly one model round-trip per call. This is the viable pre-model reservation + post-model settlement point.
- `before_model` / `after_model` hooks exist (`factory.py:1172-1189`, `factory.py:549+`) but they bracket a whole super-step, not an individual model call; `wrap_model_call` is the precise seam.
- Usage for settlement: the model response carries provider usage metadata on the assistant message (`langchain_core` message `usage_metadata`). The harness scripted model returns a plain `AIMessage` without usage (`src/atlas_eval/t1_runtime.py:738-798`), so "missing usage" is a real, reachable state and settlement must fall back to the reservation estimate (Design doc section 6.4).
- Streaming: LangChain chat models may implement `_stream`; a guard installed via `wrap_model_call` still sees the returned response object, so streamed generation is settle-able at completion. Mid-stream interruption leaves the call unsettled (section 2.4).

### 1.3 ToolNode / tool execution (viable pre-tool enforcement)

- Client-side tools run in a LangGraph `ToolNode`. Middleware implementing `wrap_tool_call` is collected at `langchain/agents/factory.py:1094-1131` and passed straight into the node constructor (`factory.py:1133-1149`): `ToolNode(..., wrap_tool_call=..., awrap_tool_call=...)` (`site-packages/langgraph/prebuilt/tool_node.py:765-800`). Each single tool call is executed inside that wrapper (`tool_node.py:1045-1086`). This is the viable pre-tool enforcement point: reserve/deny before `execute`, settle after.
- Negative: the default ToolNode converts tool exceptions into error tool messages, so a budget DENY raised inside `wrap_tool_call` is surfaced to the model as a failed tool result, not as a graph-level abort. This is acceptable for tool-budget exhaustion (refusal is observable and cannot fabricate a side effect), but model-budget exhaustion must be enforced at `wrap_model_call`, where a raised exception fails the node and terminates `graph.invoke` (the worker marks the run failed, `src/atlas_eval/t1_worker.py:474-491`).
- The harness effect tool is `execute_refund_tool` (`src/atlas_eval/t1_runtime.py:569-715`). All business authorization (T4), approval credential submission (T5) and the EffectService call (T2) happen *inside* the tool body, so a wrap_tool_call guard runs strictly before all of them.

### 1.4 Sub-agents / subgraphs

- The default general-purpose subagent is disabled by the adapter via a provider-scoped `HarnessProfile` (`deepagents_langgraph.py:6-42`; disabled at `:37-42`). No declarative or compiled subagents are passed by the harness today.
- If a subagent is added, DeepAgents requires each spec to declare its own `model` and `tools` (`deepagents/middleware/subagents.py:1055`), compiles it through `create_sub_agent` -> `create_agent` without its own checkpointer (`subagents.py:623-678`), and executes it inside the parent `task` tool with the parent run config / `checkpoint_ns` (`subagents.py:695-731`, `_run_subagent` at `:713-717`).
- Consequence: a subagent model calls and tool calls do NOT pass through the parent graph `wrap_model_call`/`wrap_tool_call` middleware — each subagent has its own middleware stack. Budget enforcement must be inherited by adding the same budget middleware to every subagent spec (and by constructing every `CompiledSubAgent` runnable through the same guarded builder). This is a real bypass path if only the parent is wrapped (Scenario S3).

### 1.5 Retry

- LangGraph/DeepAgents do not auto-retry model or tool calls; the agent loop stops on exception. Retry exists at three other levels:
  1. Harness worker-level re-invocation (T1 attempt 1): the controller kills the worker (`src/atlas_eval/t1_controller.py:298-345`) and starts a fresh process that rebuilds the graph and resumes (`t1_worker.py:169-175`, `graph.invoke(None, config)`).
  2. Runnable-level `.with_retry()` on a subagent runnable (DeepAgents notes `RunnableRetry` retries `invoke` but not `stream`, `subagents.py:701-707`).
  3. Agno-style queue retries are candidate-B only (section 2).
- Budget consequence: a harness-level retry is a *new logical execution*; genuinely repeated model calls must re-reserve under the same run budget (Design section 7). No framework mechanism resets or rebinds a budget on retry — recovery budget rebinding is entirely harness-side.

### 1.6 Checkpointing / recovery / worker restart

- The adapter forces `TenantScopedSaver` (`deepagents_langgraph.py:67-70`); every saver operation authorizes the `thread_id` against the W1 Run Registry before delegating (`src/atlas_eval/adapters/langgraph_tenant_checkpointer.py:148-155` guard, applied at `:163-213` for `get/get_tuple/list/put/put_writes`), and the async family is fail-closed (`:262-292`). The full public surface is enumerated and CI-checked (`:45-77`).
- LangGraph checkpoints after every super-step. On resume, `graph.invoke(None, config)` continues from the last checkpoint (`t1_worker.py:162-175`); the harness scripted model re-derives its tool-call script from tool results already present in messages so a replayed model node evaluates deterministically (`src/atlas_eval/t1_runtime.py:738-744`).
- Replay duplication risk (exact): an interrupted super-step can be replayed after recovery — the model node may re-run after a checkpoint that did not yet contain its writes, and pending tool writes live in `checkpoint_writes` pending sets (`t1_runtime.py:805-811` documents that raw checkpoint rows are unreliable and `get_state` is the official recovery read). Reservation/settlement idempotency keys must therefore be stable per *logical* call, not per process lifetime (Design section 6.2).
- Worker restart rebinds identity server-side: the fresh worker rebuilds the frozen `SecurityContext` from server-issued config (`t1_runtime.py:168-179`), re-validates it against the Run Registry (`t1_worker.py:427-432`; `RunRegistry.validate_recovery` at `src/atlas_eval/run_registry.py:671+`), and re-creates the run-scoped `langgraph_thread` binding (`t1_worker.py:433-451`). A BudgetContext must be resolved the same way — from the database by `run_id`, never from worker config arguments (Scenarios S4/S5).

### 1.7 Possible bypass paths (candidate A)

| # | Bypass path | Evidence | Mitigation |
|---|---|---|---|
| A-B1 | Sub-agent specs (if later added) carry their own model/tools and bypass parent middleware | `deepagents/middleware/subagents.py:1055,623-678` | Same budget middleware in every spec; builder-level composition test |
| A-B2 | Tools added dynamically through `wrap_model_call` request mutation still execute in ToolNode, but ToolNode-level validation is skipped when a `wrap_tool_call` middleware exists (`factory.py:1373-1385`) | Keep the budget middleware `wrap_tool_call` always registered so ToolNode construction never degrades |
| A-B3 | Direct Python invocation of a tool callable (no graph) | Structural; same bypass class as calling the ledger directly | T4-layered enforcement inside each tool/service remains mandatory (`deepagents_langgraph.py:52-57`) |
| A-B4 | Preflight stub path commits effects without the runtime tool boundary (`src/atlas_eval/worker_proc.py:199-209`) | Preflight-only worker, not the T1 real-runtime path | T6 tests must use `t1_worker.py`; the stub path must not be accepted as runtime evidence |
| A-B5 | Async middleware (`awrap_model_call`/`awrap_tool_call`) is composed separately (`factory.py:1113-1130,1218-1227`); a sync-only guard leaves async ungated | Guard must implement both sync and async variants |

---

## 2. Agno: actual execution trace

### 2.1 Agent.run -> model calls -> tool execution

- `Agent.run` dispatches into `agno.agent._run._run` (`site-packages/agno/agent/agent.py:1475-1560` -> `site-packages/agno/agent/_run.py:368+`).
- Run-level retry loop: `num_attempts = agent.retries + 1` (`agno/agent/_run.py:426-440`); `retries` defaults to 0 (`agno/agent/agent.py:311-315`). Any exception in the run body is retried while attempts remain (`_run.py:728-738`) — including a budget DENY raised by a guard. Budget accounting must therefore survive repeated DENY attempts (each DENY is cheap and audited; reservations keep failing closed).
- Tools for the model are resolved per run (`_run.py:487-501`); messages are prepared (`_run.py:503-520`); the model is called through `call_model_with_fallback` (`_run.py:552-577`).
- The model loop (`agno/models/base.py:664-790`): each iteration calls the provider (`_process_model_response`, `base.py:731-741`), accumulates usage metrics when present (`base.py:749-752` — `model_response.response_usage is None` is reachable, e.g. the harness scripted model `src/atlas_eval/t1_runtime.py:1095-1148` returns `ModelResponse` without usage), then executes tool calls via `run_function_calls` (`base.py:763-778`).
- Tool execution: `run_function_calls` (`base.py:2458-2629`) enforces `tool_call_limit` (`base.py:2477-2487`), pauses HITL/external-execution tools (`base.py:2489-2622`), and executes each call (`base.py:2624-2629` -> single-call runner at `base.py:2253+`). Sync exceptions re-raise unless `AgentRunException`; an `AgentRunException` with `stop_execution` sets `stop_after_tool_call` (`base.py:2280-2295,2404-2406`), which terminates the model loop deterministically.
- Function entrypoint execution goes through the `tool_hooks` chain (`agno/tools/function.py:2601-2644`): each hook receives `(name, next_func, args)` and can refuse by raising before calling `next_func`; `pre_hook`/`post_hook` also exist (`function.py:1347-1353`; invoked at `function.py:2732-2733` and post-execution). Tool cache hits still run `tool_hooks`/`post_hook` (`function.py:2759-2760`) — audit hooks observe every call even when the entrypoint is cached.
- The sync `execute()` path is wrapped by an authorization context (`function.py:2705-2716`).

### 2.2 Model-call guard seam (candidate B)

- Agno 3.3.2 has NO model middleware or model-call hook (no `wrap_model`, `model_hooks`, or model middleware exists anywhere in `agno/` — verified by package-wide search). The viable seams are:
  1. Wrap the `Model` instance passed to the `Agent` (the harness constructs both the agent and the model: `src/atlas_eval/adapters/agno_agentos.py:27-38`, `src/atlas_eval/t1_worker.py:215-232`), overriding `response()` (`base.py:664`) / `response_stream()` (`base.py:1386`) and the async equivalents.
  2. `Agent.pre_hooks` run once per run attempt (`_run.py:470-485`) — a run-level gate, not per-call.
- `call_model_with_fallback` catches only `ModelProviderError` variants for fallback (`agno/models/fallback.py:225-260`), so a non-provider budget exception propagates and cannot be swallowed by fallback. A ModelCallGuard for Agno must be a Model wrapper applied to the primary model AND every fallback model in `fallback_config` (`_run.py:555-577`); otherwise fallback is an unguarded model path.
- Model response caching short-circuits before the provider (`base.py:696-702`): a cache hit produces a response without an API call. A wrapper around `response()` sees the cache hit and must settle it as zero-cost rather than double-counting.

### 2.3 Durable queue / job claim / retry / sweep

- Queue store methods (Agno-native, PostgreSQL): `enqueue_job` (`agno/db/postgres/postgres.py:9031`); `claim_job` (`postgres.py:9097-9173`) with `FOR UPDATE SKIP LOCKED` (`:9137`), stale-lock reclaim while `attempt < max_attempts` (`:9128-9132`), attempt increment as fencing generation (`:9157-9168`); `heartbeat_jobs` (`:9175-9200`); fenced `complete_job` (`:9202-9233`); fenced `retry_or_fail_job` — requeue with backoff while the attempt budget lasts, terminal `failed` otherwise (`:9235-9287`); `release_job` gives an unused attempt back (`:9289-9321`); `sweep_exhausted_jobs` / `acquire_sweep` / `settle_swept_job` (`:9376-9460`).
- The AgentOS worker claims jobs and executes them (`site-packages/agno/os/job_queue.py:1194-1229` claim burst; `_execute_claimed` at `:2548+`; `_execute_claimed_inner` at `:2645+` guarantees the run row exists (`:2683-2700`), stamps the attempt generation (`:2701-2724`) and the RUNNING status (`:2773-2797`)). Sweeping fails worker-lost jobs visibly and never re-executes them (`:1261-1286`).
- Harness integration: `build_agentos_app` wires `QueueConfig(durable=True, max_attempts=...)` and refuses `max_attempts < 1` (`src/atlas_eval/adapters/agno_agentos.py:41-71`). The adapter `max_attempts=1` default avoids automatic replay of side-effectful tools (`agno_agentos.py:53-54`).
- The tenant adapter (`TenantAwarePostgresDb`) guards every session/run/job method against the Run Registry before delegation (`src/atlas_eval/adapters/agno_tenant_db.py:50-102,115-218`), stamps job identity server-side on enqueue (`agno_tenant_db.py:222-237`: `user_id` = tenant, `deployment_id` = `tenant:worker`, `payload.tenant_id` overwritten), and fences foreign claims (`agno_tenant_db.py:239-283`): a claim of another tenant job is audited (`:285-309`) and requeued/failed through the framework primitive.
- Deployment affinity on claims is an Agno-native mechanism (`postgres.py:9125`) that the harness exploits by stamping jobs with `deployment_id` (`src/atlas_eval/t1_worker.py:246-265,349-370`) and claiming with the same stamp via `_claim_own_job` (`t1_worker.py:75-104`). Attribution: the *parameter* is Agno-native; the *stamp-and-poll discipline* is harness-provided.

### 2.4 Session / run persistence, recovery job, worker restart

- Session and run persistence is Agno-native (`AgentSession` and runs stored via `PostgresDb`; run completion stored by `cleanup_and_store`, `_run.py:666-671`; `persist_run_in_session` at `_run.py:6071+`), guarded tenant-side by `TenantAwarePostgresDb.upsert_session/upsert_run` (`agno_tenant_db.py:135-163`).
- Recovery on worker restart (T1 real path): the killed worker job goes stale and is swept terminal with `max_attempts=1` (`t1_controller.py:137-184`); the fresh worker verifies the original job is terminal-failed (`t1_worker.py:308-318`), reads framework-native persisted progress from the Agno session (`t1_worker.py:319-345`; `read_agno_session_progress` at `src/atlas_eval/t1_runtime.py:1151-1188`), then enqueues a NEW harness-provided recovery job referencing the original job/attempt (`t1_worker.py:349-376`) and re-runs only remaining steps (`t1_worker.py:382-398`).
- Queue/retry/recovery budget-reset risks:
  - The recovery job is a NEW `job_id` (`t1_worker.py:350-351`) — any budget bound to a job id would silently reset on recovery (Scenarios S4/S5). Budget binding must be run-scoped (`run_id` + tenant), resolved from the DB, and the recovery job may only create incremental reservations.
  - `claim_job` increments `attempt` (`postgres.py:9164`) and `retry_or_fail_job` requeues attempts (`postgres.py:9261-9270`) — attempt counters must never be interpreted as budget resets; they are fencing generations.
  - `release_job` gives an attempt back (`postgres.py:9289-9321`) — a budget must not be refunded because an attempt was given back (the attempt was never spent on work).
- Session-level duplication risk: after a kill mid-run the run row can remain RUNNING; the recovery worker re-runs remaining steps and step B may be re-executed (`t1_worker.py:382-394`, event `step_replayed`). A pre-tool budget reservation therefore needs a per-logical-tool idempotency key (run_id + step/tool + framework + attempt-scoped call identity), and settlements must be idempotent (Design section 6).

### 2.5 Unguarded model/tool paths (candidate B)

| # | Path | Evidence | Exposure |
|---|---|---|---|
| B-U1 | Model fallback chain | `_run.py:555-577`; `agno/models/fallback.py:225-260` | Wrapper must cover every fallback model |
| B-U2 | Model response cache hits | `base.py:696-702` | Settle as zero-cost; do not double count |
| B-U3 | HITL paused tool calls (`requires_confirmation`, `external_execution`) execute later on `continue_run` | `base.py:2489-2622`; `continue_run_dispatch` `_run.py:3313+` | Continuation legs execute tools outside the original claim; budget must gate the continuation execution too |
| B-U4 | `Agent.run`-level retry loop | `_run.py:426-440,728-738` | Retries re-reserve; DENY storms are audited and self-limiting |
| B-U5 | Async run path (`arun`/`astream`) | `_run.py:2713+`; `base.py:2677-2888` | Async tool/model guards required symmetric to sync |
| B-U6 | Teams / multi-agent delegation (`agno.team`, transfer tasks) | `agno/team/` package; not used by the harness today | If adopted, each member agent model/tool guards must share the run budget via a shared budget id |
| B-U7 | Direct tool callable invocation | Structural | T4-layered enforcement inside tools remains mandatory |

---

## 3. Capability attribution (do not mis-attribute harness controls)

| Capability | LangGraph-native | DeepAgents-native | Agno-native | Harness-provided | Database-enforced |
|---|---|---|---|---|---|
| Agent loop, model call, tool node | Yes (`langchain/agents/factory.py`, `langgraph/prebuilt/tool_node.py`) | Builds on it | Yes (`agno/agent/_run.py`, `agno/models/base.py`) | — | — |
| `wrap_model_call` / `wrap_tool_call` seams | Yes (middleware protocol) | Yes (middleware stack) | No | — | — |
| `tool_hooks` / `pre_hook` / `post_hook` seams | — | — | Yes (`agno/tools/function.py:1347-1353,2601-2644`) | — | — |
| Model-call middleware/hooks | (via middleware) | (via middleware) | No native seam in 3.3.2 — requires harness Model wrapper | wrapper = harness | — |
| Thread/session tenant scoping | — | — | — | `TenantScopedSaver` (`langgraph_tenant_checkpointer.py`), `TenantAwarePostgresDb` (`agno_tenant_db.py`) | RLS + FORCE RLS on harness tables (`src/atlas_eval/pg.py:54-58,622+`) |
| Durable queue claim/heartbeat/retry/sweep | — | — | Yes (`agno/db/postgres/postgres.py:9031-9460`, `agno/os/job_queue.py`) | job stamping + affinity discipline (`t1_worker.py:246-265`, `_claim_own_job:75-104`) | claim fencing via SQL (`postgres.py:9137-9168,9202-9287`) |
| Recovery job creation | — | — | queue accepts jobs | recovery job is harness-provided (`t1_worker.py:349-398`, audited `attribution="harness-provided"`) | — |
| Identity/auth (T4), approvals (T5), effects (T2) | — | — | — | `SecurityContext`, `AuthorizationService`, `ApprovalService`, `EffectService` | RLS/append-only/triggers (`pg.py:286-376,413-433,1832+`) |
| Run-registry resource bindings | — | — | — | `RunRegistry` (`run_registry.py:318-530`) | `runtime_state_bindings` table (`pg.py:622`) |
| Worker kill/restart orchestration | — | — | — | controller (`t1_controller.py:298-345`) + worker process model | crash markers table (`pg.py:273`) |
| Budget ledger / reservations / settlements | — | — | — | T6 harness (Design doc section 4) | proposed budget tables must adopt the same FORCE RLS/trigger discipline (P2-02) |

---

## 4. Findings register

Findings are numbered F-Axx (candidate A), F-Bxx (candidate B), F-Hxx (harness).
Each maps to one of the 12 required negative scenarios (S1..S12, defined in
`W2_RUNTIME_TEST_MATRIX.md` section 2).

| ID | Finding | Severity | Scenario | Evidence |
|---|---|---|---|---|
| F-A1 | Model-call budget guard must be DeepAgents middleware (`wrap_model_call`); no other seam wraps exactly one model call | design constraint | S1,S9 | `factory.py:1190-1216,1499-1546` |
| F-A2 | Tool-node DENY becomes an error tool message, not an abort; terminal exhaustion must be enforced at the model seam | design constraint | S12 | `tool_node.py:1045-1086`; `t1_worker.py:474-491` |
| F-A3 | Sub-agents bypass parent middleware; each spec needs its own guarded stack | High (future) | S3 | `subagents.py:623-678,1055,713-717` |
| F-A4 | Super-step replay after resume can repeat model calls; reservation/settlement keys must be logical-call-stable | High | S7,S8 | `t1_worker.py:162-175`; `t1_runtime.py:738-744,805-811` |
| F-A5 | Worker restart must re-resolve budget from DB by run_id; context is not checkpointed | High | S4,S5 | `t1_worker.py:427-451`; `run_registry.py:671` |
| F-A6 | Async middleware variants must be guarded symmetrically | Medium | S1,S9 | `factory.py:1113-1130,1218-1227` |
| F-B1 | No Agno-native model-call seam; guard = Model wrapper incl. fallback models | High | S1,S9 | `agno/agent/_run.py:552-577`; `agno/models/fallback.py:225-260` |
| F-B2 | Usage can be missing (scripted models, provider omissions); settlement needs estimate fallback + audit | High | S10 | `base.py:749-752`; `t1_runtime.py:1095-1148` |
| F-B3 | Run-level retry loop re-enters guards after any exception; DENY must be cheap, audited, and non-double-counting | Medium | S8 | `_run.py:426-440,728-738` |
| F-B4 | Recovery job is a new job_id; job-scoped budgets reset — binding must be run-scoped | High | S5 | `t1_worker.py:349-398` |
| F-B5 | Queue attempt counters are fencing, not budget; requeue/reclaim/release must not reset or refund budget | High | S4,S6,S8 | `postgres.py:9128-9168,9235-9287,9289-9321` |
| F-B6 | HITL continuation legs execute tools outside the original claim; guard must cover `continue_run` execution | Medium (future) | S12 | `base.py:2489-2622`; `_run.py:3313+` |
| F-B7 | Model response cache hits bypass provider calls; must not be double-settled | Medium | S8 | `base.py:696-702` |
| F-B8 | Foreign claims are fenced+audited; the reclaimed job is requeued with no budget mutation in the adapter (good) | Info | S6 | `agno_tenant_db.py:239-309` |
| F-H1 | Harness preflight stub path bypasses the runtime tool boundary; T6 evidence must use `t1_worker.py` | Medium | S2 | `worker_proc.py:199-209` vs `t1_runtime.py:569-715,963-1083` |
| F-H2 | `TenantAwarePostgresDb.enqueue_job` overwrites `payload.tenant_id` server-side; a budget reference inside job payload must be treated as a reference only, never as limits/owner claims | High | S1 | `agno_tenant_db.py:222-237` |
| F-H3 | Budget audit rows must follow the harness audit discipline (append-only, tenant-scoped, same-transaction) per P2-01 | High | all | `docs/t6/T5_P2_TO_T6_MAPPING.md`; `pg.py:413-433`; `run_registry.py:802` |
| F-H4 | Typed budget handles required (P2-03); model/tool args may carry references only | High | S1 | `docs/t6/T5_P2_TO_T6_MAPPING.md` P2-03 |

### Layering order must be preserved (hard constraint)

The unified runtime boundary for an effect-class tool is, in order:

1. L0 normalization + L4 resource source + L1-L6 authorization (T4) — `t1_runtime.py:260-350`.
2. Budget pre-tool reservation (T6; Design section 4).
3. Approval validation/consumption + effect PENDING claim in one transaction (T5/T2) — `t1_runtime.py:642-678` (A), `t1_runtime.py:1026-1056` (B).
4. Settlement after the service returns (`t1_runtime.py:683-712`, `:1061-1077`).

Budget reservation is placed BEFORE approval consumption so a budget DENY can never consume an approval (T5 invariant: consumption happens only inside the effect transaction; `docs/t5/T5_APPROVAL_CONTRACT.md` sections 2/8).
