# v0.19.5

Patch release: operator-installable evolution-kept compaction prompt (#831) + fusion-harness 0.34 pin bump.

## What's in this release

- **Evolvable compaction summary prompt wired** (#831, PR #832): `kernel_wiring.build_compaction_config` reads `FUSION_COMPACTION_SUMMARY_INSTRUCTIONS` (env, same pattern as `FUSION_LIFECYCLE_JSONL_DIR`) and passes it through `CompactionConfig.summary_instructions` — the runtime installation point for prompts gated through the deterministic evolution loop (`evolve_prompt` + `oracle_score` + `compare_paired`, harness 0.34). Unset or empty = default config, byte-for-byte zero behavior change. No auto-load from EvolutionMemory: `EvolutionRecord` never carries prompt text (privacy rule); the operator installs the kept prompt explicitly.
- **fusion-harness pin** `>=0.32.0,<0.33` → `>=0.34.0,<0.35`: 0.34 ships the knob and the evolution kernel (EvolutionMemory, paired selection, prompt-evolution loop). Hook-event count-pin unchanged (28).

## Behavior changes this release

| domain | claim | evidence |
|---|---|---|
| compaction | operator-installable compaction prompt: FUSION_COMPACTION_SUMMARY_INSTRUCTIONS installs an evolution-kept summary prompt through CompactionConfig.summary_instructions; unset/empty = default config, zero behavior change (CL-010) | PR #832; `tests/test_issue_831_evolvable_summary_prompt.py` |
