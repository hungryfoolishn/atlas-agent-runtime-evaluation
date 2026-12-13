# T6 Metering Measurement Protocol V1

Status: Formal preflight freeze for future formal experiments. No metering result is reported in this document.

## 1. Confidence classes

| Class | Admission rule | Required evidence | Formal use |
|---|---|---|---|
| `PROVIDER_REPORTED` | Provider response supplies complete usage and mapping is verified by the harness. | Raw provider usage fields, mapped total, source metadata, `approximate=false`. | Counts as exact provider usage. |
| `ESTIMATED` | Provider usage missing/incomplete and harness applies a frozen floor estimate. | Estimate method, estimate value, `measurement_source`, `approximate=true`. | Counts as accounting only; never claims token accuracy. |
| `UNKNOWN` | Outcome cannot be confirmed after dispatch/interruption/lost report. | Reservation remains held; reason and crash/outcome evidence recorded. | Does not count as successful metering. |
| `NOT_VERIFIABLE` (Cost) | No real price catalog / provider cost source. | Cost fields absent or `NOT_VERIFIABLE`. | No real-cost claim or ranking. |

## 2. Rules

1. `UNKNOWN` must never be settled as zero.
2. `ESTIMATED` must never be relabeled `PROVIDER_REPORTED`.
3. Partial usage must not be silently treated as complete provider usage.
4. Provider failure after possible dispatch must move to `UNKNOWN` or conservative estimate, never zero.
5. Metering persistence failure must fail closed and retain the hold.
6. Streaming accounting must count one logical provider call exactly once. Current implementation does not satisfy this (`T6FP-W3-004`).
7. Distinct model invocations must have distinct stable identities even when message count/token usage is identical. Current Agno implementation does not satisfy this (`T6FP-W3-001`).
8. No price catalog exists; therefore `Cost Accuracy = NOT_VERIFIABLE`.

## 3. Required evidence per usage event

- `tenant_id`, `run_id`, `operation_id`, `reservation_id`, `usage_id`.
- Dimension and model/tool identity.
- `measurement_source`.
- `approximate` flag.
- Estimated / actual amounts.
- Input/output/total tokens when available.
- Price version, if and only if a real frozen catalog exists.
- Audit event reference.

## 4. Formal reporting separation

Formal experiment results must report:

1. Count and amount by confidence class.
2. Enforcement PASS/FAIL separately from metering accuracy.
3. UNKNOWN recovery outcome: reconciled consumed, reconciled not-executed, swept conservative, still unknown.
4. Cost availability: `NOT_VERIFIABLE` until a price catalog and provider source are frozen.

## 5. Current gaps blocking formal claims

| Finding | Effect |
|---|---|
| `T6FP-W3-001` | Distinct same-count Agno calls may be conflated; metering completeness is not provable. |
| `T6FP-W3-004` | Streaming usage is double-counted; streaming-mode formal results would be invalid. |
| `T6FP-W3-002/003` | Malformed/partial usage handling lacks precise classification. |
| `T6FP-W3-006` | Cost remains interface-only and `NOT_VERIFIABLE`. |
| `T6FP-W1-003` | Post-estimate usage may exceed limit with only admission-time protection. |

## 6. Formal experiment implication

Streaming, same-count invocation, malformed/partial usage and real-cost groups must be marked `BLOCKED` or `LIMITED` until remediation. They must not be reported as PASS by inference.
