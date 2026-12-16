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

- feat: add persistent `agents.*` definition/memory/skill RPCs and the global `skills.list/get/register/deprecate` marketplace on the existing `SkillsStore`; definitions, Markdown files, and SQLite indexes survive daemon restart. / 新增持久化 `agents.*` 定义/记忆/技能 RPC 与全局 `skills.list/get/register/deprecate` 技能市场，复用现有 `SkillsStore`；定义、Markdown 文件及 SQLite 索引在 daemon 重启后保留。
- fix: replace LLM retry-to-pass verification with one-pass advisory judgments and durable, bounded evidence-driven correction episodes. Exact-candidate deterministic gates, append-only attempts, first-pass/cumulative usage, revoke/restart reconciliation, and `verify.correct` / `verify.episode` / `verify.revoke` are documented in [Evidence-driven correction](docs/guides/17-evidence-correction.md); no correction result authorizes deployment.

- breaking: `MCPRegistry.unregister_server` is now `async` — library callers must `await` it; the `mcp.unregister_server` RPC response shape is unchanged. / `MCPRegistry.unregister_server` 改为异步，库调用方需 `await`；RPC 响应形状不变。
- fix: `daemon.stop()` now disconnects idle UDS peers, suppresses MLX re-attach respawn during shutdown, and drains cron iteration persistence before closing the cron SQLite connection; the E9 `WorkerPool` derives default workspaces from `studio_home()` so `FUSION_AGENT_STUDIO_HOME` redirection is honored. / `daemon.stop()` 关停时断开空闲 UDS 连接、抑制 MLX 重连 worker 在关停期重生，并在关闭 cron SQLite 前等待迭代持久化完成；E9 `WorkerPool` 默认工作区改用 `studio_home()`，尊重 `FUSION_AGENT_STUDIO_HOME`。

## 0.14.17 (2026-11-07)

- docs: adopt fusion docs-system v1.1 contract (platform x service) — six Tier 0/1 docs, frontmatter on all in-repo markdown, docs CI workflow.
- 摘要：接入 docs-system 文档契约，新增产品页/快速上手/API/配置/架构/排查六篇与 CI 校验；无运行时行为变化。 / Summary: docs-system contract adoption; no runtime behavior change.

## Notes

- Version source: `pyproject.toml` `[project] version`. / 版本来源为 `pyproject.toml`。
- 0.14.x feature history (seats, shell registry, ACP, RAG backends, safety tiers) is tracked in GitHub issues (#164, #209, #251, #270, #271, #327, #357, #490, #499, #500, #509, #526 referenced in source comments). / 0.14.x 的功能史由 GitHub issue 追踪，源码注释中可见上述编号。
