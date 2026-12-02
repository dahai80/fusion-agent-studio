---
doc_id: fusion-agent-studio/changelog/claims-registry
product: fusion-agent-studio
class: core
entry: developer
doc_type: changelog
title: {zh: 行为声明登记表（eval#25 C-2 发布注记证据链）, en: Behavior Claims Registry (eval#25 C-2 release-notes evidence chain)}
audience: maintainer
status: stable
version: 1.0.0
updated: 2026-12-01
owner: @dahai80
source_of_truth:
  - insight/claims-registry.md
---

# Claims registry

Evidence-chain registry for release-note behavior claims (eval#25 C-2, spec
`insight/fusion-claude-insight-1102.md` §6.2). One row per externally
observable behavior claim. Register a row here BEFORE citing its CL id in a
release's "Behavior changes this release" section. Baselines must be
recomputable (protocol + run id / command).

| CL id | release | domain | claim | evidence chain | baseline |
|---|---|---|---|---|---|
| CL-001 | v0.18.17 | kernel-pin | CI hook-event count-pin (28) matches the resolved fusion-harness kernel; pin admits 0.31.0 (TURN_INTERRUPT / TURN_REBIND) | PR #803 + PR #805; `tests/test_issue_682_harness_pin.py`, `tests/test_issue_333_hooks.py`; CI run 45767441666 | CI green on release PR #805 |
| CL-002 | v0.18.17 | packaging | every published GitHub release carries windows/ubuntu/macos bundles + sha256 assets | PR #805 (`publish.yml` release-assets job); v0.18.17 release assets (6 files) | release-check on v0.18.17 + asset listing |
| CL-003 | v0.19.0 | tasks | dep_gate stage gate: a task with dep_gate=approved stays blocked until every dependency carries review_state=approved (fail-closed) | PR #811; `agent_runtime/task_store.py` deps_met; task_store tests | CI green on release PR for v0.19.0 |
| CL-004 | v0.19.0 | api | artifact content is readable over HTTP: GET /v1/agents/{id}/artifacts/{artifact_id} returns the stored artifact body | PR #812; api_server route + daemon handler tests | CI green on release PR for v0.19.0 |
| CL-005 | v0.19.0 | subagent | privacy routing: local-only constraint enforced at model resolve — privacy-constrained subagents never select remote model endpoints | PR #813; model-resolve privacy tests | CI green on release PR for v0.19.0 |
| CL-006 | v0.19.1 | tasks | reject path: task.reject (or TaskStore.reject_task) marks the task review_state=needs_fix, re-opens the previous (or named) task (completed -> pending) with the reason appended as `[reject] <reason>`, and resets the target's review_state so an approved dep_gate re-blocks downstream tasks | PR #819; `tests/test_issue_810_reject_reopen.py`, `TestTaskRejectRpc` | CI green on release PR for v0.19.1 |
| CL-007 | v0.19.2 | teams | role templates: teams.register accepts role_templates [{name, prompt_contract, output_artifact}]; members reference one via role_template and the contract + artifact path are injected into the member context brief; unknown refs and duplicate names get typed errors pre-kernel | PR #821; `TestRoleTemplates` in `tests/test_issue_707_teams_dispatcher.py` | CI green on release PR for v0.19.2 |
| CL-008 | v0.19.4 | subagent | privacy local-only endpoint check: the local endpoint is decided by parsed host loopback-ness (localhost / 127.0.0.1 / ::1 all count), so host-spelling drift between stored model configs and the daemon default can no longer trigger silent model substitution or fail-closed dispatch on a fully local setup | PR #828; `tests/test_issue_827_privacy_loopback.py` | CI green on release PR for v0.19.4 |
| CL-009 | v0.19.4 | teams | token accounting: kernel member runs charge the harness session with the studio report's tokens_used, so teams.run_member returns real tokens_spent (>0 for token-consuming runs) and session budget caps bind on kernel-run members; SubAgentReport carries prompt/completion breakdown | PR #829; `tests/test_issue_826_tokens_charge.py` | CI green on release PR for v0.19.4 |
| CL-010 | v0.19.5 | compaction | operator-installable compaction prompt: FUSION_COMPACTION_SUMMARY_INSTRUCTIONS (env, same pattern as FUSION_LIFECYCLE_JSONL_DIR) installs an evolution-kept summary prompt through CompactionConfig.summary_instructions at Compactor construction; unset/empty = default config with zero behavior change | PR #832; `tests/test_issue_831_evolvable_summary_prompt.py` | CI green on release PR for v0.19.5 |
| CL-011 | v0.19.6 | evolution | prompt self-improvement driver: `python -m agent_runtime.evolution_driver` (and `run_round()`) runs propose -> score -> gate -> record over any component prompt with zero model calls in scoring/gating; kept prompts are printed (KEPT_PROMPT_BEGIN/END) for explicit operator install, never auto-loaded | PR #834; `tests/test_evolution_driver.py` | CI green on release PR for v0.19.6 |
| CL-012 | v0.19.7 | teams | failure attribution: a kernel member run whose studio SubAgentReport.ok is false raises in agent_fn, so the kernel marks the attempt status="failed" and teams.run_member surfaces the failure instead of returning the error text as a completed-run summary | PR #837; `tests/test_issue_835_agent_fn_failure.py` | CI green on release PR for v0.19.7 |
| CL-013 | v0.19.7 | networking | loopback/intranet service clients (peer_notify, memory_skill_sync, cluster session store) bypass proxy env and macOS system proxy via trust_env=False, so a local system proxy can no longer intercept 127.0.0.1 calls and turn unreachable into a bogus http 502 | PR #837; `tests/test_issue_459_peer_notify.py`, `tests/test_issue_681_memory_skill_sync.py`, `tests/test_issue_450_cluster_session_store.py` | CI green on release PR for v0.19.7 |
| CL-014 | v0.19.7 | kernel-pin | fusion-harness pin admits 0.35.0 (summary source guard + refusal-classified summary retry); studio compaction fixture summaries are grounded so the guard keeps them | PR #837; `tests/test_issue_682_harness_pin.py`, `tests/test_issue_385_compaction_mlx.py`, `tests/test_issue_478_compaction_residuals.py` | CI green on release PR for v0.19.7 |
| CL-015 | v0.19.8 | networking | the start.sh-launched (and launchd-respawned) daemon runs with no_proxy/NO_PROXY=127.0.0.1,localhost,::1 pinned, so macOS SystemConfiguration proxy (e.g. Clash :7897) can no longer route the daemon's loopback LLM/health traffic through the proxy pool; operator-set values from env.local win | PR #840; live `ps`/health verification on this machine (mlx_reachable true after pin) | CI green on release PR for v0.19.8 |
| CL-016 | v0.19.9 | kernel-pin | fusion-harness pin admits the 0.36-0.38 additive releases (report_gate, horizon — harness #205/#207): pin >=0.35.0,<0.39, hook-event count-pin unchanged (28 on 0.38.0), full studio suite passes against 0.38.0 | PR #843; `tests/test_issue_682_harness_pin.py`; suite run 4640 passed | CI green on release PR for v0.19.9 |
| CL-017 | v0.19.10 | evolution | incumbent-anchor guard: run_round(anchor="incumbent", anchor_tol) refuses a candidate that clears the paired gate but drops any fixture below this round's incumbent per-fixture mean minus tolerance, recording rollback with anchor_violations named; default anchor="none" is behavior-unchanged, and a non-default anchor on a harness without the helper raises a visible ValueError | PR #845; `tests/test_evolution_driver.py` anchor cases; pin admits 0.40 (>=0.35.0,<0.41) | CI green on release PR for v0.19.10 |
| CL-018 | v0.19.11 | evolution | cross-run record anchor: run_round(anchor="record") reads per-fixture reference levels from the latest record's eval_context["anchor_levels"] (written on every keep as max(reference, candidate)), blocks candidates eroding a stored peak even when above this round's incumbent, fails loudly without a memory instance or with harness <0.41 (latest_record), and pins >=0.35.0,<0.42 | PR #847; `tests/test_evolution_driver.py` record-mode cases; suite 4650 passed | CI green on release PR for v0.19.11 |
