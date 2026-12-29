# v0.19.30

Patch release: research.adaptive now does real model work end to end, teams.register becomes declare-once, and trainer failure tests no longer touch a live service.

## Fixes

- **#985 research.adaptive runs through real chat** (PR #988): a fresh registered invocation could report five steps after zero model calls with an empty answer. Each run now uses transient per-run history, counts only completed turns, and fails visibly — empty responses, missing `finish_reason: "stop"`, malformed or unterminated streaming evidence all return `status: "error"` instead of a fake answer. `INSUFFICIENT` verdicts no longer match the `SUFFICIENT` substring. Synthesis is reserved within the step budget (minimum 4, default 10, cap 20). Opt-in KV branch hints (`FUSION_RESEARCH_KV_BRANCH=1`) ride loopback transports only.
- **#989 idempotent teams.register** (PR #990): identical re-register returns `ok` with `reregistered: true` and leaves the live team, spend ledger, task board, and persisted snapshot untouched — callers can treat registration as declare-once. A changed definition is rejected with `reason_code: "teams_definition_changed"` and a field-level diff. Restart + re-register lands on the idempotent path via the #895 restore.
- **#986 offline trainer failure tests** (PR #987): DPO failure-propagation tests inject a deterministic rejection at the trainer boundary; the dispatcher test awaits the scheduled task to its terminal error. Test-only.

## Behavior changes this release

| Area | Before | After |
|------|--------|-------|
| `research.adaptive` | simulated steps, empty answers surfaced as results | consumes real inference quota; steps = completed turns; incomplete generations fail the run |
| `teams.register` duplicate | `status: "error"` "team already registered" | identical → `ok` (`reregistered: true`); drifted → error with `diff` |
| `chat_stream` error frames | ignored (empty chunk yielded) | raise `RuntimeError("Upstream chat stream returned an error")` |

## Verification

- Full local non-e2e suite: 5,312 passed, 0 failed, 12 skipped; `ruff check agent_runtime tools server tests` clean.
- #985 additionally verified against a real Qwen3-8B-4bit engine through the authenticated test gateway (both stream modes, 26/26 token receipts matched).
