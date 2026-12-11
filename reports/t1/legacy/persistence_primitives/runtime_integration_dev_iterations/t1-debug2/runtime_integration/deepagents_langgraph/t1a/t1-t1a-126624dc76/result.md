# T1 runtime-integration run t1-t1a-126624dc76

- candidate: `deepagents_langgraph`; scenario: `t1a`; crash_point: `after_step_a_checkpoint`
- verdict: **FAIL**
- source: 279dd9d9623363ec960319aa30b04028d73ebe9f (dirty=True)
- worker1: pid=10344 exit=1 killed_properly=None
- state before recovery: {"exists": false}
- state after recovery: {"exists": false}
- recovery exit: None

## Assertions

- infra: FAIL: worker never reached crash marker (environment/infra fault)
