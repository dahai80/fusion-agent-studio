## v0.19.23

Ships #900 (deterministic context pruning), #899 (structured handoff contracts), and #898 PR-A (ResearcherAgent) from the P2 KPI matrix (`architecture/core-research-1215.md`) and the Research-to-Deck pipeline (`architecture/intelligent-office-20260-1214.md`).

### Highlights
- **Deterministic context pruning** (`agent_runtime/context_pruner.py`): five non-LLM rules over `ctx.messages` history — stack-trace truncation (last 5 lines), repeated-error dedup, resolved-issue removal (error followed by success), boilerplate strip, log verbosity reduction (DEBUG/TRACE). Opt-in via `FUSION_CONTEXT_PRUNE=1`, per-node rule subset via `tool_params.prune_rules`. Never mutates the caller's list; reports cumulative `tokens_saved`.
- **Structured handoff contracts** (`agent_runtime/handoff_contracts.py`): pydantic v2 schemas for `product → architect → dev → qa → deploy` transitions. `HandoffChain.seal()` validates role exit and unconditionally recomputes the outbound hash; `HandoffChain.admit()` validates role entry plus cross-reference integrity (`prd_hash`/`arch_hash`/`code_hash`/`test_hash` must match the upstream artifact's outbound hash). Schema violations raise `HandoffValidationError` with structured field locs + messages for the role to correct.

### Behavior changes this release

| Area | Before | After |
|---|---|---|
| LLM history assembly | Raw `ctx.messages` concatenated into prompt | When `FUSION_CONTEXT_PRUNE=1`, history slice is pruned (5 deterministic rules) before prompt assembly; fresh system/user prompt never touched. Default behavior unchanged. |
| Role handoffs (product/architect/dev/qa/deploy) | Ad-hoc free-form payloads between role executors | `HandoffChain` seals/admit validataion with hash chaining; downstream receives only schema-validated input |
| Handoff schema violations | Silent payload drift | `HandoffValidationError` with field locs and mismatch details returned to the role for correction |
| ResearcherAgent (PR-A of #898) | No researcher module | `agent_runtime/researcher.py` provides locked source pool (R1..Rk), dual-mode prompts (full/gap), `_reconcile_dossier` deterministic citation guard; per-job registries prevent ref collisions across gap rounds |

**Claim registry**: CL-058..060 (`insight/claims-registry.md`).
