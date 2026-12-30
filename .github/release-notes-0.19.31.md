PATCH RELEASE NOTE — v0.19.31 wheel exists on PyPI (published before #995 landed); v0.19.32 is the tagged release.

# v0.19.31

Patch release: an opt-in per-read stall budget keeps a fully-stalled LLM upstream from consuming the caller's entire outer wait.

## Fixes

- **#992 first-byte stall budget** (PR #993): `FusionMLXClient` sets `httpx.AsyncClient(timeout=FUSION_LLM_DEADLINE_S)` as a total deadline, so an upstream that accepts the connection but sends nothing (stalled model load, wedged worker) blocks the read until the full deadline is consumed — leaving the #649 retry ladder with zero budget and firing the caller's outer wait (e.g. cowork `FUSION_DECK_ROLE_TIMEOUT=900`) at exactly the same moment. Setting `FUSION_LLM_FIRST_BYTE_S` (> 0) now caps each read wait at that budget while the total deadline stays on connect/write/pool; a stalled first attempt errors fast and the retry ladder lands inside the outer wait. Default (unset/0/invalid) keeps the existing single-deadline behavior. Applied to both `chat()` and `chat_stream()`.

## Behavior changes this release

| Area | Before | After |
|------|--------|-------|
| `FUSION_LLM_FIRST_BYTE_S` | no such knob; a stalled upstream consumed the full deadline on every attempt | unset (default): unchanged; set > 0: each read wait capped at the budget, retries land inside the outer wait |

## Timeout contract

The outer caller wait must exceed `FUSION_LLM_DEADLINE_S × attempts`, otherwise even successful retries cannot complete before the caller gives up. Enable `FUSION_LLM_FIRST_BYTE_S` when upstreams can stall after connect (non-streaming first byte or a silent streaming gap); leave it unset when responses are known to have legitimately long silent gaps larger than the budget. Streaming-native transport (headers fast, per-token body) remains future work.

## Verification

- Full local non-e2e suite: 5,355 passed, 0 failed, 12 skipped; `ruff check agent_runtime tools server tests` clean.
- New `tests/test_issue_992_stall_deadline.py`: disabled-by-default, env-scoped `httpx.Timeout` shape, invalid-env fallback, stalled-first-attempt retry recovery well inside the outer wait, stream path shares the budget.
