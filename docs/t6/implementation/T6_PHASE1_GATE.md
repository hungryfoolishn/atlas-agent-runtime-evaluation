# T6 Phase 1 Gate

## Decision

**`ACCEPTED_WITH_LIMITATIONS`**

## Reason

- Budget protocol, PostgreSQL persistence, atomic reservation, idempotent usage, DeepAgents guards, Agno primary/fallback guards, tool guards and recovery binding are implemented.
- Cross-runtime integration and independent audit pass.
- Full regression passes: 344 passed, 4 skipped.
- Independent audit finds no P0/P1/P2; four P3 limitations remain.
- Token/cost metering is approximate; real provider billing claims are not supported.

## Authorization

- **Allowed:** separate T6 Formal Experiment Preflight / freeze work.
- **Not allowed:** T6 formal batch execution without that separate preflight.

## Blocking conditions for future formal run

1. Formal config must explicitly classify approximate dimensions.
2. No approximate result may be labeled `PROVIDER_REPORTED`.
3. Real provider usage/pricing must be added before real-cost claims.
4. Any new runtime path must re-enter budget guards.
