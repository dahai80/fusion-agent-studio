# v0.19.29

Patch release: role-output truncation semantics, dependency pin repairs, editor hardening follow-through.

## Behavior changes this release

| Area | Before | After |
|---|---|---|
| Role runs (issues #965/#966) | Truncated role output surfaced as `MODEL_OUTPUT_INVALID` / "Model output is not valid JSON" after a futile resample | `finish_reason=length` raises `MODEL_OUTPUT_TRUNCATED` naming the `FUSION_AGENT_STUDIO_ROLE_MAX_TOKENS` knob; resample is skipped for truncated responses |
| Stop evidence (issue #964) | Fresh installs resolved fusion-harness 0.70.3 (pin `<0.71`), `fusion_harness.cas_gate` missing, stop evidence degraded to local-only | Pin `<0.77,!=0.72.2` resolves 0.76.0 with cas_gate; harness stop-evidence journaling active on fresh installs. 0.72.2 stays excluded (audit 2026-12-21) |
| JSON repair (follows #966) | Repair pass silently skipped when `json-repair` was not installed | `json-repair` is a declared dependency |
| Editor role (#966) | No body-field schema in the section-author prompt; strict parse only | Per-layout body schema (9 layouts, compiler-validated field names) + json_repair fallback before `MODEL_OUTPUT_INVALID` |

## Fixes

- #964: fusion-harness ceiling `<0.71` → `<0.77,!=0.72.2` (CL-080)
- #965: truncation-aware role errors + `FUSION_AGENT_STUDIO_ROLE_MAX_TOKENS` knob documented (CL-079); knob shipped in 0.19.28 via #966
- json-repair dependency declared (CL-081)
- #966: editor per-layout body schema prompt + tolerant JSON parsing

## Verification

- Full non-e2e suite green in two environments: shared venv (5274 passed) and a clean venv resolving harness 0.76.0 from PyPI (5242 passed, 0 real failures)
- New tests: `tests/test_issue_965_role_max_tokens.py` (RED-first), pin-contract tests `test_issue_682_harness_pin.py` / `test_issue_926_harness_gates_compat.py` updated
- ruff clean; PR #967 CI all green
