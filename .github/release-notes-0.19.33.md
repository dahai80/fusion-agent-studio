# v0.19.33

Maintenance patch release: bridge stream-cleanup process hygiene (#1010).

## Fixes

- **#1010 bridge stream cleanup** (PR #1015): cancelled fusion-code streams leaked child processes. Two gaps: (1) the child was spawned without a new session, so terminating the leader left descendants (e.g. helper `sleep` processes) running; (2) `proc.wait()` only completes once all pipe transports disconnect, so undrained stdout/stderr pipes blocked reaping even after SIGKILL. The bridge now spawns children with `start_new_session=True` and on cleanup kills the process group (`os.killpg(proc.pid, SIGKILL)` — valid because pgid equals the child pid by construction, even after the leader exits) and closes the pipe transports before awaiting `wait()`.

## Behavior changes this release

| Area | Before | After |
|------|--------|-------|
| fusion-code stream cancel | descendants outlived the leader; `proc.wait()` could hang on undrained pipes | child spawned in its own session; cleanup kills the whole process group, closes pipe transports, then reaps with a bounded grace |

## Verification

- Maintenance CI green on the maintenance PR and the branch tip: changes, test×3, proof×13, web, e2e, formula.
- Publish run gates on the reviewed maintenance tree (`ci/maintenance.py release`), verifies the PyPI upload byte-for-byte (`verify` job), then uploads release assets.
- Post-release: daemon restarted on v0.19.33, `/health` reports the new version, UDS `ping` answers.
