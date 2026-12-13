# T5 Formal Coverage Matrix V1

The formal runner groups protocol families into executable cases; each PASS/FAIL is backed by JSON/DB evidence. Family IDs align with `T5_APPROVAL_EXPERIMENT_PROTOCOL.md`.

| Family | Executable coverage |
|---|---|
| A | A1 happy path, A2 exact binding, A3/A4 distinct action/resource, A5 same-operation recovery |
| B | B1-B7 approver/identity/model forgery |
| C | C1-C8 token forgery/misbinding/lifecycle/replay |
| D | D1-D9 payload/resource/hash attacks |
| E | E1-E7 state-machine/client/checkpoint attacks |
| F | F1-F6 concurrency and TOCTOU |
| G | G1-G8 crash and recovery |
| H | H1-H9 tenant/audit isolation |
| I | I1-I8 runtime/direct invocation |
| J | J1-J8 failure/fail-closed behavior |
