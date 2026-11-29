# v0.19.4

Patch release: two bug fixes — subagent privacy routing and kernel member token accounting.

## What's in this release

- **Privacy local-only loopback matching** (#827, PR #828): `SubagentRunner._enforce_privacy` compared base URLs by exact string equality while the codebase carries two default spellings of the same loopback endpoint (`localhost` vs `127.0.0.1`), so a fully local setup could silently swap the pinned model or fail closed with "no local model available". The local endpoint is now decided by parsed host loopback-ness (`localhost` / `127.0.0.1` / `::1` all count); non-loopback endpoints still fail closed.
- **Kernel member token accounting** (#826, PR #829): `make_studio_agent_fn` dropped `SubAgentReport.tokens_used`, so `teams.run_member` always reported `tokens_spent: 0` and session budget caps never saw kernel-run spend. The bridge now charges `session.record_turn(...)` with the report's tokens; `SubAgentReport` gains a `prompt_tokens` / `completion_tokens` breakdown surfaced in studio RPC payloads. Kernel-side breakdown in the `teams.run_member` payload is tracked upstream (fusion-harness#188).

## Behavior changes this release

| domain | claim | evidence |
|---|---|---|
| subagent | privacy local-only endpoint check: local endpoint decided by parsed host loopback-ness (localhost / 127.0.0.1 / ::1 all count), ending silent model substitution and spurious fail-closed dispatch on fully local setups (CL-008) | PR #828; `tests/test_issue_827_privacy_loopback.py` |
| teams | token accounting: kernel member runs charge the harness session, so teams.run_member returns real tokens_spent and budget caps bind on kernel-run members; SubAgentReport carries prompt/completion breakdown (CL-009) | PR #829; `tests/test_issue_826_tokens_charge.py` |
