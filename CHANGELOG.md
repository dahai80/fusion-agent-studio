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

## Unreleased

- fix: `/health` (and `env.health_check` probes) now distinguish gateway auth rejection from an unreachable server and return a `remediation` hint (`FUSION_GATEWAY_API_KEY` / `shell.gateway_admin_key`) when the configured credential is rejected, instead of reporting a bare `degraded`. / 健康探针区分网关鉴权拒绝与服务不可达，凭据被拒时返回修复指引。

- fix: the daemon now honors `FUSION_STUDIO_SOCKET` (explicit full UDS path, highest precedence) above `FUSION_SOCKET_DIR`, so callers resolving that env no longer dial a socket the daemon never bound (#937). / daemon 支持 `FUSION_STUDIO_SOCKET` 显式全路径（最高优先级），高于 `FUSION_SOCKET_DIR`。
- fix: `teams.status` on an unregistered team that still has durable task-store work (e.g. the default queue) now reports that work honestly (`registered=false` + durable pending/running/total/recent_failures counts) instead of failing with `team_not_registered` every poll cycle; truly unknown teams keep the typed error. / 未注册但存在持久任务工作的团队，`teams.status` 返回诚实降级状态而非轮询报错；完全未知团队保留类型化错误。
- fix: widen the `fusion-harness` pin to `>=0.35.0,<0.61` so the shared monorepo venv can install cowork's `fusion-harness>=0.55` (which ships `fusion_harness.gates` research/static/visual gates) without an agent-studio conflict (#926). / 放宽 fusion-harness 版本上限，兼容 cowork 0.55+ 的 gates 模块。
- feat: role HTTP service (#921) — authenticated async `POST /v1/roles/{researcher,editor,patch,visual-qa}/runs` (202 + durable pre-claimed TaskStore record, background execution through the daemon LLMGateway) with `GET /v1/roles/runs/{run_id}[/result]` polling, `x-trace-id` echo, structured error envelopes, bounded arXiv retrieval, and base64-only visual inputs. Structured-output runs never send `response_format` (upstream fusion-mlx#2004 grammar hangs/empty outputs): the JSON Schema is injected into the prompt and invalid output is resampled once; `FUSION_ROLE_VQA_MODEL` points `visual-qa` at a vision-capable model (otherwise `MODEL_UNSUPPORTED_MODALITY`). Schemas in [Role HTTP service](docs/guides/18-role-http.md). / 角色HTTP服务：认证异步提交（202 + 预占持久任务，后台经 daemon LLMGateway 执行）、轮询、trace 回显、结构化错误、受限 arXiv 检索与仅 base64 视觉输入；结构化输出不再发送 `response_format`（上游 grammar 空输出/挂起问题），改为提示词注入 JSON Schema 并在输出无效时重采样一次；`FUSION_ROLE_VQA_MODEL` 为 visual-qa 指定视觉模型；契约见文档。

- breaking: `MCPRegistry.unregister_server` is now `async` — library callers must `await` it; the `mcp.unregister_server` RPC response shape is unchanged. / `MCPRegistry.unregister_server` 改为异步，库调用方需 `await`；RPC 响应形状不变。
- fix: `daemon.stop()` now disconnects idle UDS peers, suppresses MLX re-attach respawn during shutdown, and drains cron iteration persistence before closing the cron SQLite connection; the E9 `WorkerPool` derives default workspaces from `studio_home()` so `FUSION_AGENT_STUDIO_HOME` redirection is honored. / `daemon.stop()` 关停时断开空闲 UDS 连接、抑制 MLX 重连 worker 在关停期重生，并在关闭 cron SQLite 前等待迭代持久化完成；E9 `WorkerPool` 默认工作区改用 `studio_home()`，尊重 `FUSION_AGENT_STUDIO_HOME`。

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
