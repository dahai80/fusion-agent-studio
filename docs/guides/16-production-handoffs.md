---
doc_id: fusion-agent-studio/guide/16-production-handoffs
product: fusion-agent-studio
class: platform
entry: service
doc_type: guide
title: {zh: 生产环境五角色交付, en: Production Five-Role Handoffs}
audience: operator
status: stable
version: 0.19.23
updated: 2026-12-16
owner: "@dahai"
source_of_truth:
  - docs/guides/16-production-handoffs.md
  - agent_runtime/role_orchestrator.py
  - agent_runtime/handoff_contracts.py
---

# Production five-role handoffs

`AgentRuntime.create_role_orchestrator()` runs the `product`, `architect`, `dev`, `qa`, and `deploy` role graphs through the existing runtime. Each graph uses the configured LLM/tool funnels, permission engine, checkpoints, and trajectory writer. There is no separate execution engine or feature flag.

## Attach role graphs

```python
roles = ("product", "architect", "dev", "qa", "deploy")
orchestrator = runtime.create_role_orchestrator(
    {role: build_role_graph(role) for role in roles},
    gate_provider=harness_gate_provider,
)

for revision, role in enumerate(roles, start=1):
    await orchestrator.run_role(
        role=role,
        order_id="order-42",
        operation_key="delivery-1",
        execution_id="exec-42",
        candidate_revision=revision,
        gate_ids=["verify_qa_001"] if role == "qa" else None,
    )
```

Every role graph must return one JSON object matching the corresponding contract in `agent_runtime/handoff_contracts.py`. Invalid JSON, runtime errors, missing output, schema violations, wrong upstream hashes, stale revisions, and missing evidence reject the transition.

## Deterministic gate evidence

For production authorization, pass a `GateEvidenceProvider` to `create_role_orchestrator()` (or directly to `RoleOrchestrator`). Its `gate_execution_ids(order_id, role, candidate_hash)` method must return the harness execution IDs for that exact sealed QA candidate. If the caller also supplies `gate_ids`, both lists must match exactly.

The provider is mandatory for runtime-created orchestrators. Caller-supplied IDs are assertions only: they never replace provider evidence. Provider and caller IDs must be nonblank, unique strings and match exactly.

Deployment inherits the gate IDs from its immediate upstream QA attempt. Explicit deploy gate IDs are accepted only when they match that QA evidence. A model-reported `pass_rate` is never sufficient by itself.

One `RoleOrchestrator` instance is bound to exactly one `order_id`; cross-order calls are rejected. Create one orchestrator per order. The handoff envelope records `handoff.v2` / `five-role.v2`, order, operation, execution, unique attempt, candidate revision, upstream attempt/hash, and gate execution IDs. Correction runs require a greater `attempt_index`. When `candidate_revision` is omitted, the next revision is the maximum across all attempts plus one. A corrected role retires its old descendant chain from active state, but every sealed attempt remains in immutable history for replay and audit.

## Persistence and recovery

With the runtime factory, admitted, sealed, and rejected transitions checkpoint automatically under the execution ID. Production recovery reattaches the same runtime surfaces before accepting another role execution:

```python
restored = runtime.restore_role_orchestrator(
    {role: build_role_graph(role) for role in roles},
    execution_id="exec-42",
    gate_provider=harness_gate_provider,
)
```

For persistence-only replay, manual restore is also available:

```python
orchestrator.persist(store, session_id="exec-42")
restored = RoleOrchestrator.restore(store, session_id="exec-42")
```

Restore recomputes artifact and candidate hashes, validates upstream links and revisions, and checks gate continuity. Unknown schema/contract versions and tampered snapshots raise `HandoffValidationError`; recovery never silently skips validation. Rejected transitions remain in the replayed transition log.
