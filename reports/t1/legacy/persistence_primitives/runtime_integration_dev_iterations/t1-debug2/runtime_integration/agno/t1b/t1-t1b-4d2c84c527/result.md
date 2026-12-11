# T1 runtime-integration run t1-t1b-4d2c84c527

- candidate: `agno`; scenario: `t1b`; crash_point: `during_step_b`
- verdict: **FAIL**
- source: 279dd9d9623363ec960319aa30b04028d73ebe9f (dirty=True)
- worker1: pid=23244 exit=0 killed_properly=None
- state before recovery: {"exists": false}
- state after recovery: {"exists": false}
- recovery exit: None

## Assertions

- infra: FAIL: worker never reached crash marker (environment/infra fault)
