---
doc_id: fusion-agent-studio/guide/01-start-daemon
product: fusion-agent-studio
class: platform
entry: service
doc_type: guide
title: {zh: 启动守护进程, en: Start the Daemon}
audience: engineer
status: draft
version: 0.14.17
updated: 2026-11-07
owner: "@dahai"
source_of_truth:
  - docs/guides/01-start-daemon.md
---

# 01 启动 Daemon

> 场景：你已经 `pip install -e .` 装好 fusion-agent-studio，现在要把它跑起来。

fusion-agent-studio 的核心是一个后台 **daemon**——一个监听 Unix Domain Socket 的 JSON-RPC 2.0 服务。GUI（fusion-studio）、脚本、定时任务、其他服务都通过这个 socket 跟它通信。本篇带你启动它、验证健康、配置开机自启。

## 本篇你将完成

- 启动 daemon 并确认 socket 就绪
- 查看 / 停止 / 重启
- 配置开机自启（launchd）
- 理解关键环境变量

---

## 1. 前置：fusion-mlx 模型服务

daemon 本身不加载模型——所有 LLM 推理走 HTTP 调用 `fusion-mlx`。**LLM 类节点执行前，fusion-mlx 必须已在运行**。纯工具节点 / 无 LLM 的图不强依赖它，但绝大多数智能体都会用到。

```bash
# 启动模型服务（终端 1）
~/claude-home/fusion-mlx/start.sh start
~/claude-home/fusion-mlx/start.sh status   # 确认在 localhost:11434
```

> 模型下载走镜像站 `https://hf-mirror.com`，缓存于 `~/.fusion-mlx/models`。

## 2. 启动 daemon

在 fusion-agent-studio 仓库根目录：

```bash
./start.sh start
```

成功输出：
```
[INFO]  safety: injection=1 level=L2
[INFO]  starting agent-studio daemon (socket=/tmp/fusion-studio.sock)...
[INFO]  launched (PID 12345), waiting for socket...
[INFO]  agent-studio running (PID 12345), socket ready
```

`start.sh` 会等待最多 60 秒，直到 socket 文件就绪才返回 0。若 60 秒未就绪，打印最近 20 行 stderr 后退出 1。

## 3. 验证健康

```bash
./start.sh status
```
```
running (PID 12345, socket=/tmp/fusion-studio.sock)
```
未运行时打印 `not running` 并退出 1。健康判定 = 进程存活 **且** socket 文件存在。

> #957：`start.sh start` 在进程存活但 UDS 不可用时**不再**误报 `already running`。健康判定沿用 `is_healthy`；进程在但 UDS 缺失时 start 会先 `stop` 再拉起新 daemon，让 supervisor 的有界恢复真正能恢复消费者可用性。

进一步用 RPC 探活（最小调用器见 [索引页](./README.md#最小-rpc-调用脚手架)）：

```python
from rpc import rpc
import asyncio


async def main():
    r = await rpc("system.offline_status")
    print(r)


asyncio.run(main())
```

### 有界恢复探针（supervisor 用）

`daemon.active_sessions` 是与 `ping` 同一 pre-auth allowlist 的 count-only 探针，只返回 `{"active_sessions": <int>}`，**不携带** `ws_token`、`api_key` 等任何敏感字段，仅在 peer-uid 校验过的 UDS 控制面上可用。supervisor 在 operator 请求的 restart/drain/rollout 前用它判断是否有活跃会话，避免误杀。它**不**用于拉起会话或分发任务。

```python
r = await rpc("daemon.active_sessions")
assert set(r.keys()) == {"active_sessions"}
print(r["active_sessions"])  # int, >= 0
```

## 4. 停止 / 重启

```bash
./start.sh stop       # 优雅停止：SIGTERM，最多等 10s，再 SIGKILL，清 socket
./start.sh restart    # stop + start
```

## 5. 开机自启（launchd）

cron 定时任务依赖 daemon 常驻——daemon 被关停后没人拉起，定时任务就会错过。launchd 让 daemon **开机自启 + 崩溃/被停后自动拉起**：

```bash
./start.sh install-launchd     # 安装并加载 LaunchAgent
./start.sh uninstall-launchd   # 卸载
```

安装后生成 `~/Library/LaunchAgents/com.fusion-agent-studio.server.plist`，关键配置：`RunAtLoad=true`（登录即启）、`KeepAlive=true`（崩溃重启）、工作目录指向仓库根、注入 `FUSION_SAFETY_INJECTION=1` / `FUSION_SAFETY_LEVEL=L2`。日志仍写到仓库 `logs/`。

> 注意：key 解析统一走 fusion_core.config 单点（`FUSION_CLIENT_KEY` > 弃用别名告警 > `~/.fusion-mlx/settings.json` 的 `auth.api_key`），避免过期 key 导致 401。

## 6. 关键环境变量

| 变量 | 默认 | 作用 |
|------|------|------|
| `FUSION_STUDIO_SOCKET` | （空） | 完整 socket 路径，最高优先级覆盖 |
| `FUSION_STUDIO_SOCKET` | （空） | 显式 socket 全路径，优先级最高（#937） |
| `FUSION_SOCKET_DIR` | （空） | 私有目录（`0700`），socket 置其下，防 `/tmp` 竞态 |
| `FUSION_SAFETY_LEVEL` | `L2` | 安全等级：L1 自动 / L2 预览 / L3 人工审批 |
| `FUSION_SAFETY_INJECTION` | `1` | 注入检测开关（14 模式正则） |
| `FUSION_TASK_CONCURRENCY` | `5` | task 并发上限声明（对齐 fusion-event 背压） |
| `FUSION_LOG_MAX_SIZE` | `10485760` | 单日志文件滚动阈值（字节，默认 10MB） |
| `FUSION_LOG_KEEP_COUNT` | `5` | 保留归档日志份数 |
| `FUSION_DESTRUCTIVE_GATE` | `1` | 破坏性调用审批门（`0` 关闭）。命中 kernel 破坏性分类的工具调用（`file_delete`、名称含 delete/remove/drop/purge/destroy/force_push 等）会入 HumanGate 队列等待人工批准；批准发放一次性 token，拒绝/超时/重放一律 fail-closed 不执行 |
| `FUSION_DESTRUCTIVE_TTL` | `600` | 破坏性审批等待秒数，超时按拒绝处理 |
| `FUSION_COMPACTION_TRIGGER_RATIO` | `0.85` | 阈值触发压缩（#122）：token 估算越过 窗口×ratio 即强制压缩一轮，不等启发式分级；`0` 恢复纯消费方触发 |
| `FUSION_COMPACTION_VALIDATOR` | `1` | 压缩后校验（#131，观察性）：校验压缩结果仍含 system prompt 与任务清单标记，失败仅记日志 + `compaction_validated` 事件，不阻断、不回滚；`0` 关闭 |

破坏性审批问题与 human_input 共用 HumanGate 队列——`human_input.respond` RPC、approvals CLI、web 收件箱都能解析它。artifact 加载边界（`ArtifactBridge.load`）会经 kernel `scan_artifact` 扫提示注入/凭证外传模式：命中的内容进入 `<studio_home>/artifact_quarantine.json` 隔离区（默认 `~/.fusion-agent-studio/`），返回内容被盖上 `[untrusted-memory origin=…]` 标记，不会静默注入 prompt。

---

## 7. Active-run 控制契约（#903）

daemon 为每个活跃执行维护 SQLite/WAL 控制账本（`run_control.db`），保证取消/恢复/崩溃后语义一致。

### graph.cancel

取消正在运行的图执行。会停止 asyncio 任务、关闭流式 HTTP、终止子进程组，并写检查点。

```python
await rpc("graph.cancel", {"execution_id": execution_id, "reason": "operator request"})
```

返回 `{execution_id, status: "canceled", checkpoint_ref, drained: bool}`。超时未 drain 时 `drained=false`。

### graph.resume

从检查点恢复执行。若存在未解决的外部副作用（工具调用已发出但结果未知），返回 `outcome_unknown` 而非重复执行。

```python
await rpc("graph.resume", {"graph_id": graph_id, "session_id": session_id})
```

### graph.status

查询执行状态。优先读活跃任务，回退读证据日志。

```python
await rpc("graph.status", {"execution_id": execution_id})
```

`status` 可能值：`running` / `completed` / `failed` / `cancelled` / `outcome_unknown`。`outcome_unknown` 表示外部副作用结果不可确定，需人工核查。

### 终态语义

| 状态 | 含义 |
|------|------|
| `completed` | 正常结束，所有外部副作用已确认 |
| `failed` | 明确错误（模型错误、工具异常、预算耗尽） |
| `canceled` | 操作者取消，已 drain |
| `outcome_unknown` | 外部副作用已发出但结果未知（崩溃/超时/取消后无法确认） |

`outcome_unknown` 的任务在 TaskStore 中标记为 `failed`，`last_result.control_status` 保留 `outcome_unknown` 供消费者区分。

---

下一篇：[02 创建你的第一个 Agent](./02-create-agent.md)
