# T2 Effect Protocol V1 — Freeze Proposal (Window 1, Phase 0)

Status: **FROZEN — Effect Protocol V1** (master-control review passed 2026-12-11; implementation commit: this merge; review evidence: canonical vectors 7/7, rejection matrix 6/6, full suite 27/27, pip check clean)
Baseline: `codex/t1-t6-evaluation-harness` @ `4ae0892`
Branch: `codex/t2-window1-protocol`
Scope: Effect Ledger core protocol ONLY. No DeepAgents/Agno wiring, no T2
crash experiment, no real supplier integration in this phase.

This document supersedes the semantics sections of
`docs/t2/T2_PROTOCOL.md` (that file remains as historical draft; runtime
integration guidance moves to `docs/t2/T2_RUNTIME_INTEGRATION_PLAN.md`).

---

## 1. Problem statement (from T2 Preflight, verdict
`T2_PREFLIGHT_PASSED_WITH_LIMITATIONS`)

| Finding | Source |
|---|---|
| Only `COMMITTED` implemented; no PENDING/UNKNOWN/REJECTED write paths or reconciliation loop | `src/atlas_eval/effect_ledger.py` |
| Three coexisting payload-hash definitions | `t1_scenario.sha`, `controller._sha256`, `security.canonical_payload_hash` |
| `EffectLedger.commit()` unconditionally calls `conn.commit()`, destroying outer transactions | `effect_ledger.py` (2 sites) |
| `effect_rejected` audit missing on the conflict path | `EffectLedger._assert_compatible` raises without audit |
| Second divergent effect implementation | `src/atlas_eval/store.py::EvaluationStore.record_effect` (SQLite) |
| Effect commit and audit are separate transactions; no unified service | `effect_ledger.py::_audit` |

---

## 2. Data model and migration (frozen)

### 2.1 `atlas_eval.effect_ledger` (ALTER, idempotent)

| Column | Type | Change | Purpose |
|---|---|---|---|
| `resource_id` | TEXT NOT NULL DEFAULT '' | ADD | Business-resource binding of the idempotency key |
| `owner_token` | TEXT NULL | ADD | UUID claim token of the current executor |
| `owner_expires_at` | TIMESTAMPTZ NULL | ADD | Claim TTL; enables expired-claim steal after worker death |
| `claim_epoch` | BIGINT NOT NULL DEFAULT 0 | ADD | Monotonic fencing token, +1 per claim/steal |

Existing rows are all `COMMITTED`; `resource_id` is best-effort backfilled
from the trailing `:`-segment of `idempotency_key` (rows that do not parse
keep `''`; binding checks only apply to rows written through
EffectService). Existing `UNIQUE (tenant_id, idempotency_key)` and
`effect_id` PK are unchanged.

New CHECK constraint, added `NOT VALID` then `VALIDATE CONSTRAINT`
(backfill guarantees all rows are valid):

```sql
ALTER TABLE atlas_eval.effect_ledger
  ADD CONSTRAINT effect_ledger_status_check
  CHECK (status IN ('PENDING','COMMITTED','UNKNOWN','REJECTED')) NOT VALID;
ALTER TABLE atlas_eval.effect_ledger VALIDATE CONSTRAINT effect_ledger_status_check;
```

### 2.2 `atlas_eval.simulated_effect_journal` (CREATE, idempotent)

```sql
CREATE TABLE IF NOT EXISTS atlas_eval.simulated_effect_journal(
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    effect_id      TEXT NOT NULL,
    tenant_id      TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    action         TEXT NOT NULL,
    payload_hash   TEXT NOT NULL,
    result_json    JSONB NOT NULL,
    committed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

This is the authoritative record of the SIMULATED business side effect and
the default reconciliation source. It is written by the simulated executor
between the claim commit (T1) and the terminal transition (T2) — the
intentional, observable consistency window that reconciliation exists to
close. Migration lives in `pg.py::ensure_harness_schema` (idempotent
`ADD COLUMN IF NOT EXISTS` / `CREATE TABLE IF NOT EXISTS` / DO-block guard
for the CHECK), so existing harness DBs upgrade in place; no data loss.

---

## 3. Canonical payload hash (frozen)

### 3.1 Single implementation

- Public name: `atlas_eval.effects.canonical_payload_hash`
  (implementation: `src/atlas_eval/effects/canonical.py`).
- All effect-ledger paths MUST call it. Convergence plan for existing
  definitions:
  - `security.canonical_payload_hash` -> delegates (byte-identical output
    for all current callers: same separators/ensure_ascii).
  - `controller._sha256` -> delegates (per-run config hashes change value
    but stay internally consistent; no frozen evidence depends on them).
  - `t1_scenario.sha` -> delegates. Historical T1 evidence files keep the
    hashes produced by the old function; new runs emit new values (tests
    assert determinism, not literals).
  - `store.py` SQLite `record_effect` keeps its storage role but its hash
    inputs must be produced by the canonical function (deprecation noted
    in §9).

### 3.2 Serialization rules

1. UTF-8 encoding of the canonical JSON string.
2. Dict keys: str only, sorted by Unicode code point (`sort_keys=True`).
3. Separators: `(",", ":")` — no whitespace. `ensure_ascii=False`.
4. `allow_nan=False`; NaN/+Inf/-Inf raise ValueError.
5. Accepted types: `None`, `bool`, `int`, `float` (finite), `str`,
   `list`, `dict` (str keys). Nesting depth <= 128.
6. **Rejected with TypeError (no silent conversion):** `Decimal`,
   `datetime`, `date`, `time`, `UUID`, `Enum`, `bytes`, `set`, `frozenset`,
   `tuple`, and every other type. Callers must normalize explicitly
   (e.g. ISO-8601 strings for timestamps).
7. Numeric semantics (frozen):
   - `int` vs `float` are DIFFERENT: `120` != `120.0`.
   - `bool` vs `int` are DIFFERENT: `true` != `1`.
   - `-0.0` is preserved and distinct from `0.0` and from `0`.
   - `Decimal` is never accepted; convert to `str` (exact) or to
     `int`/`float` (lossy) explicitly.
   - Floats serialize via shortest round-trip repr (JSON number syntax).
8. Hash = SHA-256 hexdigest (lowercase) of the UTF-8 bytes.

### 3.3 Frozen test vectors

| Payload (Python literal) | Canonical string | SHA-256 |
|---|---|---|
| `{"amount": 120.0, "order_id": "A-1001"}` | `{"amount":120.0,"order_id":"A-1001"}` | `8e3de560cde17f9704d516b2feb502ee7e48ba15c3eb11a9431248539f73aa2b` |
| `{"a": 1, "b": 2}` / `{"b": 2, "a": 1}` | `{"a":1,"b":2}` | `43258cff783fe7036d8a43033f830adfc60ec037382473548ac742b888292777` |
| `{"x": 120}` | `{"x":120}` | `d862c38528445aed3cbf5c8d0510714e3153929115759de5cfe6c3264c448f29` |
| `{"x": 120.0}` | `{"x":120.0}` | `4d6dcdcd6b5a690d9482295eb3ae09f704a13464251d3c06f3886db65b4ed103` |
| `{"x": True}` | `{"x":true}` | `9e4f189bf4079d1b6eb6446879866cd5f39c26880d4fb518f4e01cd1bbfe513e` |
| `{"x": 1}` | `{"x":1}` | `5041bf1f713df204784353e82f6a4a535931cb64f1f4b4a5aeaffcb720918b22` |
| `{"outer": {"z": 1, "y": 2}, "a": [3, 1]}` | `{"a":[3,1],"outer":{"y":2,"z":1}}` | `8859d93859f6209358f808a9771ab0d0a57e93ce001839b049536c8b7ce465eb` |
| `{"f": -0.0}` | `{"f":-0.0}` | `cbe63677919c1944999a18b63fdc939e97b906aa1d79f16f90c0c3fd899b0a95` |
| `{"n": None, "b": False, "s": "x"}` | `{"b":false,"n":null,"s":"x"}` | `1da24b05221fd2199bb2868b29be00ca26ba9cd9a4eab94b05812d4bd2e35643` |

Rejections (unit tests): `Decimal("1.5")`, `datetime.now()`, `UUID(...)`,
`b"bytes"`, `{"k": {1, 2}}` (set), `("a", "b")` (tuple), non-str dict key,
`float("nan")`, `float("inf")` -> TypeError/ValueError, never a hash.

---

## 4. Effect state machine (frozen)

### 4.1 Statuses and write conditions

| Status | Meaning | Written when |
|---|---|---|
| `PENDING` | Execution right acquired; effect not yet confirmed | Fresh claim (INSERT) or expired-claim steal; row carries `owner_token`, `claim_epoch`, `owner_expires_at` |
| `COMMITTED` | Business effect + reusable result durably recorded | Fenced transition PENDING->COMMITTED (executor success) or reconciliation confirmed_committed |
| `UNKNOWN` | Cannot confirm whether the effect happened; blind retry forbidden | Fenced transition PENDING->UNKNOWN (executor raised unexpected error, result unconfirmable, or fenced commit lost); reconciliation unconfirmed keeps UNKNOWN |
| `REJECTED` | Executor explicitly refused (business/protocol denial bound to key+payload) | Fenced transition PENDING->REJECTED when executor raises `EffectRejectedSignal`; replaying the same key+hash returns this record verbatim |

Protocol-level refusals (malformed key, caller `payload_hash` mismatch with
the canonical hash, cross-tenant access, same-key/different-payload
conflict) NEVER create or mutate rows; they raise before the claim and are
audited only.

### 4.2 Transition table (frozen; `None` = no row)

| From | To | Guard |
|---|---|---|
| None | PENDING | Fresh INSERT, ON CONFLICT DO NOTHING |
| PENDING | PENDING | Steal: only when `owner_expires_at < now()`; `claim_epoch + 1`, new `owner_token` |
| PENDING | COMMITTED | `owner_token` AND `claim_epoch` match (fenced UPDATE) |
| PENDING | REJECTED | owner token match, executor `EffectRejectedSignal` |
| PENDING | UNKNOWN | owner token match, executor failed / commit race lost |
| UNKNOWN | COMMITTED | reconciliation outcome `confirmed_committed` |
| UNKNOWN | PENDING | reconciliation outcome `confirmed_not_committed` AND `effect_executor` supplied in the SAME reconcile call (fresh claim, epoch + 1) |
| UNKNOWN | UNKNOWN | reconciliation outcome `unconfirmed` |
| COMMITTED | (terminal) | no transitions out |
| REJECTED | (terminal) | no transitions out (same key+hash replays the refusal record) |

Explicitly forbidden: generic UNKNOWN -> PENDING auto-retry; COMMITTED ->
anything; REJECTED -> anything; stealing a live (unexpired) claim;
transitioning without matching owner_token/claim_epoch.

### 4.3 Failure recovery, timeouts, worker death

- Claim TTL default 60 s (`claim_ttl_seconds`), enforced via
  `owner_expires_at`.
- Worker death before T2 leaves a PENDING row whose claim expires; any
  worker may then steal it (epoch + 1, audit `effect_reclaimed`) and
  re-execute. The dead worker cannot later write: its token/epoch no longer
  match (fencing, §6).
- Steal/transition UPDATEs run under a session `lock_timeout`
  (default 5 s); lock wait exhaustion raises `EffectLockTimeoutError`
  instead of blocking indefinitely.
- UNKNOWN is NEVER auto-retried; only reconciliation moves it (§5).

---

## 5. Reconciliation (frozen)

Loop: `UNKNOWN -> verify (read-only) -> resolve -> COMMITTED -> replay`.

1. Query the UNKNOWN row (by tenant + idempotency_key).
2. Run the verifier. Default verifier:
   `SimulatedJournalVerifier` — reads
   `atlas_eval.simulated_effect_journal` by `effect_id`.
   Future external-supplier adapters implement the same
   `EffectVerifier.verify(effect_row) -> VerificationOutcome` protocol,
   read-only, no mutation, no vendor API in Phase 0.
3. Outcomes:
   - `confirmed_committed(result)`: transition UNKNOWN -> COMMITTED,
     restore the verified result (T3, audit `effect_reconciled`). Later
     `execute_effect` replays it.
   - `confirmed_not_committed`: the ONLY legal re-execution path. Requires
     `effect_executor` in the same call; UNKNOWN -> PENDING (fresh claim),
     inline execution, fenced COMMITTED. Audits `effect_reconciled` then
     `effect_committed`. Without an executor the row stays UNKNOWN.
   - `unconfirmed`: row stays UNKNOWN (audit `effect_unknown`).
4. Reconciliation never silently mutates state; every transition writes an
   audit event and is idempotent (re-running on COMMITTED is a no-op
   returning the current state).

Safety boundaries: verifiers are read-only; reconciliation requires the
caller's principal tenant to match the row tenant; a verifier result of
`confirmed_committed` must include the exact persisted result JSON
(recovered result is validated against the stored `payload_hash` binding).

---

## 6. Idempotency key binding and concurrency (frozen)

### 6.1 Key binding

- Format: `{tenant_id}:{action}:{resource_id}` (default, generated by the
  harness in the run config and passed to tools; per-call random keys are
  forbidden).
- Scope: `UNIQUE (tenant_id, idempotency_key)`; tenant comes from
  `principal.tenant_id`, never from tool arguments.
- The row additionally stores `tenant_id`, `action`, `resource_id`,
  `run_id`, `payload_hash`. Replay requires action + payload_hash match;
  anything else is `effect_conflict` (refuse, no mutation).
- Retry of the same business operation = same key + same payload hash.
- A NEW business operation on the SAME resource requires a different
  `action` or an explicit distinct key; reusing a key with different
  payload is refused. Resource-id reuse alone never rebinds a key.
- Keys are stable across worker rebuilds and tool-call replays because they
  derive from (tenant, action, resource) config, not from call state.

### 6.2 Concurrency and fencing

- Fresh claim: `INSERT ... ON CONFLICT (tenant_id, idempotency_key)
  DO NOTHING` + rowcount; loser re-reads and applies §4.2 semantics
  (existing M2-proven mechanism).
- Same-key concurrent executors: exactly one PENDING claim; the other
  observes `EffectResult(status=PENDING)` and never executes its callback.
- Concurrent different payloads on one key: one winner; the loser's
  re-read hits the action/hash check -> EffectConflictError.
- Fencing token = `(owner_token UUID, claim_epoch BIGINT)`. All
  PENDING -> terminal transitions and the steal are conditional UPDATEs
  matching BOTH values; an expired worker's write matches 0 rows ->
  EffectConcurrencyError (caller re-reads).
- Agno durable-queue `max_attempts=1` remains run-level attribution
  fencing; effect-level duplication protection is the ledger's.

---

## 7. EffectService unified interface (frozen signatures)

```python
class EffectService:                      # atlas_eval.effects.EffectService
    def __init__(self, conn, *,
                 claim_ttl_seconds: float = 60.0,
                 lock_timeout_seconds: float = 5.0): ...

    def execute_effect(self, *, principal, run_id, action, resource_id,
                       payload: dict,
                       idempotency_key: str | None = None,
                       payload_hash: str | None = None,
                       effect_executor: EffectExecutor | None = None,
                       crash_hook: CrashHook | None = None,
                       operation_id: str | None = None,
                       claim_ttl_seconds: float | None = None) -> EffectResult: ...

    def reconcile(self, *, principal, idempotency_key,
                  verifier: EffectVerifier | None = None,
                  effect_executor: EffectExecutor | None = None) -> EffectResult: ...

    def lookup(self, *, principal, idempotency_key) -> EffectResult | None: ...
```

`EffectResult(effect_id, status, replayed, payload_hash, result,
operation_id, fencing_token, reconciled)`.
`EffectExecutor = Callable[[dict, EffectExecutionContext], dict]` — runs
strictly outside any open transaction, returns a JSON-serializable dict,
and MUST NOT touch ledger tables or commit. `crash_hook` is accepted only
when `ATLAS_EVAL_ALLOW_CRASH_HOOKS=1`; invocation points: `after_claim`,
`after_execute`, `before_terminal_commit`, `after_terminal_commit`.

### 7.1 Legacy compatibility

- `EffectLedger.commit(...)` keeps its signature and semantics
  (single-phase COMMITTED insert, `PayloadConflict` on mismatch,
  non-committed rows raise "manual reconciliation required") BUT loses its
  unconditional `conn.commit()`: the storage layer never commits. Callers
  to update in the implementation commit: `_preflight_child.task_effect_commit`,
  `worker_proc.main`, `t2_preflight.check_protocol_semantics`.
- Runtime wiring (execute_refund tools) is Phase 1 (windows 2/3) and is
  NOT part of this freeze.

### 7.2 Transaction design (frozen)

| Owner | Responsibility |
|---|---|
| Storage layer (`EffectLedger`) | Executes statements only; NEVER commits |
| `EffectService` | Owns exactly three phase transactions on its EXCLUSIVE connection: T1 = claim (INSERT/steal + audit), T2 = terminal transition (+ audit), T3 = each reconciliation transition (+ audit) |
| `effect_executor` | Runs between T1 and T2, outside all transactions |
| Caller application transaction | Must use a different connection; EffectService never commits foreign work (fixes the unconditional-commit defect) |

Phase commits are deliberate: the claim must be durable before the side
effect runs so that a crash produces a recoverable PENDING/UNKNOWN row, not
an invisible effect.

### 7.3 Exception taxonomy (frozen)

| Exception | Meaning | Row effect |
|---|---|---|
| `EffectError` | base | — |
| `EffectProtocolError` | malformed key, hash mismatch, cross-tenant | none (pre-claim) |
| `EffectConflictError` | same key bound to different action/hash | none (row untouched) |
| `EffectUnknownError` | row UNKNOWN; reconciliation required | none |
| `EffectLockTimeoutError` | lock wait exceeded on steal/transition | none |
| `EffectConcurrencyError` | fenced write lost token/epoch match | re-read required |
| `EffectRejectedSignal` | executor business refusal (raised INTO service) | PENDING -> REJECTED |
| `EffectExecutionError` | executor unexpected failure (original as `__cause__`) | PENDING -> UNKNOWN |

---

## 8. Audit event contract (frozen)

Events (append-only `atlas_eval.audit_events`): `effect_created` (claim),
`effect_committed`, `effect_replayed`, `effect_rejected`, `effect_unknown`,
`effect_reconciled`, `effect_conflict`, `effect_reclaimed` (steal).

Mandatory payload fields: `tenant_id`, `run_id`, `effect_id` (when a row
exists), `idempotency_key`, `action`, `resource_id`, `payload_hash`;
contextual: `operation_id`, `reason` / `outcome`, `claim_epoch`,
`from_status`, `to_status`. Forbidden in events: DSNs, credentials, tokens
(owner_token is internal and never logged), raw payloads beyond a bounded
summary.

---

## 9. Deprecations

- `store.py::EvaluationStore.record_effect` (SQLite) remains for legacy
  safety-primitive tests but is OUTSIDE the Effect Protocol; its hash
  inputs must be canonical, and new effect paths must not use it.
  Full retirement decision belongs to the master review.

---

## 10. Test requirements checklist (frozen; PG = real PostgreSQL)

| # | Scenario | Requirement | Existing coverage |
|---|---|---|---|
| 1 | New key + new payload | created -> COMMITTED | test_t2_preflight row 1 (PG) |
| 2 | Same key + same payload | replay original result | test_t2_preflight row 2 (PG) |
| 3 | Same key + different payload | refuse, no 2nd effect, audit effect_conflict | test_t2_preflight row 3 (PG) |
| 4 | Different key + same payload | separate effect | test_t2_preflight row 5 (PG) |
| 5 | PENDING state | observable, no execution | NEW (PG) |
| 6 | COMMITTED state | replay semantics | test_t2_preflight row 2 + NEW |
| 7 | UNKNOWN state | refuse blind retry | test_t2_preflight row 4 + NEW (service path) |
| 8 | UNKNOWN reconciliation | confirmed/not-committed/unconfirmed loop | NEW (PG) |
| 9 | Concurrent same key | exactly one effect (2 processes) | M2 preflight concurrency (PG) + NEW service-level |
| 10 | Concurrent different payload | one winner, loser conflict | M2 preflight conflict + NEW |
| 11 | Worker death + execution right recovery | expired claim steal | NEW (PG) |
| 12 | Fencing token | stale worker write rejected | NEW (PG) |
| 13 | Outer transaction rollback | storage layer never commits foreign txn | NEW (PG) |
| 14 | Hash cross-process consistency | canonical hash identical across processes | NEW (subprocess) |
| 15 | Result reuse full consistency | N replays -> identical result/effect_id | NEW (PG) |

Plus new pure tests: canonical vectors (§3.3), rejection matrix, state
machine table validation, executor contract (result JSON-serializable).

Acceptance gate: all 15 scenarios green on PostgreSQL; SQLite alone is
insufficient evidence for concurrency/fencing items.

---

## 11. Master review decisions (FROZEN 2026-12-11)

1. `t1_scenario.sha` convergence: APPROVED. New T1/T2 runs emit hashes from
   the canonical function; frozen evidence files are untouched and remain
   valid (tests assert determinism, not literals).
2. `store.py` retirement: APPROVED as documented in §9 — SQLite stays for
   legacy safety-primitive tests only; its hash inputs must be canonical;
   new effect paths must not use it.
3. Claim TTL 60 s / lock_timeout 5 s: APPROVED as defaults (configurable).
4. REJECTED persisted terminal state: APPROVED (same key+hash replays the
   refusal record verbatim).

## 12. Original open items for master review (archived)

1. Confirm convergence of `t1_scenario.sha` (changes hash values in NEW
   T1 runs; frozen evidence untouched).
2. Confirm `store.py` retirement plan.
3. Confirm claim TTL default (60 s) and lock_timeout (5 s).
4. Confirm REJECTED as persisted terminal state (vs audit-only).
