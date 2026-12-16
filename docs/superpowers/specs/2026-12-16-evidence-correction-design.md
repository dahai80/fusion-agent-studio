---
doc_id: fusion-agent-studio/guide/2026-12-16-evidence-correction-design
product: fusion-agent-studio
class: platform
entry: service
doc_type: guide
title: {zh: Evidence-Driven Correction Design, en: Evidence-Driven Correction Design}
audience: engineer
status: draft
version: 0.19.23
updated: 2026-12-16
owner: "@dahai"
source_of_truth:
  - agent_runtime/evidence_correction.py
  - docs/superpowers/specs/2026-12-16-evidence-correction-design.md
---

# Evidence-Driven Correction Design

Issue: [#906](https://github.com/dahai80/fusion-agent-studio/issues/906)

## Intent and constraints

Stop treating a later favorable LLM judgment as proof that an unchanged candidate passed. A correction episode must be bounded, durable, and accepted only when its exact new candidate supplies changed deterministic evidence that resolves the prior failure without regressing required gates.

All correction work remains on ordinary `AgentRuntime`, registered-tool, `ToolFunnel`, permission, checkpoint, and outbox paths. No direct shell path, deployment authorization, prompt/tool/policy self-edit, or real-model test is added here. Resident review, adversarial voting, MAST, and self-reflection outputs remain advisory provenance.

## Approaches

1. Keep retrying judgments and add more metadata. Rejected: unchanged output can still pass and evidence remains unbound.
2. Put an independent shell-based repair loop beside the runtime. Rejected: duplicates admission, checkpoint, and side-effect controls.
3. Chosen: make `VerificationEngine` one-call advisory judgment, then add an episode engine driven by deterministic gate evidence and explicit candidate-producing adapters. Production adapters use graph re-entry; gates use normal registered tools.

## Contract

An episode is append-only. Its first attempt preserves original failure, hash, decisive failure attribution/confidence, before-gate references, versions, and first-pass/cumulative usage snapshots. Every subsequent attempt has a unique attempt ID and candidate hash, plus after-gate references and evidence delta. Every correction sets `first_pass_eligible=false`.

`CorrectionBudget` bounds attempts, tokens, turns, and wall time. `CorrectionPolicy` records prompt, policy, model, adapter, and calibration versions. Lease revoke, permission denial, unsafe action, budget exhaustion, unresolved side effects, missing evidence, unchanged/repeated candidates, gate regression, and judge disagreement have explicit non-improved outcomes. Timeout and restart preserve the in-flight attempt for reconciliation; no duplicate candidate action occurs after recovery.

A candidate is `improved` only when its hash differs, was not tried before, every required gate ran against its exact hash, prior decisive gates now pass, all required gates remain non-regressed, evidence changed, and no advisory judge contradicts the deterministic result. `improved` never authorizes release or deployment.

## Integration

`AgentStore` gains migration-v6 episode/attempt/lease records and append-only attempt/reconcile/revoke methods. `EvidenceCorrectionEngine` owns validation and persistence transitions; it consumes candidate and gate adapters, never raw tool calls. `AgentRuntime` supplies production adapters through graph execution and `ToolFunnel`. Verify nodes and `verify.correct`/`verify.episode`/`verify.revoke` use this engine; legacy `verify.verify` stays one-call advisory.

Startup reconciles in-flight episodes as stopped pending explicit side-effect reconciliation. A revoked or expired lease blocks another attempt even if an adapter returns. Recovery never marks an attempt improved without complete exact-candidate evidence.

## Completion boundary

This branch proves behavior with mocked gateways and real local deterministic test tools, including restart and revoke drills. Loaded-model no-repair/repair comparison remains a separate main-thread acceptance run because this task must not use GPU inference.
