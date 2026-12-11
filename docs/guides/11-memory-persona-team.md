---
doc_id: fusion-agent-studio/guide/11-memory-persona-team
product: fusion-agent-studio
class: platform
entry: service
doc_type: guide
title: {zh: 记忆、人格与团队, en: Memory, Persona and Team}
audience: engineer
status: draft
version: 0.14.17
updated: 2026-11-07
owner: "@dahai"
source_of_truth:
  - docs/guides/11-memory-persona-team.md
---

# 11 记忆治理、人设分层与团队协作

本篇覆盖 v0.9.0（#389/#390/#391）新增的三组能力：记忆衰减与冲突检测、人设分层热重载与 agents.md 互转、团队 durable roster 与 mailbox。所有示例沿用 [01 篇](./01-start-daemon.md) 的 `rpc()` 脚手架。

## 1. 记忆：租户/团队隔离

`memory.store` / `memory.recall` / `memory.list_recent` / `memory.count` 新增 `tenant_id`、`team_id` 过滤。空字符串表示不隔离（兼容旧行为）。

```python
await rpc(
    "memory.store", {"content": "deploy uses blue-green", "tenant_id": "t1", "team_id": "ops"}
)
await rpc("memory.recall", {"query": "deploy", "tenant_id": "t1", "team_id": "ops"})
```

写入与删除动作会记审计日志（`memory.store` / `memory.delete` / `memory.delete_scope` / `memory.auto_forget`）。

## 2. 记忆：衰减清扫与冲突

```python
# 只出建议，不删
await rpc("memory.cleanup_suggestions", {"threshold": 0.5, "half_life_days": 14})

# 显式清扫；dry_run=true 先看候选
await rpc("memory.decay_sweep", {"threshold": 0.5, "dry_run": True})
await rpc("memory.decay_sweep", {"threshold": 0.5, "max_age_days": 90, "dry_run": False})

# 近似重复/冲突（Jaccard）
await rpc("memory.conflicts", {"threshold": 0.6, "limit": 200})
```

评分公式：`importance * 0.5 ** (age_days / half_life_days)`。`max_age_days > 0` 时超龄条目直接进入候选，原因标 `max_age`。

## 3. 人设：分层、声明与热重载

层级优先级：`global < tenant < team < agent < run`。路径位于 `~/.fusion-agent-studio/persona/`：

```
agent.md                    # global
tenants/<tenant>/agent.md   # tenant
teams/<team>/agent.md       # team
```

frontmatter 可声明规则、记忆范围与技能：

```markdown
---
rules:
  - cite evidence
  - never guess
memory_scope: project
skills: [review, test]
---
## Role
review code
```

合并结果中 `declarations.rules` 累加去重、`skills` 取并集、`memory_scope` 高层覆盖低层。daemon 启动后默认监听人设目录（mtime 轮询，约 2s），变更触发 `PERSONA_RELOADED` hook；设 `FUSION_PERSONA_WATCH=0` 关闭。

## 4. agents.md 导入导出

```python
await rpc("agent.import_agents_md", {"src_dir": "/path/to/agents"})
await rpc("agent.export_agents_md", {"agent_id": "reviewer", "dest_dir": "/tmp/exported"})
```

导入把 `*.md` 的 frontmatter（`name`/`description`/`model`/`tools`）与正文转成 `.fusion-agent` 包；导出为反向操作，可往返。

## 5. 团队：durable roster 与 mailbox

```python
await rpc("team.roster_register", {"agent_id": "a1", "name": "Alpha", "team": "ops"})
await rpc("team.roster_list", {"team": "ops"})
await rpc("team.roster_status", {"agent_id": "a1", "status": "busy"})

msg = await rpc(
    "team.mailbox_send", {"sender": "a1", "recipient": "a2", "body": "ping", "team": "ops"}
)
await rpc("team.mailbox_inbox", {"recipient": "a2"})
await rpc("team.mailbox_ack", {"recipient": "a2", "message_id": msg["message"]["message_id"]})
await rpc("team.mailbox_broadcast", {"sender": "a1", "team": "ops", "body": "standup"})
await rpc("team.mailbox_stats", {})
```

存储为 SQLite WAL（`FUSION_TEAM_DB` 可覆盖路径），daemon 重启后保留。`team.mailbox_send` 同时触发 `TEAM_MESSAGE` hook。

## 6. SLO 导出（#387）

```python
await rpc("telemetry.session_slo_export", {"path": "/tmp/slo.jsonl"})
```

追加一行带 `schema: 1` 的 JSONL，供 `fusion-bench` 读取；不传 `path` 时用 `FUSION_SLO_BASELINE_PATH`。

## 7. 团队：预算护栏与任务前置条件（#887/#888）

**预算护栏（#887）**：成员累计 spend 达到 `budget_tokens` 后——

- 成员的 subagent run 若被 token budget 截断，会补发 checkpoint report（保留最后一次 assistant 文本或固定骨架），report 不再为空，`partial=True` 且 `warning` 标注 `stopped by token budget at turn N`。
- lead 的 verdict roster 自动排除已到预算的成员；全部成员到预算时 lead 立即停止并 block 任务板，不再空转烧 verdict 轮次、不触发 circuit breaker 误停。

**任务前置条件（#888）**：`teams.run_member` 支持 `preconditions` 参数，任务可写在 `task.metadata.preconditions`（lead 派发路径同样生效）。探针在成员看到 prompt 之前由 harness 确定性执行，失败即 defer：不派发、不记账、记录 `dispatch deferred: precondition ... failed` 日志，可选附带 wakeup 规则。

```python
# RPC 路径：port 被占用（宿主机忙）时 defer 并预约下次窗口
await rpc("teams.run_member", {
    "team": "ops", "member": "validator", "task_id": "ops-t1",
    "brief": {"objective": "validate", "token_budget": 4000,
              "output_format": "report", "tool_guidance": "no tools",
              "boundaries": "task scope only", "concurrency": 1, "depth": 1},
    "preconditions": [{"kind": "port_free", "port": 11555, "on_fail": "defer"}],
    "wakeup": {"kind": "at", "at": 1765400000},
})
# 返回 {"status": "deferred", "reason_code": "precondition_failed", ...}

# lead 路径：任务 metadata 携带同样的 preconditions 列表
await rpc("teams.add_task", {
    "team": "ops", "title": "quiet-window validation",
    "metadata": {"preconditions": [{"kind": "port_free", "port": 11555}]}
})
```

当前支持一种探针（`port_free`，TCP LISTEN 探测）与一种 on_fail 策略（`defer`）；未知 kind / on_fail 显式报错。

## 验证

```bash
pytest tests/test_issue_390_memory_persona_protocol.py tests/test_issue_386_387_389_canvas_slo_team.py tests/test_issue_887_budget_report.py tests/test_issue_888_preconditions.py -v
ruff check agent_runtime tools server tests
```

---

上一篇：[10 GUI 对标三件](./10-gui-parity.md) · 下一篇：[12 画布与编排](./12-canvas-orchestration.md)
