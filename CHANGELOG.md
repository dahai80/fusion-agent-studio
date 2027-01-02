---
doc_id: fusion-agent-studio/changelog
product: fusion-agent-studio
class: platform
entry: service
doc_type: changelog
title: {zh: 变更日志, en: Changelog}
audience: engineer
status: draft
version: 0.14.17
updated: 2026-11-07
owner: "@dahai"
source_of_truth:
  - pyproject.toml
---

# Changelog

中文：按版本记录面向使用者的变更。完整的逐 issue 变更历史见各分支 commit 与 GitHub Releases；本文件只记录需要文档跟进的行为变化。

English: user-facing changes per version. The full per-issue history lives in branch commits and GitHub Releases; this file records only behavior changes that require documentation follow-up.

## 0.19.33 (2027-01-02)

- fix(bridge): #1010 stream cleanup now kills the fusion-code child process group (children spawned with `start_new_session=True`, so `killpg` reaches descendants even after the leader exits) and closes the pipe transports before reaping, so cancelled streams no longer leak `sleep` descendants or block `proc.wait()` on undrained pipes. / 取消流式任务时按进程组杀子进程并先关闭管道传输，杜绝后代进程泄漏与 wait 卡死。
- fix(research): #1014 researcher retrieval switched to topical gap-mode and derivation is guarded to format-only edits, so generated topics carry into retrieval and derived fields cannot smuggle content changes. / 研究员检索改主题缺口模式，派生仅限格式字段。
- fix(ci): #1012 maintenance release path verifies the published artifacts (PyPI + Homebrew formula) before the refresh step completes, so a failed upload no longer triggers a formula refresh for a version that never shipped. / 维护版发布先核验上传产物再刷新公式。

## 0.19.32 (2026-12-30)

- fix(editor): #995 salvage valid operations when the patcher LLM returns malformed output — each patch op is validated individually; valid ops are salvaged, invalid ones are dropped with a warning instead of a whole-list `ValidationError` crashing the patch role and failing the deck run (`FAILED_SAFE`). An empty salvage result still returns cleanly so orchestrator fallbacks stay in control. / 补丁角色坏输出按条目挽救，不再整单崩溃。
- fix(llm): #992 first-byte stall budget rides in this tagged release (published to PyPI as 0.19.31 before #995 landed on main; 0.19.32 is the tagged release).

## 0.19.31 (2026-12-30)

- fix(llm): #992 `FusionMLXClient` gains an opt-in per-read stall budget via `FUSION_LLM_FIRST_BYTE_S` — when set (> 0), each read wait is capped at that budget while the total deadline stays on connect/write/pool, so a fully-stalled upstream (accepts connection, sends nothing) no longer consumes the caller's entire outer wait and the #649 retry ladder can actually land inside it. Default (unset/0/invalid) keeps the single-deadline behavior. Applies to both `chat()` and `chat_stream()`. Documented contract: the outer caller wait must exceed `FUSION_LLM_DEADLINE_S × attempts`; streaming-native transport remains future work. / 可选首字节超时预算，卡死上游不再吃满外层等待。

## 0.19.30 (2026-12-29)

- fix(research): #985 `research.adaptive` now runs through real chat with transient per-run history instead of an unregistered session id — zero-model-call "fake progress" is gone. Steps count completed turns; empty, non-stop-finished, or unterminated-stream generations fail the run (`status: error`) instead of being reported as answers; INSUFFICIENT no longer matches the SUFFICIENT substring; synthesis is reserved within the step budget (minimum four, default ten, cap twenty). Opt-in local KV branch hints via `FUSION_RESEARCH_KV_BRANCH=1` (loopback transports only, opaque per-run branch id, synthesis sends the end marker). / 研究流程接入真实模型调用，步数按完成轮次计，空/未完成生成显式失败。
- fix(teams): #989 `teams.register` is idempotent — an identical re-register returns ok with `reregistered: true` and leaves the live team, its spend ledger (#859 reset stays new-registration-only) and the persisted snapshot untouched (declare-once for callers that re-register before every run); a drifted definition is rejected with `reason_code: teams_definition_changed` plus a field-level diff instead of a bare error or silent replacement. Member ordering and spec text are normalized out of the comparison. / 重复注册幂等化，定义漂移返回字段级 diff。
- test(trainer): #986 DPO failure-propagation tests inject a deterministic rejection at the trainer boundary instead of depending on a reachable (or unreachable) live training service; the dispatcher test awaits the scheduled task to its terminal error. Test-only; a live endpoint is not a test fixture. / 训练链路测试改为确定性注入，不再依赖真实服务可达性。

## 0.19.29 (2026-12-27)

- fix(roles): #965 `finish_reason=length` now raises `MODEL_OUTPUT_TRUNCATED` (first call and resample path) instead of surfacing a misleading `MODEL_OUTPUT_INVALID` / "not valid JSON" after a futile byte-identical resample; `FUSION_AGENT_STUDIO_ROLE_MAX_TOKENS` (shipped in 0.19.28 via #966) documented as the deployment knob. / 角色输出被截断时返回专用的截断错误码，不再误报 JSON 无效。
- fix(ci): #964 `fusion-harness` ceiling raised `<0.71` to `<0.77,!=0.72.2` so pip resolves 0.76.0 with `fusion_harness.cas_gate` — stop evidence no longer degrades to local-only in fresh installs; the audit-decision exclusion of 0.72.2 is carried over. / 放宽 harness 版本上限，cas_gate 模块在全新安装中可用。
- fix(deps): `json-repair` (introduced by #966) declared in pyproject so deployments without it no longer silently skip the JSON repair pass. / 声明 json-repair 依赖，避免部署环境静默跳过修复通道。
- feat(editor): #966 editor role gains a per-layout body schema rule (9 layouts, compiler-validated field names) and tolerant JSON parsing via json_repair before `MODEL_OUTPUT_INVALID`. / editor 角色按版式约束 body 字段，JSON 宽松修复后再判无效。

## 0.19.28 (2026-12-23)

- fix(agents): #960 `agent.create` enforces the documented agent lifecycle (`draft | published | archived`) at intake — callers can no longer register agents with arbitrary statuses (an external project wrote `status: "active"`, which surfaced on `/v1/agents` outside the lifecycle and broke the nightly-eval registry-contract task). Transitions stay on `agent.publish` / `agent.unpublish` / `agent.archive`. / `agent.create` 现在校验状态字段的合法生命周期，拒绝任意自定义状态。
- fix(chat): #960 `ChatEngine.delete_session` returns `True` when a store-only row (evicted cache / fresh engine) is removed — the RPC previously reported `{"deleted": false}` while the row WAS deleted, misleading cleanup callers. / 删除仅存在于持久层的会话时返回值修正为 true。

## 0.19.27 (2026-12-22)

- feat(daemon): #957 UDS-aware `start.sh start` no longer reports success when the daemon process is alive but the UDS socket is missing or unresponsive — supervisor bounded recovery now actually restores consumer-facing readiness. New count-only `daemon.active_sessions` RPC joins the pre-auth allowlist (UDS-only) for operator-requested restart/drain/rollout decisions; response carries no secrets (no `ws_token`, no `api_key`). / `start.sh start` 现在在进程存活但 UDS 缺失时不再误报 already running；新增 count-only 探针 `daemon.active_sessions` 供 supervisor 在 restart/drain/rollout 前查询活跃会话数。
- test: #956 isolate `studio_home` for issue-943 team send tests — fixes the single-process coverage job where stale `pair` team state leaked into the test fixture. / 隔离 issue-943 测试的 studio_home，修复单进程 coverage job 中 stale pair 团队状态污染。
- fix(runtime): #955 audit boundary repairs — AS-001 dashboard budget alerts, AS-002 run budget double-count reasoning tokens, GW-004 team quota without per-key cap, AS-004 cron dispatch failure history + retry counter, AS-005 TaskExecutor wait-cap false cancellation, AS-006 subagent cancellation drain, TEST-002 `FusionCodeBridge._terminate_and_reap`. / 核心边界审计修复：budget/lifecycle/handoff/streaming。

## 0.19.26 (2026-12-21)

- chore: supersede v0.19.25. v0.19.25 was published from a pre-merge release branch and lacks the teams hardening fixes #943/#945/#946/#947. v0.19.26 contains the full set on main. All v0.19.25 changelog entries below carry forward into v0.19.26. / v0.19.26 取代 v0.19.25；v0.19.25 在合并前从 release 分支发布，遗漏 #943/#945/#946/#947 四项 teams 修复，v0.19.26 包含 main 上全部修复。

## 0.19.25 (2026-12-21)

- feat: role HTTP service (#921) — authenticated async `POST /v1/roles/{researcher,editor,patch,visual-qa}/runs` (202 + durable pre-claimed TaskStore record, background execution through the daemon LLMGateway) with `GET /v1/roles/runs/{run_id}[/result]` polling, `x-trace-id` echo, structured error envelopes, bounded arXiv retrieval, and base64-only visual inputs. Structured-output runs never send `response_format` (upstream fusion-mlx#2004 grammar hangs/empty outputs): the JSON Schema is injected into the prompt and invalid output is resampled once; `FUSION_ROLE_VQA_MODEL` points `visual-qa` at a vision-capable model (otherwise `MODEL_UNSUPPORTED_MODALITY`). Schemas in [Role HTTP service](docs/guides/18-role-http.md). / 角色HTTP服务：认证异步提交（202 + 预占持久任务，后台经 daemon LLMGateway 执行）、轮询、trace 回显、结构化错误、受限 arXiv 检索与仅 base64 视觉输入；结构化输出不再发送 `response_format`（上游 grammar 空输出/挂起问题），改为提示词注入 JSON Schema 并在输出无效时重采样一次；`FUSION_ROLE_VQA_MODEL` 为 visual-qa 指定视觉模型；契约见文档。
- feat: researcher role routes retrieval through cowork `fusion_retrieval_search` with bounded result validation and structured error envelopes (#934). / researcher 角色改走 cowork `fusion_retrieval_search` 检索，结果做边界校验并输出结构化错误。
- feat: researcher query-decomposition citation-pool ablation harness for reproducible researcher quality evaluation (#913). / researcher 查询分解引用池消融评估。
- feat: `chat.send` on a team-session thread forwards turns to the cowork messages endpoint instead of the team kernel, preserving cross-runtime transcript continuity (#933). / 团队会话 chat.send 改走 cowork 消息端点，保持跨运行时消息连续。
- fix: runtime now injects a system-head completeness hint when an LLM turn ends with a non-empty tool chain and no further tool calls, prompting the model to finish the chain (#939). / 工具链未走完时向 system head 注入完整性提示。
- fix: legacy apikey index migration preserves `key_hash` instead of re-deriving, eliminating key-rotation false positives on upgrade (#936). / 旧 apikey 索引迁移保留 key_hash，升级不再误报轮换。
- fix: `/health` (and `env.health_check` probes) now distinguish gateway auth rejection from an unreachable server and return a `remediation` hint (`FUSION_GATEWAY_API_KEY` / `shell.gateway_admin_key`) when the configured credential is rejected, instead of reporting a bare `degraded` (#928). / 健康探针区分网关鉴权拒绝与服务不可达，凭据被拒时返回修复指引。
- fix: the daemon now honors `FUSION_STUDIO_SOCKET` (explicit full UDS path, highest precedence) above `FUSION_SOCKET_DIR`, so callers resolving that env no longer dial a socket the daemon never bound (#937). / daemon 支持 `FUSION_STUDIO_SOCKET` 显式全路径（最高优先级），高于 `FUSION_SOCKET_DIR`。
- fix: widen the `fusion-harness` pin to `>=0.35.0,<0.61` so the shared monorepo venv can install cowork's `fusion-harness>=0.55` (which ships `fusion_harness.gates` research/static/visual gates) without an agent-studio conflict (#929). / 放宽 fusion-harness 版本上限，兼容 cowork 0.55+ 的 gates 模块。
- fix: `teams.status` on an unregistered team that still has durable task-store work (e.g. the default queue) now reports that work honestly (`registered=false` + durable pending/running/total/recent_failures counts) instead of failing with `team_not_registered` every poll cycle; truly unknown teams keep the typed error (#927). / 未注册但存在持久任务工作的团队，`teams.status` 返回诚实降级状态而非轮询报错；完全未知团队保留类型化错误。
- fix: `teams.send` unknown sender/recipient errors now include `valid_members` so operators can self-correct without listing the team (#943). / teams.send 成员未知错误返回 valid_members 便于自纠。
- fix: roster identities carrying the `operator` capability can now be addressed through `teams.inbox`, `teams.inbox_typed`, `teams.inbox_respond`, and `teams.send` even though they are not `definition.members`; repo-side overlay in `TeamsDispatcher`, kernel path unchanged for pure member↔member traffic, mailbox durability and `state.json` round-trip preserved (#945). / operator 能力的名册身份可通过 teams.* 直接寻址，内核路径不变。
- fix: `TeamsPersistence.restore_into()` now correctly restores the harness spend ledger (`_member_spent`) across daemon restarts via instance `getattr`; lead-path budget enforcement continuity preserved (#946). / 修复重启后 harness spend 未恢复的问题，预算执行连续性保留。
- fix: `TeamLead._create_tasks_from_plan()` fingerprints each step as `(lowercased-whitespace-collapsed text, assignee_hint)` and reuses non-done existing lead-plan task ids; `depends_on` edges stay stable and done tasks do not block redo (#947). / lead verdict 计划按 (text, assignee_hint) 指纹去重，任务数不再膨胀。

## 0.19.24 (2026-12-16)

- feat: active-run control contract (active-run.v1) — versioned cancel/drain/checkpoint/usage ledger with SQLite/WAL persistence, fencing-token identity, monotonic event sequence, external-effect intent/receipt recovery, `outcome_unknown` terminal consumers, and `graph.cancel`/`graph.resume`/`graph.status` RPCs. Closes #903.
- feat: evidence-driven correction episodes replace LLM retry-to-pass verification — single-pass advisory judgments, durable bounded correction with exact-candidate gates, `verify.correct`/`verify.episode`/`verify.revoke` RPCs. Closes #906.
- feat: persistent `agents.*` and `skills.*` RPC surface — durable agent registry, global skill marketplace with ownership validation and restart persistence. Closes #912.
- fix: project-context system message ordering preserves prefix-cache head stability; fork snapshots include project instructions.
- fix: skills store lazy default-dir resolution prevents data-home pollution during test collection.
- fix: terminal tool subprocess groups use `start_new_session` + `killpg` for clean cancellation.

## 0.14.17 (2026-11-07)

- docs: adopt fusion docs-system v1.1 contract (platform x service) — six Tier 0/1 docs, frontmatter on all in-repo markdown, docs CI workflow.
- 摘要：接入 docs-system 文档契约，新增产品页/快速上手/API/配置/架构/排查六篇与 CI 校验；无运行时行为变化。 / Summary: docs-system contract adoption; no runtime behavior change.

## Notes

- Version source: `pyproject.toml` `[project] version`. / 版本来源为 `pyproject.toml`。
- 0.14.x feature history (seats, shell registry, ACP, RAG backends, safety tiers) is tracked in GitHub issues (#164, #209, #251, #270, #271, #327, #357, #490, #499, #500, #509, #526 referenced in source comments). / 0.14.x 的功能史由 GitHub issue 追踪，源码注释中可见上述编号。
