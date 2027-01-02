# v0.19.33

Patch release: bridge stream-cleanup process hygiene (#1010), researcher topical gap-mode retrieval (#1014), and maintenance release verification before formula refresh (#1012). Dependency floors relaxed: `agent-client-protocol>=0.12.1,<2.0.0` (#998) and `fusion-harness>=0.35.0,!=0.72.2,<0.78` (#999).

## Fixes

- **#1010 bridge stream cleanup** (PR #1015): cancelled fusion-code streams leaked child processes. Two gaps: (1) the child was spawned without a new session, so terminating the leader left descendants (e.g. helper `sleep` processes) running; (2) `proc.wait()` only completes once all pipe transports disconnect, so undrained stdout/stderr pipes blocked reaping even after SIGKILL. The bridge now spawns children with `start_new_session=True` and on cleanup kills the process group (`os.killpg(proc.pid, SIGKILL)` — valid because pgid equals the child pid by construction, even after the leader exits) and closes the pipe transports before awaiting `wait()`.
- **#1014 researcher retrieval** (PR #1014): researcher retrieval switched to topical gap-mode so derived topics drive what is retrieved, and derivation is guarded to format-only edits so derived fields cannot smuggle content changes.
- **#1012 maintenance verification** (PR #1012): the maintenance release path now verifies the published artifacts (PyPI simple index, Homebrew formula version) before the refresh step reports success, so a failed upload can no longer trigger a formula refresh for a version that never shipped.

## Behavior changes this release

| Area | Before | After |
|------|--------|-------|
| fusion-code stream cancel | descendants outlived the leader; `proc.wait()` could hang on undrained pipes | child spawned in its own session; cleanup kills the whole process group, closes pipe transports, then reaps with a bounded grace |
| researcher retrieval | retrieval not driven by topical gaps; derivation could alter content | topical gap-mode retrieval; derivation restricted to format-only fields |
| maintenance releases | formula refresh reported success even if the PyPI upload had failed | refresh only proceeds after published-artifact verification passes |

## Verification

- Release PR CI green: test×3, e2e, proof, mutation, formula, changes, validate.
- Post-release: daemon restarted on v0.19.33, `/health` reports the new version, UDS `ping` answers; team-execution live acceptance (#1000) executed against the running daemon.
