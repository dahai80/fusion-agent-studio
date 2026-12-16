## v0.19.24

Ships #903 (active-run control contract), #906 (evidence-driven correction), and #912 (persistent agents + skills RPC surface).

### Highlights

- **Active-run control contract** (`agent_runtime/active_run_control.py`): versioned cancel/drain/checkpoint/usage ledger (active-run.v1) with SQLite/WAL persistence. Fencing-token identity, monotonic event sequence, cumulative usage with exact/partial/unknown completeness. External-effect guard: intent-before-invoke, receipt-after-return, conservative `outcome_unknown` on crash/cancel ambiguity. `graph.cancel`/`graph.resume`/`graph.status` RPCs with real asyncio task cancellation, subprocess group termination, and checkpoint drain with deadline.
- **Evidence-driven correction** (`agent_runtime/evidence_correction.py`, `agent_runtime/correction_adapters.py`): replaces LLM retry-to-pass with single-pass advisory judgments. Durable bounded correction episodes with exact-candidate deterministic gates, append-only attempts, first-pass/cumulative usage tracking, `verify.correct`/`verify.episode`/`verify.revoke` RPCs. No correction result authorizes deployment.
- **Persistent agents + skills** (`agent_runtime/persistent_agents.py`, `agent_runtime/dispatchers/agents.py`, `agent_runtime/dispatchers/skills.py`): durable agent registry with SQLite persistence, global skill marketplace with ownership validation and restart persistence. 12 RPCs production-wired.

### Behavior changes this release

| Area | Before | After |
|---|---|---|
| Active execution cancel | `task.cancel` updated persisted status only | Cancels actual asyncio task, terminates subprocess groups, drains with deadline, persists resumable checkpoint |
| External-effect recovery | Crash after tool call left no record | Intent persisted before invoke, receipt after return; crash yields `outcome_unknown` with replay-safe recovery |
| Verification retry | LLM retried until pass | Single-pass advisory judgment; durable correction episodes with exact-candidate gates and budget limits |
| Agent registry | In-memory only | Persistent SQLite-backed registry surviving daemon restart |
| Skill discovery | Module-level constant dirs | Lazy `studio_home()` resolution; data-home guard compliant |
| Terminal subprocess | Default process group | `start_new_session=True` + `killpg` for clean cancellation |
| Fork snapshots | Included context-injection messages | Project instructions included; fork continuation preserves full conversation |

**Claim registry**: CL-061..063 (`insight/claims-registry.md`).
