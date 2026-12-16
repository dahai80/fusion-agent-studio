---
doc_id: fusion-agent-studio/guide/17-evidence-correction
product: fusion-agent-studio
class: platform
entry: service
doc_type: guide
title: {zh: Evidence-driven correction, en: Evidence-driven correction}
audience: engineer
status: draft
version: 0.19.23
updated: 2026-12-16
owner: "@dahai"
source_of_truth:
  - agent_runtime/evidence_correction.py
  - agent_runtime/correction_adapters.py
  - agent_runtime/dispatchers/planner.py
---

# Evidence-driven correction

Verification no longer retries an unchanged candidate until an LLM approves it. `verify.verify` and non-resident verify nodes make one advisory LLM call. Their judgment is `advisory_pass`, `advisory_fail`, or `inconclusive`; it never authorizes deployment.

Use a correction episode only after deterministic gate failure or an explicitly calibrated advisory review with provenance. A later model opinion cannot replace gate execution.

## Start an episode

Call `verify.correct` with the original candidate, exact-candidate original evidence, a correction `AgentGraph`, and registered gate tools:

```python
result = await rpc("verify.correct", {
    "task": "Repair the schema failure",
    "original_candidate": original_candidate,
    "original_usage": {"tokens": 120, "turns": 1},
    "original_evidence": [{
        "gate_id": "schema",
        "candidate_hash": original_sha256,
        "execution_ref": "gate-run-original",
        "passed": False,
        "required": True,
        "evidence_hash": original_evidence_sha256,
    }],
    "graph": correction_graph,
    "gates": {"schema": {"tool": "schema_check", "required": True}},
    "decisive_gates": ["schema"],
    "max_attempts": 2,
    "max_tokens": 8000,
    "max_turns": 8,
    "max_seconds": 120,
    "versions": {
        "prompt": "repair.v2",
        "policy": "gates.v1",
        "model": "configured-model",
        "adapter": "graph.v1",
    },
})
```

The correction graph receives JSON containing `task`, previous `candidate`, previous `evidence`, and `attempt_id`. It must return a JSON object with `candidate`, optional `tokens` and `turns`, and `side_effects_reconciled: true`. Unknown side effects stop the episode; no retry is allowed until reconciliation.

Graph execution uses the ordinary runtime checkpoint path. Every gate runs through `ToolFunnel` before its registered tool executes. Set `advisory_judge: true` only when an additional advisory review is needed; it is not a deployment gate.

For a calibrated advisory trigger without deterministic gate failure, supply `trigger`:

```json
{
  "source": "advisory_review",
  "calibrated": true,
  "review_ref": "review-17",
  "calibration_version": "calibration-v1",
  "confidence": 0.8
}
```

## Acceptance

`improved` requires an exact, new, unrepeated candidate; all required gate evidence bound to its hash; resolved decisive failures; no failing required gate; changed evidence; and no contradictory advisory judgment. Unchanged candidates, regressions, missing evidence, repeated candidates, and judge disagreement are not improvements.

Attempts stop on timeout, invalid or exhausted budgets, permission denial, unsafe action, unresolved side effects, or lease revoke. Original failure, every attempt, decisive attribution, execution references, evidence deltas, versions, usage, and stop reasons are durable. `first_pass_eligible` and `deployment_authorized` remain `false`; first-pass and cumulative usage remain separate.

Inspect or revoke an episode:

```python
episode = await rpc("verify.episode", {"episode_id": episode_id})
revoked = await rpc("verify.revoke", {"episode_id": episode_id})
```

Daemon startup stops in-flight episodes with `restart_requires_side_effect_reconciliation`; it never replays candidate actions. Revoking a terminal episode revokes its lease without rewriting its outcome.

## Verify-node configuration

Non-resident verify nodes accept the same fields under `tool_params.correction`, with `enabled: true` and `graph`. The VERIFY event metadata contains both the single-pass judgment and correction result. Resident review remains unchanged and does not start an episode.

MAST and self-reflection lessons remain provenance-bound shadow proposals. They cannot automatically change prompts, tools, permissions, or release policy.
