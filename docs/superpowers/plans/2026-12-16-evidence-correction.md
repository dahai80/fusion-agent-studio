---
doc_id: fusion-agent-studio/guide/2026-12-16-evidence-correction-plan
product: fusion-agent-studio
class: platform
entry: service
doc_type: guide
title: {zh: Evidence Correction Implementation Plan, en: Evidence Correction Implementation Plan}
audience: engineer
status: draft
version: 0.19.23
updated: 2026-12-16
owner: "@dahai"
source_of_truth:
  - docs/superpowers/plans/2026-12-16-evidence-correction.md
  - docs/superpowers/specs/2026-12-16-evidence-correction-design.md
---

# Evidence Correction Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace LLM retry-to-pass with durable, bounded correction episodes accepted only by exact-candidate deterministic evidence.

**Architecture:** Single-pass advisory verification feeds an episode engine. Graph and registered-tool adapters preserve production funnels/checkpoints; SQLite preserves append-only evidence, usage, leases, and terminal outcomes.

**Tech Stack:** Python 3.12, asyncio, SQLite, pytest, existing AgentRuntime/ToolFunnel.

**Spec:** `docs/superpowers/specs/2026-12-16-evidence-correction-design.md`; issue #906.

## Global Constraints

English code/comments/docs; no new docstrings; four-space indentation; logging on operational paths. No direct shell execution or model inference in this branch. Never merge first-pass or cumulative usage snapshots.

## Review Focus

- Invalid/partial gateway usage cannot evade token budget: test in Task 2.
- Recovery after candidate action must reconcile side effects before retry: test in Task 2.
- Revocation during a candidate action cannot accept its result: test in Task 2.
- Advisory pass cannot compensate missing/failing deterministic evidence: test in Task 1.
- Legacy callers cannot still request repeated judgments: tests in Task 3.

### Task 1: Single-pass judgment and episode acceptance

**Files:** `agent_runtime/verifier.py`, `agent_runtime/evidence_correction.py`, `tests/test_verifier.py`, `tests/test_issue_906_evidence_correction.py`.

- [ ] Replace retry-to-pass tests with assertions of one gateway call and `advisory_pass`/`advisory_fail`/`inconclusive`.
- [ ] Write failing episode tests for unchanged judge flip, judge false-positive/negative, fixed candidate with regression, repeated candidate, missing gate, and valid improvement.
- [ ] Run new tests and observe failures before product changes.
- [ ] Implement deterministic hash/evidence models and one-call verification.
- [ ] Implement `EvidenceCorrectionEngine.run()` with exact-hash gate validation and append-only outcomes.
- [ ] Run targeted tests.

### Task 2: Durable budgets, side effects, revoke, restart

**Files:** `agent_runtime/persistence.py`, `agent_runtime/evidence_correction.py`, `tests/test_issue_906_evidence_correction.py`, `tests/test_persistence.py`.

- [ ] Add failing tests for attempts/tokens/turns/time budget, permission denial, unsafe action, unresolved side effects, timeout, revoke during execution, and restart reconciliation.
- [ ] Add migration v6 and store APIs for episode create/append/get/list/reconcile/revoke; reject duplicate attempt IDs and candidate acceptance.
- [ ] Implement deadline/usage accounting, lease checks before and after adapter work, and side-effect checkpoints.
- [ ] Verify reopening `AgentStore` preserves original failures, all attempts, immutable first-pass usage, and cumulative usage.

### Task 3: Production adapters and RPC wiring

**Files:** `agent_runtime/runtime.py`, `agent_runtime/_runtime_nodes.py`, `agent_runtime/correction_adapters.py`, `agent_runtime/dispatchers/planner.py`, `agent_runtime/daemon_server.py`, `tests/test_verifier.py`, `tests/test_issue_906_evidence_correction.py`, `tests/test_p0p1p2.py`.

- [ ] Write failing integration tests proving correction graph re-entry and gates traverse runtime/tool funnel and checkpoint paths.
- [ ] Add graph candidate and registered-tool gate adapters with structured side-effect reconciliation.
- [ ] Wire explicit correction configuration into verify nodes; leave resident review unchanged.
- [ ] Add `verify.correct`, `verify.episode`, and `verify.revoke`; keep `verify.verify` single-pass advisory.
- [ ] Reconcile in-flight episodes at daemon startup without replaying side effects.

### Task 4: Documentation and delivery gates

**Files:** `docs/guides/02-create-agent.md`, `docs/guides/17-evidence-correction.md`, `docs/api-reference.md`, `CHANGELOG.md`.

- [x] Document advisory judgment, correction schema, budgets, evidence acceptance, revocation/restart, and non-deploy authority in English.
- [x] Run targeted/adjacent/full pytest, `ruff check agent_runtime tools server tests`, and all three proof scripts.
- [x] Review the complete diff against #906, fix findings, rerun affected gates, and remove process data.
- [ ] Commit, push, and open one English PR linked to #906; do not merge or release. Leave loaded-model comparison to main thread.
