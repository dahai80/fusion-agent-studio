## v0.19.22

Ships #895 — teams registry persistence across daemon restarts, plus an `env.health_check` latency fix.

### Highlights
- **Teams persistence**: per-team snapshot dirs (`definition.json` / `state.json` / `spend.json`) under `studio_home()/teams-state`, written atomically after every mutating `teams.*` RPC; the registry rebuilds lazily on the first `teams.*` call after a daemon restart — definitions, task boards, inboxes, lifecycle state and spend ledgers survive reboots.
- **Lead-loop checkpoints**: `TeamLead` checkpoints every round, so a crash mid-lead loses at most the current round; a final flush runs on lead teardown.
- **Fail-visible persistence policy**: when persistence is unavailable, mutating `teams.*` RPCs are refused with `reason_code=teams_persistence_failed` instead of silently running memory-only.
- **Spend reconciliation**: restore reconciles kernel `_member_spent` and the dispatcher spend ledger as max of both.
- **`env.health_check` latency fix**: single MLX probe (was two) and `trust_env=False` on the loopback probe so a system proxy cannot push the RPC past its deadline.

### Behavior changes this release

| Area | Before | After |
|---|---|---|
| Teams registry | Memory-only; daemon restart wiped definitions, boards, inboxes, spend | Persisted per-team snapshots; lazily restored on first `teams.*` RPC |
| Mutating `teams.*` RPCs with persistence unavailable | Ran memory-only, state lost on restart | Refused with `reason_code=teams_persistence_failed` (fail-visible) |
| `teams.disband` | Left no on-disk trace (nothing was written) | Removes the team's snapshot directory |
| `env.health_check` MLX probe | Two sequential probes; honored proxy env on loopback | Single probe with `trust_env=False`; faster and proxy-immune |

**Claim registry**: CL-057 (`insight/claims-registry.md`).
