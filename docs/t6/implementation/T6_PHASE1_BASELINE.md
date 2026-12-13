# T6 Phase 1 Baseline

- Base SHA: `0cc5bf17071754901fc571385ceec7c3b466c6dd`
- Branch: `codex/t1-t6-evaluation-harness`
- Working tree at baseline creation: clean after restoring pytest-mutated preflight reports
- T6 Preflight report SHA: `0cc5bf1`
- T6 contract bundle SHA: `fc15167`
- T1-T5 latest accepted baseline: `7434e00` (T5 final) and subsequent T6 preflight-only docs
- PostgreSQL 16.16
- Python 3.11.9
- psycopg 3.3.10
- langgraph 1.3.1
- deepagents 0.7.47
- agno 3.3.2
- Full regression at baseline: `274 passed, 4 skipped` (4 skips are PG-backed committed-run evidence tests)
- CI status: no CI execution available locally; results are from local full suite
- Runtime/test code: unchanged at baseline
- Authorization: Phase 1 implementation approved; T6 formal experiment not approved
