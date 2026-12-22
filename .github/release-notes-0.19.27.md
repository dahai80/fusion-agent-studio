## v0.19.27

Patch release. Lands the core-boundary audit repairs, a UDS-aware daemon lifecycle fix, and a test-isolation repair on top of v0.19.26.

### Behavior changes this release

| Area | Before | After |
|---|---|---|
| `start.sh start` | Returned success when the daemon process was alive, even with a missing or unresponsive UDS socket | Early-exit now gates on `is_healthy` (process AND socket); process-only state triggers stop+start so supervisor recovery actually restores consumer-facing readiness (#957) |
| Supervisor liveness probe | Supervisor had to call `daemon.status` (which exposes `ws_token` and other secrets) to learn active-session count | New `daemon.active_sessions` RPC returns exactly `{"active_sessions": <int>}` — no `ws_token`, no `api_key`, no socket metadata. Allowlisted pre-auth alongside `ping`/`daemon.ping` on the peer-uid-verified UDS control plane only (#957) |
| Dashboard budget alerts | Read an awaitable or a nonexistent field (AS-001) | Read the resolved value |
| Run budget | Double-counted reasoning tokens (AS-002) | Reasoning tokens counted once |
| Team quota | Skipped enforcement when the key had no individual cap (GW-004) | Team quota always enforced |
| Cron dispatch failures | Did not record failed execution history or bump the retry counter (AS-004) | Failed execution history preserved, retry counter incremented, failure callback fired |
| TaskExecutor wait cap | Emitted false cancellation and released capacity early (AS-005) | Waits correctly, no spurious cancel or capacity leak |
| Subagent cancellation | Did not drain its runner; shutdown raced (AS-006) | Cancellation drains the runner, shutdown waits for it |
| `test_issue_943_send_member_hint` | Failed only in the single-process coverage job because a stale `pair` team from another test file leaked into the fixture (PR #956) | Fixture pins `FUSION_AGENT_STUDIO_HOME` to a `tmp_path`, matching the existing pattern |

### Fixes

- **#957 / PR #958** — UDS-aware `start.sh` lifecycle + `daemon.active_sessions` count-only probe. Refs `dahai80/fusion-supervisor#232`.
- **#956 / PR #956** — Isolate `studio_home` for issue-943 team send tests.
- **#955 / PR #955** — Core-boundary audit repairs (AS-001/AS-002/AS-004/AS-005/AS-006, GW-004, TEST-002).

### Claims

CL-074, CL-075, CL-076 in `insight/claims-registry.md`.

### Verification on the release branch

- Full suite (non-e2e): green on the release PR.
- `ruff check agent_runtime tools server tests`: clean.
- All 13 CI proof scripts: pass.
- `bash -n start.sh`: syntax OK.
- Version bump 0.19.27, CHANGELOG, release notes, claims registry updated.
- Homebrew formula regenerated from PyPI 0.19.27 dependency resolution (`gen_formula.py`).

🤖 Generated with [Claude Code](https://claude.com/claude-code)
