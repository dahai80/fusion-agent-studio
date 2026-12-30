# v0.19.32

Patch release: editor patch-role salvage for malformed LLM output, plus the #992 first-byte stall budget. The 0.19.31 wheel was published to PyPI before #995 landed on main; v0.19.32 is the tagged release carrying both fixes.

## Fixes

- **#995 patch-role op salvage** (PR #995): the deck patcher LLM returned malformed operations (unknown op kinds, missing payloads) and `PATCH_OPS_ADAPTER.validate_python` on the whole list raised a 17-error `ValidationError`, crashing the patch role and failing the entire deck run (`FAILED_SAFE`). Each op is now validated individually: valid ops are salvaged, invalid ones are dropped with a warning. An empty salvage result still returns cleanly so the orchestrator's own fallbacks stay in control.
- **#992 first-byte stall budget** (PR #993): opt-in `FUSION_LLM_FIRST_BYTE_S` caps each read wait while the total deadline stays on connect/write/pool, so a fully-stalled upstream (accepts connection, sends nothing) no longer consumes the caller's entire outer wait and the #649 retry ladder lands inside it. Default (unset/0/invalid) keeps single-deadline behavior.

## Behavior changes this release

| Area | Before | After |
|------|--------|-------|
| patch-role malformed ops | whole-list validation raised, role crashed, deck run `FAILED_SAFE` | per-op salvage: valid ops applied, invalid dropped with warning, empty result returns cleanly |
| `FUSION_LLM_FIRST_BYTE_S` | no such knob; a stalled upstream consumed the full deadline on every attempt | unset (default): unchanged; set > 0: each read wait capped at the budget, retries land inside the outer wait |

## Timeout contract

The outer caller wait must exceed `FUSION_LLM_DEADLINE_S × attempts`, otherwise even successful retries cannot complete before the caller gives up. Enable `FUSION_LLM_FIRST_BYTE_S` when upstreams can stall after connect (non-streaming first byte or a silent streaming gap); leave it unset when responses are known to have legitimately long silent gaps larger than the budget. Streaming-native transport (headers fast, per-token body) remains future work.

## Verification

- Full local non-e2e suite: 5,355 passed, 0 failed, 12 skipped; `ruff check agent_runtime tools server tests` clean.
- Release PR CI green: test×3, e2e, proof, mutation, formula, changes, validate.
