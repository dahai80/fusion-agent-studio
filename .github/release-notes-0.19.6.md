# v0.19.6

Patch release: evolution driver for prompt self-improvement rounds (#834).

## What's in this release

- **Evolution driver** (PR #834): generic propose -> score -> gate -> record loop over any component's prompt, closing the loop opened by #831/#832 (operator-installed kept prompt). `run_round()` takes injected `propose`/`execute` callables — zero model calls in scoring/gating; the CLI (`python -m agent_runtime.evolution_driver --fixtures ... --component ...`) wires them to the MLX endpoint. Gate: fusion-harness `compare_paired` with `stat`/`trim_frac` pass-through (feature-detected — falls back to the gate's implicit mean on harness releases without #193). Oracle: deterministic marker/rule containment scorer (verbatim / fuzzy). Every round appends a verdict-gated `EvolutionRecord`; a keep prints the winning prompt (`KEPT_PROMPT_BEGIN/END`) for explicit operator install via `FUSION_COMPACTION_SUMMARY_INSTRUCTIONS` — never auto-loaded (privacy rule).

## Behavior changes this release

| domain | claim | evidence |
|---|---|---|
| evolution | prompt self-improvement driver: `python -m agent_runtime.evolution_driver` (and `run_round()`) runs propose -> score -> gate -> record over any component prompt with zero model calls in scoring/gating; kept prompts are printed for explicit operator install, never auto-loaded (CL-011) | PR #834; `tests/test_evolution_driver.py` |
