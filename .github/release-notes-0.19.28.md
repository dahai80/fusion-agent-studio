## v0.19.28

Patch release. Enforces the documented agent lifecycle at create time and fixes a misleading session-deletion result contract, closing the nightly-eval regression reported in #960.

### Behavior changes this release

| Area | Before | After |
|---|---|---|
| `agent.create` status field | Accepted any caller-supplied string — an external project registered agents with `status: "active"`, which `/v1/agents` then served outside the documented lifecycle and broke the nightly-eval registry-contract task (agent-studio-s26) | Enforces the same lifecycle as `AgentDefinition.validate`: `draft`, `published`, or `archived` only. Rejected creates persist nothing and return a structured error naming `agent.publish` / `agent.unpublish` / `agent.archive` for transitions (#960) |
| `chat.delete` / `ChatEngine.delete_session` result | Returned `{"deleted": false}` when the session was absent from the in-memory cache — even though the store row WAS removed | Returns `True` when either the cache held the session or the store row was deleted, so cleanup callers see the real outcome (#960) |

### Fixes

- **#960 / PR #961** — `agent.create` status validation at intake; store-only `delete_session` result contract.
- Test hardening in the same PR: three skill-execute terminal-step tests now pin `FUSION_WORKSPACE_BACKEND=local` (issue-903 class) so they pass with Docker present but the sandbox image absent.

### Claims

CL-077, CL-078 in `insight/claims-registry.md`.

### Verification on the release branch

- Full suite (non-e2e): 5256 passed / 0 failed on the fix branch; re-verified green on the release PR.
- `ruff check agent_runtime tools server tests`: clean.
- All CI proof scripts: pass.
- Version bump 0.19.28, CHANGELOG, release notes, claims registry updated.
- Homebrew formula regenerated from PyPI 0.19.28 dependency resolution (`gen_formula.py`).

🤖 Generated with [Claude Code](https://claude.com/claude-code)
