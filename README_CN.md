---
doc_id: fusion-agent-studio/readme
product: fusion-agent-studio
class: platform
entry: service
doc_type: readme
title: {zh: Fusion-MLX Agent Studio（中文）, en: Fusion-MLX Agent Studio (Chinese)}
audience: engineer
status: draft
version: 0.14.17
updated: 2026-11-07
owner: "@dahai"
source_of_truth:
  - README_CN.md
---

<div align="center">

# Fusion-MLX Agent Studio

**Apple Silicon 本地智能体开发平台**

在 Mac 上运行、构建和编排 AI 智能体 — 无需云服务、无需 API 费用、数据不出设备。

[![Version](https://img.shields.io/badge/v0.14.0-blue.svg)]()
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/Tests-3135-success.svg)](tests/)

**[English](README.md)** · [快速开始](#快速开始) · [架构](#架构) · [文档](docs/) · [示例](examples/) · **[引导式教程](docs/guides/README.md)**

</div>

---

## 自适应研究 RPC

`research.adaptive` 接收 `question` 和可选整数 `max_steps`（默认 10，最少 4，上限 20）。每次研究使用独立临时历史，为评估和综合预留步数。生成失败返回 `status: "error"`。步数按完成的对话轮次统计，不计传输重试。研究步骤要求显式 `finish_reason: "stop"`，流式响应每个事件须为单行 `data:`，最终 `[DONE]` 须为独立事件并以空行结束。此处仅验证直接连接的 HTTP 对端，不证明其上游连接完整。结束原因之后可单独发送用量帧。即使关闭 KV 提示，结束凭据缺失或格式错误仍判定为失败。模型给出的引用不等于已核实的网页搜索结果。

仅在支持 KV 分支的可信本地 Fusion 网关上，在守护进程环境设置 `FUSION_RESEARCH_KV_BRANCH=1`。每次研究请求独立的缓存淘汰优先级，综合步骤同时释放，不额外生成。取消或失败后可能保留到引擎过期。仅默认 HTTP 回环传输可以携带提示，不锁定路由或保证命中。取消该变量即可停止请求提示，普通聊天不启用。

## LLM 超时契约

LLM 客户端持有传输层截止时间：`FUSION_LLM_DEADLINE_S`（默认 900 秒，兼容别名 `FUSION_LLM_TIMEOUT`）是单次尝试的总预算，内置重试梯子（`FUSION_LLM_RETRY_MAX`，默认 3 次）在其内部处理瞬时错误。要使重试梯子有意义，**外层调用方等待必须大于 `FUSION_LLM_DEADLINE_S × 2`**——在调用方边界上才启动的重试永远无法交付结果。

上游完全停滞（无首字节、无错误）与"慢而健康"的生成是两种故障模式；非流式模式下二者无法区分。设置 `FUSION_LLM_FIRST_BYTE_S`（秒，默认 0 = 关闭）可限制单次读取等待：停滞的尝试会提前失败并在调用方仍在等待时完成重试。仅当上游总能在预算内开始产出字节（如网关后的流式/首 token 上游）时才启用——若非流式上游直到完整生成结束才发送任何字节，慢生成会被误杀。原生流式传输才是彻底修复，仍属后续工作。

## 快速开始

### 前置条件

- macOS Apple Silicon (M1–M5)
- Python 3.11+
- [fusion-mlx](https://github.com/dahai80/fusion-mlx)（模型服务）

### 安装

```bash
# 克隆
git clone https://github.com/dahai80/fusion-agent-studio.git
cd fusion-agent-studio

# 安装
pip install -e .

# 运行测试
pip install -e ".[test]"
pytest tests/
```

### 最小示例

```python
import asyncio
from agent_runtime import AgentRuntime, AgentGraph, NodeConfig
from tools import create_default_registry
from server.fusion_mlx_client import FusionMLXClient


async def main():
    # 1. 连接 fusion-mlx（需先启动）
    mlx = FusionMLXClient(base_url="http://localhost:11434/v1")

    # 2. 构建简单智能体图
    graph = AgentGraph(name="我的第一个智能体")
    graph.add_node("start", NodeConfig(type="start", label="开始"))
    graph.add_node("llm", NodeConfig(type="llm", label="思考", model="qwen3.5-9b"))
    graph.add_node("end", NodeConfig(type="end", label="结束"))
    graph.add_edge("start", "llm")
    graph.add_edge("llm", "end")

    # 3. 执行
    registry = create_default_registry()
    runtime = AgentRuntime(mlx, registry)
    async for event in runtime.execute_graph(graph, "你好！"):
        print(f"[{event.type.value}] {event.content[:100]}")


asyncio.run(main())
```

### 启动 fusion-mlx（必须）

```bash
# 终端 1：启动模型服务
fusion-mlx serve --model qwen3.5-9b --port 11434

# 终端 2：运行智能体
python my_agent.py
```

---

## 架构

```
┌───────────────────────────────────────────────────────────────┐
│  fusion-studio (SwiftUI GUI)                                  │
│  IPCClient ──UDS JSON-RPC──> /tmp/fusion-studio.sock         │
│  AgentBridge ──IPCClient──> graph.* / mlx.* / planner.* ...  │
└──────────────────────────┬────────────────────────────────────┘
                           │ UDS JSON-RPC 2.0
┌──────────────────────────▼────────────────────────────────────┐
│  fusion-agent-studio (Python 守护进程)                        │
│                                                               │
│  ┌─────────────────────┐   ┌─────────────────┐               │
│  │  智能体运行时        │   │  工具系统         │               │
│  │  ┌───────────────┐  │   │  ┌───────────┐  │               │
│  │  │ 状态机        │  │   │  │ 38 个工具 │  │               │
│  │  │ 图执行器      │  │   │  │ 注册表    │  │               │
│  │  │ 编排器        │  │   │  │ 插件      │  │               │
│  │  │ 调试器        │  │   │  └───────────┘  │               │
│  │  │ 持久化        │  │   │                 │               │
│  │  └───────┬───────┘  │   └─────────────────┘               │
│  └──────────┼──────────┘                                     │
│             │ HTTP API                                        │
│  ┌──────────▼──────────────────────────────────────────────┐  │
│  │  FusionMLX Client (httpx → localhost:11434)             │  │
│  │  不导入 MLX/engine/pool — 纯 HTTP 通信                   │  │
│  └─────────────────────────────────────────────────────────┘  │
│                                                               │
│  守护进程服务器 (UDS JSON-RPC 2.0)                            │
│  11 个子分发器: agent · chat · deploy · infra ·               │
│  knowledge · marketplace · memory · planner · safety ·        │
│  team · workflow + 40 个核心 RPC                              │
└──────────────────────────┬────────────────────────────────────┘
                           │ HTTP
┌──────────────────────────▼────────────────────────────────────┐
│  fusion-mlx (模型服务)                                        │
│  /v1/chat/completions  /v1/models  /admin/api/*               │
│  MLX 运行时 · EnginePool · 40+ 量化格式                       │
└───────────────────────────────────────────────────────────────┘
```

### 核心模块

| 模块 | 描述 | 文件数 |
|------|------|--------|
| `agent_runtime/` | 核心引擎：图、状态机、编排器、调试器、持久化、API 服务器、守护进程服务器 (UDS JSON-RPC)、11 个子分发器、模板、桥接、编辑器、指标、市场、数据导入、沙箱、感知、FMP、知识、网关、集群、广场、规划器、RAG 管道、连接器、API Key 管理器、样式管理器、工作流引擎、会话管理器、遥测 | 54 |
| `agent_runtime/dispatchers/` | 11 个子分发器 — 从 DaemonServer 提取：agent、chat、deploy、infra、knowledge、marketplace、memory、planner、safety、team、workflow | 13 |
| `agent_runtime/sdk/` | 智能体 SDK：Agent、Tool、AgentClient，通过 JSON-RPC 编程访问 | 3 |
| `agent_runtime/plugins/` | 内置工作流插件：code_review、feature_dev、security_scan、pr_review、agent_builder | 5 |
| `tools/` | 内置工具系统：38 个工具 + 插件系统 | 18 |
| `server/` | fusion-mlx HTTP 客户端 + 进程管理器 | 2 |

---

## 功能特性

### 智能体运行时
- ✅ **状态机引擎** — LLM → 工具 → 观察 → 决策循环
- ✅ **9 种节点类型** — Start、LLM、Tool、Condition、Loop、End、Error Handler、RAG、Planner
- ✅ **多智能体编排** — 串行、并行、主从模式
- ✅ **步进调试器** — 断点、暂停/恢复、步过
- ✅ **变量管理器** — 跨节点变量传递与插值
- ✅ **JSON Schema** — 结构化输出约束
- ✅ **子图** — 可复用组合工作流
- ✅ **检查点/恢复** — SQLite 持久化，支持长时间运行智能体
- ✅ **Python 导出** — 将图导出为独立脚本
- ✅ **模板系统** — 8 个预设模板（代码审查、文件整理等）
- ✅ **Fusion-code 桥接** — 子进程桥接到 fusion-code CLI 智能体
- ✅ **API 服务器** — FastAPI + WebSocket，图管理与流式执行
- ✅ **v1 API 版本化** — 所有端点在 /v1 前缀下，支持分页 (page/limit/sort)
- ✅ **标准错误响应** — 30 个错误码，中文 user_message，对齐 Anthropic API 格式
- ✅ **认证中间件** — x-api-key 头认证，API Key 验证含 IP 白名单和智能体限制
- ✅ **速率限制器** — 按 Key 和按智能体的令牌桶 QPS 限制
- ✅ **守护进程服务器** — UDS JSON-RPC 2.0 服务器，用于 fusion-studio GUI 集成，11 个子分发器 + 40 个核心 RPC
- ✅ **子分发器架构** — DaemonServer 从 191 个 RPC 分解为 11 个独立子分发器 (agent、chat、deploy、infra、knowledge、marketplace、memory、planner、safety、team、workflow)，`__getattr__` 代理保持向后兼容
- ✅ **智能体生命周期** — draft → published → archived 状态流，版本追踪、API 端点生成、克隆、调试 execute_stream
- ✅ **智能体版本/快照** — VersionRecord 存储，快照/恢复/复制智能体版本
- ✅ **知识库实体** — 一等 KB CRUD、文件上传、智能体绑定、ETL 管道
- ✅ **审计日志** — SQLite 支持的管理员操作审计追踪，查询/导出
- ✅ **提示注入检测** — 14 模式正则检测器，防御越狱/注入攻击
- ✅ **仪表盘端点** — 聚合今日请求、Token 用量、活跃智能体、错误数
- ✅ **连接器安全** — 已移除 to_dict_full()，仅内部 _get_full_config()
- ✅ **连接器管理器** — OAuth2/API Key/Webhook 外部集成生命周期 (CRUD、连接/断开、测试)
- ✅ **API Key 管理器** — API Key 创建 (fk-* 前缀)、轮换、吊销、权限、智能体访问、IP 白名单
- ✅ **样式管理器** — 5 种内置输出样式 (formal-report、technical-doc、creative-writing、json-structured、concise-summary) + 自定义样式
- ✅ **仪表盘概览** — 聚合统计：智能体数量、日请求量、Token 用量、错误率、告警
- ✅ **分析** — 按智能体的使用追踪，支持时间范围 (日/周/月)
- ✅ **告警系统** — 预算警告、会话错误告警、确认
- ✅ **知识注入** — 运行时知识库上下文注入，支持 RAG 策略选择 (hybrid/keyword/semantic)
- ✅ **SwiftUI 端到端** — IPCClient (29 个便捷方法) + AgentBridge (8 个模块) + 4 个新视图 (PlannerView、MemoryView、SafetyView、DeployView) + RAGPipelineView/TemplateMarketView 桥接集成 + AgentStudioView
- ✅ **图编辑器** — DAG 验证、自动布局、可视化编辑器后端 (CRUD + 复制)
- ✅ **指标引擎** — SQLite 支持的推理/会话指标，聚合查询
- ✅ **智能体市场** — 导入/导出 .fusion-agent 包、搜索、分类、安装
- ✅ **数据导入** — 文档阅读器 (txt/md/json/csv/html)、ETL 管道、分块 (fixed-size、sentence、markdown-heading)
- ✅ **集群管理器** — 已迁移至 [fusion-multi-node](https://github.com/dahai80/fusion-multi-node) — Apple Silicon 独立多节点集群
- ✅ **代码沙箱** — AST 安全分析、diff 预览、macOS sandbox-exec 隔离执行
- ✅ **三级感知引擎** — Debounce → AST diff → LLM gate 级联，文件变更显著性检测
- ✅ **FMP 路由 v2** — @Mention 路由、轮询调度、每智能体熔断器、消息去重
- ✅ **知识引擎** — SQLite-vec + FTS5 混合搜索、RRF 融合、作用域命名空间、自动嵌入
- ✅ **LLM 网关** — 统一模型代理，优先路由、能力匹配、回退链、每模型熔断器
- ✅ **集群路由** — 智能体切换，hop_count 限制 (最大 3)、任务委托、自动升级
- ✅ **广场广播** — 多智能体共享日志流，@Mention 触发、3 轮熔断器、人工介入、监督者指定
- ✅ **HITL L1/L2/L3 治理** — 自主 (L1)、diff 预览 (L2)、网关审批 (L3) 安全级别，分类策略
- ✅ **RAG 管道** — KnowledgeEngine 检索 → 上下文组装 → LLM 生成，集成为 DAG 节点类型
- ✅ **Fusion-RAG 集成** — `FusionRAGClient` (HTTP 代理到 fusion-rag `:11436/kb/*`) 语义搜索、混合 BM25+Vector (RRF)、上下文检索、重排序、RAG 问答、目录扫描/监控、项目 KB 映射；守护进程 `kb.search/ask/scan/health` RPC；REST `POST /v1/knowledge-bases/{kb_id}/search|ask|scan`、`GET /v1/knowledge-bases/rag-status`；fusion-rag 不可用时优雅降级
- ✅ **记忆自动压缩** — 分层记忆 (short_term/long_term/archive)，LLM 摘要与年龄/重要性提升
- ✅ **规划器节点** — OpenDevin 风格 "规划-确认-执行" 工作流，风险评估 (low/medium/high)
- ✅ **数据阅读器** — Web、GitHub、Notion、PDF、目录阅读器，LlamaIndex 风格文档导入
- ✅ **AgentPackage 工作区** — 快照/恢复工作区目录、.git 快照、源码管理、技能 DAG 导入/导出
- ✅ **智能体循环 (内生回灌)** - `loop_mode="agent"` LLM 节点在每轮工具调用后重新调用自身，直到 end_turn；每节点 `max_loop_iterations` 上限，stop_reason 驱动终止
- ✅ **逐节点模型卸载 (可选, #149)** - 环境变量 `FUSION_AGENT_UNLOAD_MODEL_AFTER_NODE=1` 在 LLM 节点推进到下一节点后，请求 fusion-mlx 卸载当前模型，降低多模型工作流链的内存峰值。默认关闭（保留连续同模型节点的模型复用）；非致命——卸载失败或模型已被驱逐都不会中断工作流；工具回灌轮不会触发卸载
- ✅ **上下文压缩** - 4 阶段管道 (microcompact → smart-truncate → hard-compact) + `reactive_strip` 413 恢复；确定性优先，MLX 可选；接入智能体循环每轮；`LLMGateway` 中反应式 413 自动重试
- ✅ **Hooks 生命周期** - `HookEngine` 10 个事件 (PRE/POST_TOOL_USE、SESSION_START/END、STOP、PRE_COMPACT、SUBAGENT_*、USER_PROMPT_SUBMIT)；回调 + 命令钩子，正则匹配，block/approve 决策
- ✅ **工作流引擎** — 6 种执行模式 (pipeline、parallel_barrier、loop_until_dry、loop_until_budget、adversarial_verify、judge_panel)；WorkflowConfig + WorkflowRun 生命周期
- ✅ **会话管理器** — 分叉会话 (异步后台任务)、attach/detach 事件流、background_list/kill
- ✅ **遥测引擎** — OTLP 兼容的 spans/traces/metrics；自动计数器 (llm_calls、tool_calls、tokens)；延迟追踪 (avg/p99)
- ✅ **智能体 SDK** — `Agent` + `Tool` + `AgentClient` 编程访问；JSON-RPC 2.0 over UDS；scaffold_agent 模板 (basic/coder/reviewer/researcher)
- ✅ **内置插件** — 5 个工作流清单：code_review (5 智能体 parallel→judge)、feature_dev (3 智能体 7 阶段 pipeline)、security_scan (3 智能体 parallel→adversarial→pipeline)、pr_review (6 智能体 parallel→adversarial→judge)、agent_builder (pipeline→pipeline→adversarial)
- ✅ **安全分类器** — 关键词风险评分 → auto_approve/preview/human_approve 分类
- ✅ **对抗性验证** — N 个怀疑者多数投票模式；可配置 voter_count + threshold
- ✅ **团队限制** — 并发智能体 + 深度限制
- ✅ **AX 无障碍** — 语义标注 + 屏幕阅读器描述
- ✅ **轮中模型切换** — 对话中切换 LLM
- ✅ **工具 Schema 懒加载** — 按需 OpenAI 兼容 Schema 生成

### 工具 (19 个内置)
| 分类 | 工具 |
|------|------|
| **文件** | `file_read`、`file_write`、`file_list` |
| **终端** | `terminal`（Shell 执行） |
| **Git** | `git`（status、log、diff、commit、branch、pull） |
| **文本** | `text_process`、`text_search` |
| **HTTP** | `http_request`（GET/POST/PUT/DELETE/PATCH） |
| **代码** | `code_execute`（子进程沙箱） |
| **数据** | `json_parse`、`csv_parse`、`base64` |
| **工具** | `date_time`、`uuid`、`hash`、`path_ops`、`zip` |
| **数据库** | `sqlite_query` |
| **标注** | `annotation`（文档注释） |

### 触发器
- ✅ **Webhook** — 外部事件触发
- ✅ **Cron** — 定时执行 (cron 表达式)

### 插件系统
- ✅ 动态加载用户自定义 Python 工具
- ✅ **Artifact FC 工具** — 5 个 artifact 工具 (get_source, create, update, create_snapshot, list_all)，支持上下文注入和主动裁剪
- ✅ 插件目录 `~/.fusion-agent-studio/plugins/`
- ✅ 新插件模板生成器

### 迁移 1018 加固 (v0.9.0) — #381-#391
- ✅ **#381 并行工具上下文** — 并行工具分支均收到真实 `ExecutionContext`；`ctx=None` 不再绕过计划模式与角色规则。
- ✅ **#382 LLM 单一入口** — 自愈重试、`chat_engine`、`workflow_engine` 统一经 `LLMFunnel`；`llm_gateway` 直调仅保留在漏斗内部。
- ✅ **#383 Hook 预算失败关闭** — `max_fire_ms` 预算耗尽时，`PRE_TOOL_USE`/`POST_TOOL_USE` 被跳过的 hook 一律拒绝，不再放行。
- ✅ **#384 权限引擎** — 计划模式独立（`FUSION_PLAN_MODE`）、graph/node 规则 SQLite 持久化、A3 规则降噪计量、默认武装规则检查。
- ✅ **#385 Compaction** — 45 分钟真实长会话 proof（`tests/proof/prove_long_session_compaction.py`），摘要经本地 MLX 生成。
- ✅ **#386 画布** — `WorkflowsPage` 移除 JSON 拓扑编辑入口；React Flow 画布新增撤销/重做、连线搜索节点、断点、固定节点与 `from_node`/`stop_after` 调试运行。
- ✅ **#387 SLO 消费** — `telemetry.export_slo` 追加带 schema 版本的 JSONL（`FUSION_SLO_BASELINE_PATH`）供 `fusion-bench` 消费；RPC `telemetry.session_slo_export`。
- ✅ **#388 MCP 漏斗** — `mcp.list_resources`/`mcp.list_prompts` 与其他工具路径一致经过 `ToolFunnel`。
- ✅ **#389 子代理** — 显式 `MAX_SUBAGENT_DEPTH` 深度保护，durable roster + mailbox（`agent_runtime/durable_roster.py`，SQLite WAL），接入 team RPC。
- ✅ **#390 记忆/人设/协议** — 租户/团队隔离、衰减清扫 + 清理建议 + 冲突检测、记忆写入审计、agents.md 导入导出、frontmatter 声明、人设热重载（`PERSONA_RELOADED`）、`x-fusion-*` 扩展字段、严格协议面、插件打包/安装/卸载。
- ✅ **#391 Hook/预算** — 新增 `ERROR`/`CHECKPOINT`/`TEAM_MESSAGE`/`PERSONA_RELOADED` 事件（共 26 个）、日级与图级预算、武装状态下 `permissions=None` 显式拒绝。

### Langflow 对齐画布 (v0.10.0) — #393-#398
审计 `audit/fusion-agent-studio-vs-langflow-audit-1020.md` 端到端闭合；单一 graph JSON schema 仍是唯一事实源（无视图分叉）。
- ✅ **#393 schema 驱动检查器** — 由 `FieldSpec`（`web/src/lib/graphSchema.ts`）生成节点配置表单：基础 + 高级分区、tool-name 下拉（数据源 `tool.list`）、tags/kv/number/select/boolean 控件、折叠的原始 JSON 兜底入口。节点配置不再手写 JSON。
- ✅ **#394 侧栏拖拽上画布** — 分组面板（执行流 vs 智能节点），点击添加 + HTML5 拖拽 `screenToFlowPosition` 光标处落点，对齐 Langflow 侧栏交互。
- ✅ **#395 保存前校验** — 客户端 `validateGraphClient()` 先拦硬错；`graph.update` 服务端校验（默认软——issues 随响应返回、画布渲染为可点击定位问题节点的提示；`strict_validate=true` 硬拒，画布可选开关）。
- ✅ **#396 导入导出 + 模板** — 当前图导出 JSON、文件导入为新图、7 个 `examples/*.json` 模板一键起图。
- ✅ **#397 编排模式 GUI** — Workflows 新增编排（Orchestrations）区：创建多阶段编排（6 模式：pipeline / parallel_barrier / loop_until_dry / loop_until_budget / adversarial_verify / judge_panel，agent 多选）、带输入执行、5s 运行状态轮询、取消、删除；`workflow.*` RPC 加入 web 桥白名单。
- ✅ **#398 单节点试跑 + 边标签 + 分组** — `only_node` SSE 参数经 start 接线子图 + `stop_after` 精确执行单节点（"仅试跑此节点"）；边选择与 condition 分支标签编辑；多选可视化分组（虚线 `fusionGroup` 容器），经增量字段 `NodeConfig.parent` 持久化（运行时忽略）。
- 测试：`tests/test_issue_393_398_langflow_parity.py`（23 个）——含回归：非法 `from_node`/`only_node` 返回 HTTP 400（此前引用不存在的 `ErrorCode.PARAM_INVALID` 属性会 AttributeError）。

### Cowork 工作流工具 (v0.11.0) — #402
- ✅ **`cowork_workflow_run` 工具** — 智能体图可将 fusion-cowork 工作流（DAG 运行）作为工具步骤调用：按 `workflow_id` 或自然语言 `prompt` 启动（cowork 服务端经 `/api/ai/generate-workflow` 生成 DAG），可选 `inputs` 原样随运行体转发；`wait=true` 轮询至终态并返回运行状态 + 最终节点输出 + 产物；`wait=false` 即发即忘，返回 `run_id` 供后续轮询（`action=status`）。人工门禁不阻塞：`paused` 运行、以及节点级 CONFIRM 审批导致停顿的运行返回 `pending`/`pending_approval` 与待审批列表。上游 `FUSION_COWORK_URL`（默认 `http://127.0.0.1:11461`），鉴权 `FUSION_COWORK_WEB_API_KEY`（X-API-Key）。工具注册表：38 个内置工具（有 fusion-browser 时 39 个）。
- 测试：`tests/test_issue_402_cowork_tool.py`（16 个）。

### 壳内嵌修复 + GUI/UX 升级 (v0.12.0 / v0.12.1) — #405 / #406 / #407
- ✅ **#405 内嵌 RPC 路径** — `rpc()` 统一加 `apiBase()` 前缀：union-web 壳 iframe 内宿主桥按原路径在 gateway 根域请求，裸 `/v1/rpc` 会命中 SPA 兜底返回 200 HTML（"Unexpected token '<'"）。与其它 `api.*` 调用同一规则。
- ✅ **#406 运行事件瀑布** — daemon 写每次运行的结构事件日志（`<out>/<team>/evidence/executions/spans/<execution_id>.jsonl`，上限 5000 行，token 帧只计数不落盘），聚合为按节点的 span（`task.events` RPC + `GET /v1/runs/{id}/events`）。运行详情页渲染瀑布：比例条、耗时/令牌/工具调用徽标、失败节点标红并显示错误、一键"重跑至该节点"（复用 #398 `only_node` SSE 契约）。画布新增运行 SSE 驱动的每节点令牌/工具调用徽标（400 ms 合批，避免逐 token 重绘整图）、本次运行汇总条、保存前 diff 卡片（列出增/删/改节点与连线数）再发 `graph.update`。导航改为任务导向：Agents / 工作流 / 画布 / 运行 常驻顶层，其余控制台收进"更多"。
- ✅ **#407 壳 manifest 扩展字段** — `web/manifest.json` 声明 `pages`（18 个可深链 hash 路由，中英标题）、`searchProviders`、`notifications`，由新端点 `GET /v1/search`（工作流 + 运行）与 `GET /v1/notifications/runs`（终态运行，`{count, items}`）支撑，并在 `/api/v1/*` 下提供别名。
- 测试：`tests/test_issue_405_406_407.py`（19 个）。

### 节点事件详情 + 智能体卡片网格 (v0.12.2) — #410 / #411
- ✅ **#410 节点事件详情抽屉** — span 聚合器从结构事件日志中记录每节点 I/O 摘要：工具调用参数（JSON）、工具结果/think 内容、流式令牌拼接，以及事件计数，输入截断 4000 字符、输出 8000 字符。点击瀑布行打开详情抽屉，展示耗时、令牌、工具调用数、事件数，以及输入/输出/错误三类内容块，并保留"重跑至该节点"操作。未记录内容的节点明确提示"该节点没有记录 I/O 摘要"，而不是空白面板。扩展的是 `/v1/runs/{id}/events` 载荷，没有新增端点。
- ✅ **#411 智能体卡片网格** — Agents 控制台改为响应式 2–4 列卡片网格（`sm:2 / lg:3 / xl:4`），首格为虚线"新建"卡片。每张卡片展示名称、描述、模型、状态、运行次数与最近运行时间（客户端基于已有运行列表聚合，不新增后端端点），并保留详情/发布/取消发布/克隆/归档/删除操作。
- 测试：`tests/test_issue_405_406_407.py`（22 个）。

### 智能体崩溃修复 + 错误边界 (v0.12.3) — #413
- ✅ **历史模型对象** — 旧智能体清单把 `model` 存成 `{provider, name, temperature, max_tokens}`，新清单存字符串；直接把对象当 React 子节点渲染触发 #31 错误，在 188 个智能体的真实注册表上整页白屏。新增 `modelLabel()`（`web/src/lib/agentModel.ts`）归一化为 `model.name`，卡片统一使用。
- ✅ **路由级错误边界** — `ErrorBoundary` 按路由 keyed 包裹所有页面，单页渲染错误显示内联重试而不是整模块白屏；切换路由会自动重挂载。
- ✅ **能力桥诊断** — 桥不可达错误现在带上异常类型（`TimeoutError` 的 str 为空），便于定位。
- 测试：`tests/test_issue_413_agents_page_model.py`（3 个）。

### Studio 对标批次 (v0.12.5) — #416 #417 #418 #419
- ✅ **请求风暴修复（#418，P0）** — `useT()` 每次渲染都返回新函数身份，所有依赖 `t` 的 effect 每帧重跑，画布/运行页对 `/v1/graphs` + `/v1/rpc` 无限重取（约 4300 次/秒/端点，10 秒 86,637 次，`ERR_INSUFFICIENT_RESOURCES` 洪泛）。现在 `t` 为按语言 keyed 的 `useCallback`。空闲 10 秒：画布 0 次请求、运行页 2 次（5 秒轮询器按设计）。
- ✅ **仪表盘数据校准（#419，P1）** — `dashboard.overview` 改按 `agent.list` 同规则按名去重后统计（实测 258 → 15）；今日请求 + token 从 TaskStore 任务 + 运行 span 聚合（实测 0/0 → 14 次 / 11,823 tokens）；`mlx.status` 在 daemon 不持有 MLX 进程句柄（独立 `start.sh` 部署）时探测引擎健康，兜底路径同时守住 `pid`；DashboardPage 改读扁平 mlx 载荷 — 模型状态显示已加载模型列表，不再显示暂无模型状态。
- ✅ **Composer 对标（#416，P1）** — 一级导航入口；`@` 引用（图/智能体/知识，去重）、`/` 技能选择器、四类权限预检卡片（与安全控制台、cowork 审批卡共用 vendor `PermissionCards` 组件）、会话分叉；`knowledge.list` 加入 `/v1/rpc` 桥接白名单；流式 + 思考通道不变（经真实引擎往返验证）。
- ✅ **智能体卡片对标（#417，P2）** — 颜色圆点（`color:<hex>` 标签，id 哈希兜底）、工具数、per-agent 运行/token/最近运行用量；5 步创建向导（名称 → 系统提示 → 工具 → 模型 → 颜色）；内联运行按钮（`agent.execute` 弹窗）；`analytics.agent_usage` 改为 TaskStore + 运行 span 聚合，并经图绑定的 `agent_id` 归属图域任务（`list_graphs` 透出 `agent_id`）。
- 测试：`tests/test_issue_419_dashboard_accuracy.py`（9 个）；旧 mlx "未运行" 用例加固为兼容本机引擎在线。3135 通过。

### 能力工具 Schema 修复 (v0.12.4)
- ✅ **schema 级 required 参数** — 注册表能力声明的必填参数采用标准 JSON Schema 数组形式（`"required": ["query"]`），而桥接工具同步只读取逐属性的 `required: true`，导致数组形式的能力注册出空 `properties`，模型无法调用。现在两种形式取并集。覆盖：`tests/test_capability_tool_schema.py`（3 个）。
- ✅ **临时图契约** — 智能体临时图不再串联静态能力工具节点（静态节点以空参数无条件执行）；LLM 节点通过 schema 拿到已注册的桥接工具，并用真实参数调用。形状测试改为断言 `start -> llm`。

### Agent SDK 对标 (v0.13.0) — #421-#434
- ✅ **声明式子代理 (#421)** — `AgentDefinition` + markdown frontmatter（`description`/`prompt`/`tools`/`disallowedTools`/`model`/`effort`/`memory`/`mcpServers`/`skills`/`maxTurns`/`background`/`permissionMode`）。项目级 `.claude/agents/*.md` 覆盖用户级；`team` RPC 可程序化注册并出现在 roster。
- ✅ **工具允许/拒绝 (#422)** — 被排除的工具直接从子代理 schema 中消失（无提示、无调用期拒绝），支持 glob 与 MCP 模式（`mcp__server`、`mcp__server__*`）。
- ✅ **子代理生命周期 (#423/#424)** — 独立 JSONL transcript + 稳定 `agentId`、按完整历史 resume、触达轮次上限标记 `partial`、默认异步 spawn + 状态树/取消。
- ✅ **会话面 (#425)** — `GET /v1/sessions`、`/messages`、`resume`、`fork`、`PATCH` 重命名/标签/摘要；底层为可插拔 `SessionStore`（#429：默认 SQLite + 文件后端支持跨主机续跑）。
- ✅ **文件检查点 (#426)** — 按 run 快照工作目录，支持命名检查点与整体/部分回滚；fork 分叉对话，rollback 分叉文件。
- ✅ **实时注入 (#427)** — `sessions.inject_input` / `POST /v1/sessions/{id}/inject` 在下一 turn 边界消费用户输入。
- ✅ **子代理级压缩窗口与推理强度 (#428)** — `autoCompactWindow` / `effort` 随定义透传到 LLM 请求，不影响全局默认。
- ✅ **Markdown 技能包 (#430)** — `SKILL.md` + frontmatter（`command`/`parameters`/`output-template`），从 `~/.fusion-agent-studio/skills` 与项目目录自动加载，Composer 斜杠命令表单，`skills.commands` / `skills.invoke`。
- ✅ **整包插件 (#431)** — 单个 manifest 安装 agents/graphs/skills/hooks/connectors/MCP；凭证只允许 `env:`/`keychain:` 引用；任一 facet 失败整包回滚；卸载清理全部注册。
- ✅ **fusion-agent CLI (#432)** — `submit / attach / resume / fork / inject / list / show / cancel`（REST+SSE），`--sandbox local|multi-node:<node>`；多节点委派集群路由，不可达时显式失败不回落本地。
- ✅ **TypeScript SDK (#433)** — `sdk/typescript`（`@fusion/agent-studio-sdk`）：类型化 agents/graphs/runs/sessions、SSE 异步迭代、API key 鉴权、重试/超时、可注入传输；`web/src/api.ts` 已改用它，删除手写 fetch 层。
- ✅ **子代理记忆作用域 (#434)** — `memory: user|project|local` 在运行前注入对应作用域记忆、结束后回写持久知识；`off` 不产生记忆流量。
- 测试：见英文 README 同名小节；指南：`docs/guides/13-cli-and-sdk.md`。

### 容器工作区后端 — #495
- ✅ **shell/code 工具可选容器隔离** — `terminal` / `code_execute` / `code_sandbox` 接受 `workspace` 参数（`auto`/`docker`/`local`，也可经 manifest `config: {workspace: docker}` 或环境变量 `FUSION_WORKSPACE_BACKEND` 按 per-tool 选择）。docker 模式每次调用跑一次性容器（`--rm`、`--network none`、512m 内存、256 pids、workdir 挂载到 `/workspace`）；镜像经 `FUSION_WORKSPACE_IMAGE` 配置（默认 `python:3.12-slim`）。Python AST 安全检查在容器执行前仍生效；非容器语言（node/go/swift/cpp）保持本地 sandbox-exec 路径。
- ✅ **优雅降级** — Docker 缺席时 `docker`/`auto` 解析回本地路径并留警告日志；sandbox-exec 回退路径有测试覆盖。可用性探测 60s 缓存，绝不逐调用探测。
- 测试：`tests/test_issue_495_workspace.py`（22 项）— 后端解析/回退、容器命令构造、terminal/code 工具双后端（PATH 垫片假 `docker`）、灾难命令黑名单仍然生效、manifest config 选择。

### ACP 客户端 — #496
- ✅ **外部 agent CLI 作为图节点** — 新增 `acp` 节点类型，经 stdio JSON-RPC 驱动任意 Agent Client Protocol agent（如 Claude Code 的 `npx -y @zed-industries/claude-code-acp`）：`agent_runtime/acp_client.py` 负责拉起 CLI（`command`/`args`/`cwd`/`env`/`timeout` 来自 `tool_params`；默认命令取 `FUSION_ACP_COMMAND`），随后 initialize → new_session → prompt → close_session，返回 stop reason、拼接消息、session id 与 token 用量。依赖 `agent-client-protocol>=0.12.1`（PyPI）。
- ✅ **外部 agent 事件上图事件流** — ACP session update 映射为原生 `AgentEvent`（`agent_message_chunk`→TOKEN、`agent_thought_chunk`→THINKING_TOKEN、`tool_call`→TOOL_CALL_START、`tool_call_update`→TOOL_CALL），SSE 端与运行瀑布流像渲染普通节点一样渲染外部 agent。最终消息写入上下文 messages 并设置 `acp_message`/`acp_stop_reason` 变量，THINK 摘要携带 stop reason、session id 与用量。
- ✅ **优雅失败 + 安全默认** — CLI 缺失、会话死亡、超时均以结构化 `AcpRunResult(success=False, error=…)` → 图 ERROR 事件呈现，绝不裸崩。权限请求默认拒绝（policy `permission: allow` 时自动选第一个选项）；fs/terminal 客户端回调与 elicitation 以 JSON-RPC `-32601`/decline 应答 — 无人值守运行永不阻塞。`error_handler` 节点可重试失败的 `acp` 节点。
- 测试：`tests/test_issue_496_acp.py`（15 项）— 假 ACP agent 走真实 stdio JSON-RPC，覆盖成功/流序/CLI 缺失/会话死亡/超时、图端到端与事件映射、逐类型映射单元。

### 事件树 + 会话分叉 — #497
- ✅ **每次运行都是带链路的事件树** — `AgentEvent` 新增 `event_id`/`parent_id`（默认空，平面流消费者无感知）；runtime 在单一收口（`_run_with_trajectory`）为每个产出事件打上两字段，`execute_graph` 与 `execute_graph_stream` 因此每次运行都携带链式事件史。逐 token 帧永不入树。
- ✅ **SQLite 事件日志 + 分支注册表** — `agent_runtime/event_tree.py`（`EventTreeStore`，复用 AgentStore WAL 连接）持久化三张表：`run_event_log`（逐事件 JSON + 会话 `messages` 快照，run+event 主键）、`run_meta`（血缘：`root_run_id`/`parent_run_id`/`fork_event_id`，task-id 建索引）、`run_branches`（家族分支行 + active 指针）。全部天然跨 daemon 重启存活。
- ✅ **任意已结束/失败运行可分叉续跑** — `run.fork` 把 path-to-root 事件前缀复制到新 run id，注册分支，并返回分叉点会话快照；`graph.execute_async` 接受 `fork_from: {run_id, at_event_id}` 用该快照播种新运行上下文（fail-fast 校验 — 未知 run 在 ≤5s 契约内直接拒绝）。REST：`POST /v1/runs/{run_id}/fork`、`GET /v1/runs/{run_id}/branches`、`POST /v1/runs/{run_id}/branches/{branch_id}/activate`；`run_id` 既接受 execution id 也接受其 task id。
- 测试：`tests/test_issue_497_event_tree.py`（16 项）— store 单元（追加/跳 token/路径/消息/分叉前缀复制/分支激活/task-id 解析/新 `AgentStore` 实例重启持久化）、遗留事件 round-trip、runtime id 打链、daemon 全流程（执行 → END 处分叉 → fork_from 带历史续跑 → 分支列表/激活 → 跨实例持久化）。

### AgentSkills SKILL.md 兼容 — #498
- ✅ **原生 SKILL.md 免修改加载触发** — `SkillMeta` 新增 `triggers` 面，解析 OpenHands/AgentSkills 全部 frontmatter 形态（`triggers:` dict 含 keywords/paths、裸列表、裸字符串、平铺 `keywords:`/`paths:` 键）；触发键被消费，绝不落进 `meta.extra`。`SkillsStore` 接受 user/project 之外的 SKILL.md 目录 — `~/.fusion-agent-studio/plugins/<skill>/SKILL.md` 与原生 `.py` 插件同目录被发现，frontmatter 名与目录名不一致亦可解析。
- ✅ **关键词 + 路径 glob 触发匹配** — `SkillsStore.match_skills(text, path)` 对用户文本做大小写不敏感关键词子串匹配、对工作文件路径做 `fnmatch` glob 匹配。`skills.match` RPC（`{text, path}`）返回命中的技能元数据，并一步完成各命中技能 allowed-tools 到 runtime 权限引擎的注册。
- ✅ **allowed-tools 由权限引擎强制** — `agent_runtime/skill_permissions.py` 把每个声明工具映射为角色域 allow 规则（`roles=["skill:<name>"]`）；`role="skill:<name>"` 的执行自动放行其声明工具，其余升级为 "ask"（注册即布防引擎）。技能面工具（`skill_search`/`skill_invoke`/`skill.invoke`）保持全局放行，流程绝不自锁；注册幂等。
- ✅ **命中技能自动暴露给 LLM** — runtime 注册两个新工具（`tools/skill_tools.py`）：`skill_search`（触发匹配 + 规则注册，返回 name/description/triggers/allowed-tools/command）与 `skill_invoke`（经既有渐进披露 store 渲染技能 prompt）。
- 测试：`tests/test_issue_498_skill_md_compat.py`（24 项）— 触发形态解析矩阵、关键词/路径匹配、插件目录发现、角色域强制（允许→allow、未允许→ask、角色不匹配、面工具、幂等）、LLM 工具、runtime 接线、`skills.match` RPC。

### 受管团队执行 API — #1000

`POST /v1/team-executions` 接收 `team.execution.v1`、结构化 SpawnBrief、团队和成员以及幂等键。保存执行 ID 和状态地址；响应丢失时用 `GET /v1/team-executions/by-key?team=...&idempotency_key=...` 查询原执行。分别查询状态与 `/result`，用 `POST /cancel` 请求取消。结果未知时必须核对原执行，不要提交新请求。缺少 `detail` 时才使用旧字段 `description`；两者不同则拒绝请求。

通过受信任的 Studio 团队配置注册 `metadata.managed_execution`：配置 `organization_id`、`workspace_id`、`project_id` 及以 API 密钥 ID 为索引的 `grants`，可选配置 `artifact_refs` 与 `requires_independent_review`。每项授权列出可访问的 `members` 和 `operations`（`submit`、`query`、`result`、`cancel`、`review`）；密钥还需要 `team:execute:<organization_id>` 权限。独立评审需要另一凭证，并绑定不同的 `reviewer` 成员。向 `/v1/team-executions/{execution_id}/review` 提交 `{"verdict":"approved"}` 或 `{"verdict":"needs_fix"}`。原通用 Web RPC 仍禁止团队写操作。

通用子代理 RPC 不会列出受管工作进程，也不能读取其记录、等待或恢复其执行；通用团队回放接口不能读取受管任务的执行记录。请使用受管执行 API 查询状态和结果、取消及评审。

Web `apikey.*` RPC 需要单独签发且具备 `apikey:manage` 权限的 Studio 运维密钥。网关注入的模块密钥不是运维凭证。可在独立部署的 Studio API Keys 页面使用运维密钥。在 daemon 所在主机上，`fusion-agent apikeys recover --name <name> --permissions apikey:manage` 通过校验对端用户身份的本地 socket 签发运维密钥。

### 确认策略层级 — #499
- ✅ **图级确认策略** — `AgentGraph.confirmation_policy` 在安全审批流之上叠加 OpenHands 对齐的确认层级：`{"tier": "always"|"never"|"risk", "risk_threshold": 0.5, "tool_overrides": {"file_write": "never"}}`。默认 `None` 保持遗留行为 — 仅由安全网关决定审批。按次执行暂存进 `ctx.metadata`（并发安全，与 plan_mode 同法），在唯一审批收口读取。
- ✅ **确定性风险评分，绝不 LLM 判定** — `agent_runtime/confirmation_policy.py` 按固定分带为每个受控动作打分：0.9 破坏性命令模式（`rm -rf`、`drop table`、`git push --force` 等）、0.6 参数含网络出访、0.3 写类工具、0.0 只读。`ConfirmRisk` 在 `risk_threshold` 及以上确认、以下自动放行；`AlwaysConfirm` 全确认；`NeverConfirm` 自动放行待审批裁决。per-tool `tool_overrides` 优先于图层级。
- ✅ **升级 + 决策可见** — `AlwaysConfirm`/`ConfirmRisk` 会把安全漏斗自动放行的动作升级进人工审批流（合成裁决）；硬安全拦截不受影响 — 策略只治理确认这一步。每次决策均记日志，并以 `confirmation_policy: {tier, risk_score, decision}` 出现在 `SAFETY_APPROVAL` 事件 metadata。并行扇出路径无法暂停，被升级调用降级 fail-closed 并明确报错"请改顺序重试"。
- 测试：`tests/test_issue_499_confirmation_policy.py`（51 项）— 策略对象矩阵、风险分带评分、图字段 round-trip/子图传播、收口层级行为（never 自动放行、risk 阈值上下、always 升级自动放行动作、工具覆盖优先、无策略不变）、含审批的端到端图执行，外加变异加固断言（精确报错文案、to_dict 形状、告警前缀、默认参数与分隔符边界）。

### E2E 套件 + 变异测试 — #500
- ✅ **封闭 Playwright E2E，对真实 daemon** — `tests/e2e/` 以子进程拉起真实 daemon（私有 UDS socket、SQLite store、ws/cluster/http 端口、`HOME` 重定向、确定性 `FUSION_AGENT_STUDIO_API_KEY`），配 stub fusion-mlx：临时端口上的线程 HTTP 服务器，回应 OpenAI 形状的 `/v1/models` + `/v1/chat/completions`。五个用例覆盖 #500 验收路径：仪表盘/工作流页面由 daemon 托管的 `web/dist` 渲染、REST 建图出现在工作流列表、REST 执行返回 stub-LLM 事件、同源 SSE 流式（`EventSource` 不能设 header，端点接受 `?api_key=`）、以及完整 HITL 闭环 — `confirmation_policy: always` 挂起工具动作，Safety 页面在浏览器里批准，被阻塞的运行以 `pending_approval`/`approved` 收尾。guard 掉线 fail-closed 行为保持不变（不动产品代码）：PYTHONPATH stub 包鸭类型 `fusion_guard.NativeGuardClient`，供无 guard daemon 的 CI 使用。
- ✅ **`e2e` pytest 标记，自动跳过** — `pyproject.toml` 注册标记，默认 `addopts` 反选（`-m "not e2e"`），标准套件不受影响；`pytest tests/e2e -m e2e` 跑浏览器套件。playwright 或构建产物缺失时 fixture 干净跳过。
- ✅ **变异试点 100%** — `setup.cfg` 将 mutmut 范围锁定 `agent_runtime/confirmation_policy.py`（108 个变异体，#500 核心运行时试点目标）。21 个加固用例修复弱测试发现：存活变异覆盖报错文案、`to_dict` 键名、解析失败日志行、`""` 默认工具名（绝不可与覆盖键碰撞）、风险评分参数拼接的单空格分隔符。最终：108/108 全杀。
- ✅ **CI 作业** — `.github/workflows/ci.yml` 新增 `e2e` 作业（构建 web dist、装 playwright + chromium、跑 `pytest tests/e2e -m e2e`）与 `mutation` 作业（`continue-on-error`，发布 `mutmut results` + junit 产物 — 仅信息性，绝不阻塞合并）。
- 测试：`tests/e2e/test_core_flows.py`（5 项）+ `tests/test_issue_499_confirmation_policy.py` 变异加固增补（21 项）。

### MCP 出站遗留修复 — #488
- ✅ **ToolSearch 默认开启** — 懒加载工具 schema 不再藏在 `FUSION_TOOLSEARCH=1` 后面：默认启用，超过 `TOOLSEARCH_INLINE_LIMIT`（默认 25）的 schema 移出 prompt，LLM 经 `tool_search` 按需发现。`FUSION_TOOLSEARCH=0|false|no` 变为退出开关，恢复全量内联 schema；`daemon.status` capabilities 上报实际状态。`tool_search` 只在顶层 LLM 表面（daemon / api_server，经 `_register_toolsearch()`）注册 — subagent/orchestrator 注册表保持调用方过滤，allowlist/denylist 隔离继续断言精确工具集。
- ✅ **StdioMCPTransport JSON-RPC id 匹配** — `_rpc` 不再把 stdout 首行当答案。持续读取直到携带本请求 id 的响应到达，安全跳过夹在中间的通知（`notifications/initialized`、progress、logging）、空行/非 JSON 行、以及服务端反向请求（外来 id）。安静服务器与标准聒噪服务器均正确配对。
- 测试：`tests/test_issue_343_toolsearch.py` — 默认开启 + 退出开关运行时测试，外加子进程拉起的聒噪 MCP 服务器（每个响应前夹通知与 `sampling/createMessage` 请求），验证连续请求配对稳定。

### 进程标题修复 — #490
- ✅ **`ps`/活动监视器显示产品名** — 所有长驻入口（daemon、独立 REST api、cluster server、`fusion-mcp` stdio server）经 `agent_runtime/proctitle.py` 设置进程标题，`ps -axww -o comm` 显示 `fusion-agent-studio daemon` 而非裸 homebrew `Python`。helper 优先共享 `fusion_core.set_process_title`，回退直接 `setproctitle` 导入，再回退 no-op 日志 — 服务始终能启动。
- ✅ **start.sh 进程匹配更新** — `pgrep -f` 匹配 `agent_runtime.daemon_server|fusion-agent-studio daemon`（macOS 上 setproctitle 重写 argv，改名前的模块调用与改名后的标题都要能匹配）；stop/status/restart 已对改名后 daemon 实测。
- 依赖：核心依赖新增 `setproctitle>=1.3.0`（helper 无它时优雅降级）。
- 测试：`tests/test_issue_490_proctitle.py` — helper 分层（fusion_core → 直接 → no-op）、api_server 接线、真实子进程探针断言标题落入 `ps`、start.sh 模式守卫。

### 推理 Token 计量 — #483
- ✅ **预算账目独立推理轴** — `TokenBudget` 在 prompt/completion 之外独立记录 `reasoning_tokens`；硬上限（会话/日/图）仍按 prompt+completion 总量评估（文档化契约 — 服务端把推理嵌入 `completion_tokens`，再加进总量会双计），拆分经 `budget.status` 可见。
- ✅ **客户端 usage 归一化** — `FusionMLXClient` 在非流式与 SSE 流式两条路径都把服务端 usage 归一为扁平 `reasoning_tokens` 键，接受扁平键（mlx-lm/gateway）或 OpenAI 风格 `completion_tokens_details.reasoning_tokens`；`AgentContext.token_usage()` 跨全部消息聚合拆分。
- ✅ **telemetry/SLO 面暴露拆分** — `llm.call` span 属性携带 `reasoning_tokens`，telemetry 引擎在 `tokens_prompt`/`tokens_completion` 旁计量 `tokens_reasoning` 计数器（`telemetry.metrics` counters 可见）。
- 测试：`tests/test_issue_483_reasoning_tokens.py` — 预算拆分 + 仅总量阈值 + roundtrip、上下文聚合（扁平与嵌套）、客户端归一化、telemetry 计数器、runtime 计量调用签名契约。

### 子代理名册 + 默认开启委派 — #487
- ✅ **派生子代理自动登记 DurableRoster** — `SubAgentRunner.run()` 在 spawn 后立刻以 `running` 状态登记（名称/团队/能力），完成时落定为 `done`/`failed`，团队查询即时可见在线子代理；名册失败仅记日志，绝不中断运行。
- ✅ **`subagent_spawn` 默认开启** — LLM 侧委派工具不再需要 `FUSION_SUBAGENT_TOOLS=1`；用 `FUSION_SUBAGENT_TOOLS=0/false/no` 关闭。注册沿用 toolsearch/skill-tools 模式：顶层 LLM 面（daemon/api_server）调用 `_register_subagent_tools()`，裸 runtime 与子代理注册表保持精确工具集隔离（#341）。
- ✅ **能力标记同步** — `daemon.status` 按同样默认开/可关规则上报 `subagent_tools: true`，GUI 可准确展示委派可用性。
- 测试：`tests/test_issue_487_subagent_roster_default.py` — spawn 后名册可查（团队 + done 状态）、失败运行名册状态、名册故障韧性、默认开 + 各关闭值、幂等注册、裸 runtime 隔离。

### 审批噪声基线测量 — #486
- ✅ **前后基线存在且进 CI** — `tests/proof/prove_approval_noise.py`（CI proof job）用固定 100 次调用工作负载（60 只读 / 20 回环 HTTP / 15 写 / 5 破坏性）跑两遍权限引擎：基线臂（自动分级关闭 — 非拒绝调用全部询问：95 询问/100 调用）对比生产武装引擎（只读 + 回环自动放行：15 询问/100 调用）。
- ✅ **实测结果：审批噪声降低 84.2%**（目标是 ≥ 70%）— proof 打印、CI 断言，任何人可用 `python tests/proof/prove_approval_noise.py` 复现。
- ✅ **指标进 telemetry** — `TelemetryEngine.record_permission_noise()` 把每次询问/百次决策算入 `approval_asks_per_100_calls` gauge（附 `permission_decisions`）；`telemetry.metrics` RPC 从活权限引擎刷新，数字持续可得而非一次性。
- 测试：`tests/test_issue_486_approval_noise.py` — 比率计算、零/全询问边界、gauge 隔离、proof 工作负载降幅断言。

### LifecycleBus 生产消费者 — #485
- ✅ **生命周期总线有了生产订阅者** — `SessionLifecycleFeed`（`agent_runtime/lifecycle_consumer.py`）在 daemon 创建 runtime 时挂到 `LifecycleBus`；总线事件（tool/llm/agent 三域、按会话）镜像进有界会话环，并作为 `lifecycle.event` 转发进 daemon WS 事件环（Last-Event-ID 补发），治理/画布消费端读一条流而非各挖内部。
- ✅ **`sessions.lifecycle` RPC** — 会话分发器新面：返回会话事件序列 + 分域摘要；内存 feed 为空（重启后的 daemon）时自动从总线 JSONL 持久化（`FUSION_LIFECYCLE_JSONL_DIR`）重建状态。
- ✅ **回放 + JSONL round-trip 已验证** — 重启重建（新 feed 从 JSONL 载入一致的事件序列与摘要）与写入/重载/回放一致性均有测试断言，含经新 daemon RPC 的端到端路径。
- 测试：`tests/test_issue_485_lifecycle_consumer.py` — feed 订阅/镜像、sink 转发、daemon 接入事件环、RPC 服务、重启后 RPC 重建、JSONL round-trip 一致性、关闭/缺路径边界。

### 治理页面 Web 组件测试 — #489
- ✅ **vitest + jsdom + Testing Library 基建** — `web/vitest.config.ts`（React 插件、jsdom、`globals`、自动清理）与 `web/src/test/setup.ts`（jest-dom 匹配器、React Flow 所需 ResizeObserver/DOMMatrix 桩、localStorage/sessionStorage 内存兜底）；仅 dev 依赖，新增 `bun run test` 脚本，不动构建路径。
- ✅ **GovernancePage 全覆盖** — 预算页渲染状态并提交 `budget.set`（成功 toast）；权限页渲染 agent + 工具等级，Allow/Deny 触发 `permission.update`；事件页渲染 SLO 卡片 + 遥测计数；工件页打开运行工件三联（图定义/环境快照/会话归档）。两条错误路径：`budget.status` 401 呈现带重试控件的 ErrorState（不是无声白屏），`budget.set` 失败弹错误 toast 且页面数据保留。
- ✅ **WorkflowCanvasPage 安全面覆盖** — 治理面板渲染待审批动作；Approve/Deny 触发 `safety.approve`/`safety.reject`、刷新并 toast 确认；审批失败弹错误 toast 且动作保持待审批（失败的决定绝不丢动作）。面板加载按生产路径驱动（sessionStorage 预选图 → loadGraph → refreshGovernance）。
- ✅ **CI 执行** — web 作业在 typecheck 与 build 之间执行 `bun run test`，页面回归即使通过类型检查也会挂构建。

### 图版本历史 + 画布测试侧栏 — #484
- ✅ **每次保存产出不可变版本记录** — `save_graph` 在与图 upsert 同一个 SQLite 事务内，向新表 `graph_versions`（主键 `graph_id, version`，每图 `MAX(version)+1`）写入不可变快照 — 保存与版本记录同落或同不落。每图历史上限 50 条（写入时裁剪最旧）。以迁移 v4 落地（幂等、失败回滚）；新库直接由基础建表语句建表。
- ✅ **版本 RPC** — `graph.version_list`（新→旧，不含 `data` 大字段）与 `graph.version_restore`（加载记录后作为**新版本**存回 — 被替换的当前状态仍留在历史里，无丢失）。非法/缺失 `graph_id`/`version` 抛出类型化错误。
- ✅ **画布历史面板** — 左侧栏"版本历史"区按新→旧列出版本（带时间戳），一键回滚；回滚后重载画布并刷新列表。
- ✅ **画布测试侧栏** — 右侧栏固定输入测试运行复用 SSE 流：仅试跑选中节点（`only_node`）、跑选中节点下游（`from_node`）、整图试跑，均使用侧栏输入文本；最近节点结果会被捕获并展示供检查。
- ✅ **缓存标记降级说明** — PRD 的节点级缓存标记（§7.4 第 4 项）暂缓：画布已有"仅试跑此节点"+"从此节点跑下游"，覆盖了"不必整图重跑"的价值；LLM 节点输出非确定性，跨运行复用结果有静默旧答案风险；且运行时目前没有可做复用键的节点级结果存储。待性能剖析证明重跑成本显著时再评估。
- 测试：`tests/test_issue_484_graph_versioning.py`（10）+ 3 个画布组件测试（版本列表/回滚 RPC、测试侧栏控件）。

### GUI 人设文件编辑器 — #504
- ✅ **碎片级人设文件 RPC** — N16 人设层是碎片目录结构（`agent.md` + `persona/*.md` + `rules/*.md`），但 GUI 此前只能编辑扁平合并层（`agent.get/set_persona_layer`）。新增三个白名单 RPC 补齐缺口：`agent.list_persona_files {layer,name}` 列出碎片文件（`agent.md` 在前，`persona/`+`rules/` 片段排序在后），`agent.get_persona_file` 与 `agent.set_persona_file` 读/写单个文件。路径白名单正则（`^(agent\.md|(?:persona|rules)/[A-Za-z0-9_-]+\.md)$`）阻断目录穿越与任意扩展名写入 — 任何内容都不会逃出层级目录。
- ✅ **Agent 详情页新增人设页签** — 新 "人设" 页签渲染**生效人设**（应用层、规则/记忆范围/技能声明、`agent.resolve_persona` 的冲突记录）与**层级文件编辑器**：选 global/tenant/team，输入租户/团队名，加载文件列表，在 Markdown 编辑器中打开文件，新建碎片文件，经 `agent.set_persona_file` 保存 — 与 `load_layer` 合并所用磁盘格式端到端往返。
- ✅ **web RPC 白名单 + standalone HTTP 修复（实测发现）** — 三个新方法补入 `WEB_RPC_ALLOWLIST`（/v1/rpc 桥拒绝非白名单方法，否则人设页签必然 404）；`web/src/sdk.ts` 的 standalone+鉴权 `keyedHttp()` 传输现转发 `method`/`body`/`headers`，不再静默强制 GET（此前 standalone 下所有 RPC 都落在 `GET /v1/rpc` → 404；嵌入式 shell 模式不受影响）。
- 测试：`tests/test_issue_504_persona_gui.py`（7）— 文件往返 + 排序、空/缺失层、路径白名单（穿越/扩展名/大小写，无内容逃出层级目录）、global 与命名层契约、多行 rules 保留、web 白名单成员、daemon RPC 往返（list → set → list → get → 非法路径报错 → resolve 声明）。

### Persona 包市场分发 — #503
- ✅ **包格式** — persona 包是一个目录，承载单层栈（`agent.md` + `persona/*.md` 碎片 + `rules/*.md`）加 `manifest.json`（每文件 sha256 校验和 + 包签名，签名为文件列表规范 JSON 的 sha256 — 与 v0.8.9 市场 sha256 同族）。`build_manifest()` 签名；`verify_manifest()` 逐文件复检哈希与签名。
- ✅ **签名发布 + 校验安装** — `PersonaPackManager.publish` 校验源包、复制入存储（`~/.fusion-agent-studio/persona_packs/`）、**对副本再次校验**，并以 tenant + visibility（`private` 包对其他租户不可见）入索引。`install` 在写入任何文件前复检哈希与签名，再解包到 persona 根 — tenant 包落入**安装方租户**作用域（`persona/tenants/<tenant>/`），team 包落 `persona/teams/<team>/`，global 包落根。
- ✅ **拒绝放宽 deny** — 包的 `rules/` 若会移除既有 deny 规则（与 `load_layer` 同一"首个非空行"契约），安装被显式拒绝且不写任何文件；persona 规则只收紧权限，包绝不放宽。重申相同 deny 可通过。
- ✅ **审计链路** — 发布/安装/拒绝均追加到市场 JSONL 审计（`persona_pack_publish` / `persona_pack_install` / `persona_pack_install_refused`，按 #481 租户隔离）。RPC 面：`marketplace.persona_pack_publish` / `.persona_pack_install` / `.persona_pack_list`。
- 测试：`tests/test_issue_503_persona_pack.py`（13）— manifest 往返 + 篡改拒绝（文件哈希/签名/缺 manifest）、发布安装往返（租户作用域）、审计记录、私有包可见性、存储侧篡改拒绝、deny 移除拒绝（单测 + 端到端）、daemon RPC 往返。

### 自动化 REST 面 + Cron 失败告警 — #501
- ✅ **触发器定义可经 REST 编辑** — cron 触发器定义即 JSON 数据，经六条鉴权路由管理：`GET/POST /v1/cron`（列表 / 注册：`id`、`name`、`expression`、`graph_id`、`input_data`、`loop_mode`、`interval_seconds` 等）、`GET /v1/cron/{job_id}`、`DELETE /v1/cron/{job_id}`（缺失返回 404）、`GET /v1/cron/executions?job_id=&limit=`（运行历史）与 `POST /v1/cron/{job_id}/trigger`（手动触发；RPC 层 `status:error` 映射为 HTTP 4xx，绝不静默 200）。所有变更操作写入审计日志（`cron.create` / `cron.delete` / `cron.trigger`）。
- ✅ **计划任务在 daemon 重启后存活** — 任务持久化在 CronManager SQLite 存储（`cron.db`，WAL），启动时重载；daemon 启动即开启调度循环，注册了 cron 表达式的图按计划自动触发，无需用户交互。触发经 `idempotency_key=cron:{job_id}:{fire_time}` 去重后走 `task.submit(TRIGGER_CRON)`（M1-5）。
- ✅ **失败告警钩子** — `CronManager` 接受 `failure_callback(job, execution)`，执行超时/异常时调用（在重试记账之后）；回调异常只记日志并吞掉 — 告警接收端故障绝不拖垮调度循环。daemon 接线 `_on_cron_execution_failure`：广播 `cron.execution_failed` WS 事件（job id/name、graph id、execution id、status、error[:500]）并写审计记录（`actor_id=cron:{job_id}`，result=failure）。Webhook HMAC 触发已在 #455 覆盖，此处不重复。
- 测试：`tests/test_issue_501_automations.py`（10）— REST CRUD 往返 + 404 + 错误映射（TestClient，monkeypatch `_rpc`）、重启持久性（注册 → 关闭 → 同库重载 → 到期任务无人工干预自动触发）、失败回调送达（`exe.status="failed"`）与回调异常隔离。

### 密钥单点解析 — #509
- ✅ **fusion_core.config 采纳** — MLX client key、gateway client/admin key、daemon 侧 key 注入全部收敛到 `fusion_core.config` 单点（`client_key()` / `gateway_admin_key()` / `admin_key()` / `resolve_api_key()`）：`FUSION_CLIENT_KEY`、`FUSION_GATEWAY_API_KEY` 与 `FUSION_ADMIN_KEY` 为标准环境变量名；旧别名（`FUSION_MLX_API_KEY`、`MLX_API_KEY`）仍生效但带一次性弃用告警；dev 档回退匿名或 `~/.fusion-mlx/settings.json`（`auth.api_key` / `shell.gateway_admin_key`），`FUSION_PROFILE=prod` 缺 key 直接 RuntimeError 快速失败。`fusion-core>=0.8.0` 升级为硬依赖（非 PyPI 包，CI 经 `git+https` 安装）。
- 测试：`tests/test_issue_509_config_adoption.py`。

### 能力市场健壮性 + 连接器授权门禁（v0.13.6）— #536 / #537
- ✅ **字典形草案工具 (#536)** — 经连接器构建路径写入的草案，tools 条目为 `{"name": ..., "type": ...}` 对象。`GET /v1/marketplace/agents` 用原始条目做目录标题索引，导致工作区中每个已发布 agent 全部 500（`TypeError: unhashable type: 'dict'`）。现按 `name`（回退 `id`）归一化，完整定义保留在能力条目上，无法识别的条目仅对该 agent 跳过并记警告，不再拖垮整个列表。
- ✅ **调用示例路径 (#537)** — Apikeys 页 curl 示例改为真实部署 agent 的测试路由（`/v1/agents-platform/agents/<agent_id>/test`）；旧写法 `/v1/agents/<agent_id>/test` 照抄即 404。
- ✅ **连接器授权门禁 (#537)** — 构建器中由连接器支撑的能力芯片（`source=connector`）在连接器状态非 `connected` 时显示 🔐/授权而非静默加入；点击弹出授权框（OAuth2 / API key / webhook，按类型取字段）。`connector.create` 接受目录里的稳定 `connector_id`，`connector.connect` 失败时经 RPC 桥 `message` 回传鉴权探测原因；只有授权成功后才把能力写入草案，既有草案中未授权能力同样标 🔐。
- 测试：`tests/test_issue_536_marketplace_dict_tools.py`、`tests/test_issue_537_connector_grant.py`、`web/src/pages/studio/__tests__/BuilderPage.test.tsx`（连接器门禁用例）。

### OAuth2 授权 + 敏感范围审批绑定（v0.13.7）— #539
- ✅ **OAuth2 授权全程可通 (#539 R1)** — 构建器的 OAuth2 弹窗收集 `client_id`/`client_secret`，而后端鉴权探测（`connectors._test_auth`）要求 `auth_config.access_token`，导致每次 OAuth2 授权都卡死在 `Authentication test failed`。弹窗现直接收集访问令牌 — 即契约真正要求的字段 — 授权流（create → connect → attach）全程走通；API key 与 webhook 路径不变。
- ✅ **敏感范围审批绑定 (#539 R2)** — 连接器创建时接受 `sensitive_scopes`（update 亦可改）；敏感范围的连接器没有 `approval_ref` 时 `connector.connect` 拒绝完成，成功后把 `approval_ref` + `approved_at` 记录到持久化配置上作审计凭据。连接器能力把 channel 声明的 `sensitive_scopes` 透传到目录，构建器弹窗对这类能力显示审批单号输入框（未填禁用提交），单号随 connect 调用上送。
- 测试：`tests/test_issue_539_oauth2_sensitive_scopes.py`（7）— OAuth2 全程授权、缺 token 失败原因、敏感连接无单号被拒、单号落盘（去空格+时间戳）、非敏感不受影响、持久化往返、目录透传；`BuilderPage.test.tsx` OAuth2 令牌提交 + 敏感审批门禁。

### 长上下文前缀缓存（v0.13.8）— #541
- ✅ **稳定提示词头契约** — fusion-mlx 提供块感知前缀缓存：只有当组装出的消息列表跨轮次保持字节级相同的头部时，会话才能命中。LLM 节点执行器中两处曾把每轮易变的 artifact 上下文快照（以及内嵌该快照的 artifact-long-text 渲染）直接追加进 `messages[0]`，每轮都作废整段前缀。现改为放进稳定头部（系统提示 + agent 定义 + 常量后缀）之后、对话历史之前的独立 system 消息。契约在 `agent_runtime/_runtime_nodes.py` 消息组装处有文档说明，并由单测断言头部在快照变化时跨调用字节级一致。
- ✅ **逐调用缓存可见性** — 当推理引擎返回 `usage.prompt_tokens_details.cached_tokens`（fusion-mlx OpenAI 兼容 chat 已支持）时，`llm.call` 遥测 span 携带 `prefix_cache_hit_tokens` + `prefix_cache_hit_rate`，长会话缓存行为在运行/指标视图逐 run 可见。
- ✅ **低命中率运维信号** — 长会话（prompt ≥ 4096 token、消息数 > 3）命中率低于 50% 时打 WARNING 并指向提示词顺序契约，头部被搅动无需等仪表盘检查即可发现。
- ✅ **运维侧聚合** — `mlx.status` / `mlx.pool` RPC 现透出 fusion-mlx 前缀缓存聚合指标（`hits` / `misses` / `hit_rate` / `tokens_saved` / 查找延迟分位）以及 admin stats 的逐模型 `partial_tokens_skipped` 计数。
- 测试：`tests/test_issue_541_prefix_cache.py`（9）— 跨调用头部字节一致、易变快照不进头部、历史在易变块之后、span 命中属性有/无、长会话低命中告警（短会话不告警）、池状态前缀缓存透传。

### 验收加固（v0.13.9）— #543
- ✅ **KB/RAG ask 契约钉死 (#543-1)** — 验收报告称 `POST /kb/bases/{id}/ask` 404；对 fusion-rag v0.8.17 实测确认嵌套的 `/kb` 前缀已挂载（`routes.py` 前缀 + `routes_search.py` 无前缀子路由），ask 返回有据可依的回答。新增契约测试钉死客户端路径（`/health`、`/kb/status`、`/kb/bases`、`/kb/bases/{id}/search`、`/kb/bases/{id}/ask`），前缀一旦漂移直接在测试套件 404，而不是运行时静默降级成 `rag_available=false`。实测 e2e：建库 → ingest → chunk_count=1 → 有据 ask 返回 source → 清理。
- ✅ **图创建即校验，422 而非 500 (#543-2)** — `POST /v1/graphs`（含 `/graphs` 别名）保存前做结构校验；缺 start 节点 / 悬空边以 422 + `Graph has no start node` 风格消息拒绝，不再落库后运行时炸 500。内容 schema 校验（工具注册表、条件表达式）仍归 daemon `graph.create` RPC — 沿用原软/严拆分。
- ✅ **类型感知的会话错误契约 (#543-3)** — 对运行会话 id 调 `GET /v1/sessions/{id}/messages`（及 get/resume/fork/rename）返回 `SESSION_TYPE_MISMATCH`（expected=chat_session, actual=run，并指向 `/v1/runs/{id}`）；未知 id 返回 `SESSION_NOT_FOUND` — 不再被误导为 `AGENT_NOT_FOUND`。
- ✅ **API 密钥引导 (#543-4)** — 密钥页新增首跑提示面板：完整密钥仅在创建/轮换时显示一次，列表只存前缀/ID，丢失不可找回只能轮换，密钥以 `Authorization: Bearer` 调用已发布 Agent。
- 测试：`tests/test_issue_543_acceptance.py`（8）— rag 客户端契约路径、knowledge-base ask 委派、图 422（缺 start/悬空边/合法保存）、会话类型不匹配 + 未找到；`ApikeysPage.test.tsx` 引导面板。

### 验收残留第二轮 + Web 工作流画布基座（v0.14.0）— #546、#550、#551
- ✅ **图创建 500 → 422 (#546-2)** — `POST /v1/graphs` 的 `AgentGraph.from_dict` 此前在 try 之外，畸形载荷（如 `nodes: [42]`）直接抛异常变 500。现与结构校验同样以 422 `PARAM_FORMAT_ERROR` 信封拒绝（"Graph data unparseable: …"）。
- ✅ **执行环 start 节点校验 (#546-3)** — `POST /v1/graphs/{id}/execute` 在 runtime 遍历前先做结构校验；先于创建校验落库（或经 daemon RPC 构建）的缺 start/悬空边图返回 422，不再以 `status="error"` 吞掉运行时错误。
- ✅ **KB ask 404 争议：代码层不可复现 (#546-1)** — 路由 `POST /v1/knowledge-bases/{kb_id}/ask` 自 v0.6.x 起注册，`KnowledgeBaseManager.ask` 降级返回 `rag_available=false` 信封，永不 404。测试固定 OpenAPI 契约（ask/search/scan/graphs/execute 路径），回应 issue 的"确认哪些端点真实存在"— 验收到的 404 应指向 shell/gateway 代理路径或旧构建，非本服务。
- ✅ **TS WorkflowGraph 模型 + GraphCodec (#550)** — `web/src/lib/workflowGraph.ts` 镜像 studio 统一模型（studio#421，方案 §6.2）：`WorkflowGraph` / `WorkflowNode` / `WorkflowEdge` / `Port`，端口类型词汇 `.message/.data/.tool/.json/.array/.any`，`schemaVersion` 字段 + 解析告警向前兼容；`GraphCodec`（`toAgentStudioGraph` / `fromAgentStudioGraph`）在进程内与 server `AgentGraphModel` 形状往返。端口兼容矩阵（同型直连、`.any` 逃生口带告警、`.data`→`.json` 迁移映射、其余拒绝并给原因）。金样测试：studio 授权流 fixture 加载、校验并转换为现有 server-schema 校验器接受的图。
- ✅ **NodeDefinition + NodeRegistry — 17 型统一分类 (#551)** — `web/src/lib/nodeRegistry.ts` 注册完整统一集（start、end、llm、agent、tool、mcp_tool、condition、question_classifier、loop、iteration、variable_aggregator、knowledge_retrieval、code、template、http_request、human_input、sub_flow），key 与 studio#427 一致，按分类分组的调色板元数据 + 类型化 `configSchema` 表单（text/multiline/number/boolean/select/secret/tags/model）驱动检查器，无需每节点定制表单。本面仅元数据 — `run()` 留在后端（执行见 W1-4）。共享 `node-taxonomy-17.json` fixture 固定跨面契约。
- 测试：`tests/test_issue_546_acceptance.py`（8）— OpenAPI 路由契约、ask 降级不 404、创建 422 畸形、执行前校验 422、合法执行路径；`web/src/lib/__tests__/workflowGraph.test.ts`（12）+ `nodeRegistry.test.ts`（7）— 解析/校验、端口矩阵、编解码往返 + 丢弃上报、金样跨面、17-key 分类 parity。

### 评审包（v0.14.0）— #549
- ✅ **四个一方评审包，标准 agent bundle 可安装** — `architecture-contract`（接口一致性、数据格式漂移、边界违规、破坏性变更风险）、`security`（STRIDE 排查、authn/authz 缺口、注入/SSRF/路径穿越、密钥泄露）、`domain`（领域正确性，可插拔领域知识笔记）、`red-team`（强制异议 — 必须给出最有分量的客观发现，空结论被拒）。每个包都是标准 bundle（manifest.json + agent.md + skills），经 `bundle.install` 或 `reviewer.seed` 安装。
- ✅ **结构化发现契约** — 每条发现为 `{severity: P0-P3, location, rationale, recommendation, pack}`；纯文本结论解析期被拒，以逐包错误呈现，绝不静默变空评审。
- ✅ **盲审模式** — 默认 `blind: true`：评审包输入 = 产物 + 原始请求；作者理由/说明被排除在每个提示之外（可关闭，以不可信区块渲染）。
- ✅ **并行扇出 + 逐包署名** — N 个包并发运行（`asyncio.gather`）；发现按严重度合并排序并带逐包状态/计数，单包失败被隔离不影响其余。
- ✅ **RPC + UI** — daemon 上新增 `reviewer.packs` / `reviewer.schema` / `reviewer.seed` / `reviewer.run`；studio web 评审包（Review）页（`#/review`）：包勾选、盲审开关、严重度徽章发现列表、逐包摘要。
- ✅ **自研指南** — `docs/guides/13-reviewer-packs.md`（EN）+ `_CN`（中文）：发现契约、RPC 面、领域知识钩子、bundle 布局、客户自研包的输出契约要求。
- 线上验收：真实设计文档 × 4 包并行经 fusion-mlx（Qwen3-0.6B）— 9.4 s 墙钟（并发而非 4× 串行），全部发现符合 schema、署名正确、作者说明未出现在任何评审包输入（盲审验证）。
- 测试：`tests/test_issue_549_reviewer_packs.py`（19）— 发现校验（纯文本拒绝）、解析（围栏/标量/散文）、扇出并发计时 + 署名、盲审/非盲审输入断言、单包失败隔离、严重度排序、4 包注册契约、bundle 生成、dispatcher 接线（run/seed/未知包路径）；`ReviewPage.test.tsx`（3）。

### Flow 存储（v0.14.x）— #555
- ✅ **一等 flow 文档** — `FlowStore`（SQLite，`~/.fusion-agent-studio/flows.db`）持久化 web 画布 WorkflowGraph 文档：create / save / list / load / delete，v1 不引入 schema 迁移框架。
- ✅ **版本快照** — 每次改变图 JSON 的保存都记录快照；`list_versions` + `restore` 将快照回写为新的当前版本（图未变时幂等）。
- ✅ **租户隔离** — flow 携带来自 fusion-identity TenantContext 的 `tenant_id`（本地模式为 `''`）；所有读写按租户过滤，跨租户 load/delete 一律 not-found。
- ✅ **损坏可见** — 损坏的 flow 文档抛出可操作错误（指明从快照恢复或删除）；非法图（空 nodes、节点缺 id/type）在保存期拒绝。
- ✅ **RPC + REST** — daemon 上 `flow.create` / `flow.save` / `flow.list` / `flow.load` / `flow.delete` / `flow.versions` / `flow.restore`；REST `/v1/flows` CRUD + `/versions` + `/restore`（OpenAPI 固定）。一等 API 对象，供 cowork web GUI（#261）与 studio 跨端引用。
- 测试：`tests/test_issue_555_flow_store.py`（9）— 往返、快照+恢复、租户隔离、损坏报错、非法图拒绝、未知版本、daemon 接线、OpenAPI、REST 面。

### Web 画布编辑面（v0.14.x）— #552
- ✅ **面板来自 #551 节点注册表** — 按 17 型统一分类法分组；可执行条目携带服务端节点类型（agent→planner、variable_aggregator→parallel、knowledge_retrieval→rag），无服务端执行器的类型显示为禁用的“规划中”标记（code、template、http_request、human_input、sub_flow、mcp_tool、question_classifier、iteration）；服务端原生 `error_handler` 与 `verify` 保留为一等条目。
- ✅ **网格吸附（16px，与点阵背景一致）** + `Delete`/`Backspace` 删除节点 + 显式 Shift 多选键。
- ✅ **复制副本（⌘/Ctrl+D）与复制/粘贴（⌘/Ctrl+C/V）** — 应用内剪贴板，克隆节点重命名、内部边克隆并重映射，写入撤销历史。
- ✅ **跨端结构一致性** — 金样 fixture 经 #551 编解码往返，同一图 JSON 在 studio 与 web 上结构渲染一致（位置可不同）；见 `web/src/lib/__tests__/fixtures/studio-flow-fixture.json`。
- 有意延后（不在本 issue 验收标准内，归入 W2）：便签节点、按需自动布局。
- 测试：`web/src/lib/__tests__/palette.test.ts`（4 — 注册表覆盖、11 个服务端类型全部可达、planned 集合精确）+ 画布面板组件测试（2）。web 全量 63 vitest，typecheck + build 绿。
### 画布检查器 + 会话级密钥（v0.14.x）— #554
- ✅ **全部统一节点类型内联可配置** — `fieldsForNode` 合并服务端镜像 `NODE_FIELDS` 与 #551 注册表 `configSchema`，所有非平凡类型（agent、mcp_tool、knowledge_retrieval、code、template、http_request、human_input、sub_flow、question_classifier 等）零定制表单即得检查器字段。
- ✅ **密钥字段仅存会话** — 掩码 `type=password` 输入，后端为内存会话存储（`secretStore.ts`）；值绝不写入节点配置、localStorage 或持久化 JSON。纵深防御：`stripSessionSecrets` 在保存时剥除图中所有密钥型键（`api_key`/`auth_token`/`password` 等）— 测试断言泄漏值不出现在 `graph.update` 载荷。
- ✅ **节点卡片摘要实时更新** — 确定性优先级（model > tool_name > agent_id > flow_id > url > …），超 48 字符截断，从节点状态渲染，检查器编辑即时反映到卡片。
- ✅ 注册表新增：`http_request.api_key` 与 `mcp_tool.auth_token` 高级密钥字段。
- 测试：`secretStore.test.ts`（8）+ 画布测试（2 — 卡片摘要渲染、经 #396 diff 确认框的保存载荷密钥剥除）。

### 迭代 + 变量聚合器 + FlowState（v0.14.x）— #556
- ✅ **`iteration` 节点类型（服务端）** — 对 `tool_params.items_var` 列表逐项执行内嵌子图（`graph_json`，走经审计的 `__sub_graph__` 路径含深度门禁）；每项先写 `item`/`item_index` 变量供 `input_mapping` 线程化传入；单项输出取子图最后一个 RESULT（或 LLM THINK）事件并去前缀；结果按 JSON 列表累积到 `output_var`。
- ✅ **`variable_aggregator` 节点类型（服务端）** — 将声明的 `input_vars` 合并为一个输出（单变量→值，多变量→dict），作为 iteration 与 C5 parallel 分支的 gather 对应物。
- ✅ **超限可见失败** — `max_items`（默认 100）：超限输入以 ERROR 事件失败（`cap_breach: true`），绝不静默截断；子图报错即停并保留部分结果。
- ✅ **FlowState** — 在 start 节点声明（`tool_params.flow_state`）；运行开始时从 JSON 对象输入播种；loop / iteration / aggregator 事件在 metadata 携带 `flow_state` 快照。
- ✅ **有界执行** — 项数受 `max_items` 约束，每次子图执行受图 `max_iterations` 约束；cap 上限下的无挂起测试（asyncio.wait_for）。
- ✅ **Web 变量检查器** — 侧栏变量面板随运行 SSE `metadata.flow_state` 实时更新；`iteration` + `variable_aggregator` 画布入口转为可执行（移除 planned 标记），`parallel` 保持一等入口。
- 测试：`tests/test_issue_556_flow_iteration.py`（8）+ 画布测试（1）+ palette 测试更新。

### 托管 SSE 运行（v0.14.x）— #553
- ✅ **执行与 HTTP 连接解耦** — 图流式执行改为后台 `asyncio.Task`（`RunRegistry` / `ManagedRun`），浏览器断开不再杀死运行。每帧携带单调 `seq` 写入 5000 帧回放缓冲。
- ✅ **流中取消** — `POST /v1/graphs/{graph_id}/execute/stream/{run_id}/cancel` 中止后台任务，流内收到 `cancelled` 帧。画布运行中显示取消按钮。
- ✅ **重连不重复** — 流端点接受 `resume_run_id` + `last_seq`，服务端只回放 `last_seq` 之后的帧并标记 `replay: true`（客户端跳过重复渲染）。未知 run 返回 404；越过 `done` 的 resume 立即结束。
- ✅ **画布运行控制** — 客户端捕获 `run_started` 帧；EventSource 出错自动带 resume 重连（3 次退避重试）而非静默失败，超限后事件流中可见报错。**单步执行**按钮精确执行一跳（`only_node` = 第一个非 start 节点）。
- ✅ **运行生命周期治理** — 完成的 run 300 秒 TTL 回收、硬上限 50 个、空闲 15 秒发送 SSE keepalive 注释帧。
- 测试：`tests/test_issue_553_managed_runs.py`（11）+ 画布组件测试（2 — Step 触发 `only_node`、Cancel 关流并 POST 取消端点）。

### 运行循环对齐（v0.14.x）— #561
- ✅ **每个 LLM hop 携带 stop_reason** — THINK 事件新增 `metadata.stop_reason`，语义集：`tool_use`（模型请求工具调用；自动回灌工具结果）、`max_tokens`（finish_reason `length`，输出截断）、`end_turn`（无工具调用正常收尾）。待审批在 `safety_approval` 事件上报 `pause_turn`。终态原因仍在 END 事件（`end_turn` / `max_iterations` / `budget_exceeded` / `cancelled`）。
- ✅ **tool_use 自动续跑图级验证** — `loop_mode="agent"` 的 llm 节点发出 tool_use 即触发工具并自动续跑，无需手工回边；每个 hop 是带独立 stop_reason 的 THINK 事件。线上证据：`tests/proof/prove_run_loop_parity_561.py`（2 hop，`['tool_use', 'end_turn']`，json_parse 工具调用且结果回灌，真实本地模型）。
- 测试：`tests/test_issue_561_run_loop_parity.py`（6）— hop stop_reason 序列、多跳自动续跑（无回边）、非 agent 节点 tool_use 呈现、max_tokens hop、待审批 pause_turn、语义文档化。

### 人机协同输入 + 流程即工具（v0.14.x）— #557
- ✅ **`human_input` 节点（服务端）** — 运行暂停等待人工决策：先落 checkpoint，再发 `safety_approval` 事件（`kind: human_input`，含 `input_id` / `input_var` / `prompt` / `fields`），挂起等待 in-process future。批准（带值）写入 `input_var` 继续运行；拒绝以 ERROR 事件（带原因）可见地终止分支；超时发出 `paused` CHECKPOINT 并结束流（`stop_reason: paused_human_input`）。
- ✅ **跨后端重启恢复** — `resume_from_checkpoint` 新增 `human_inputs={input_var: value}` 参数；新 runtime + 同一 store 重放暂停节点，注入决策后一路跑到 `end_turn`（重启 E2E 已覆盖）。
- ✅ **`human_input.respond` / `human_input.list_pending` RPC** — 经 daemon 应答待决输入；future 先注册后发事件，消费端无竞态。
- ✅ **`sub_flow` 节点（服务端）** — 流程即工具：按 `flow_id` 从 store 加载已保存图，复用经审计的子图执行路径（深度门、输入/输出映射）。输出映射改读子图执行后的变量值（执行前快照兜底）。
- ✅ **画布决策卡片** — 携带 `kind: human_input` 的 `safety_approval` 帧渲染"等待人工输入"卡片（值输入 + 批准/拒绝），经 `human_input.respond` 应答；两类节点的 palette 项转为可执行。
- 测试：`tests/test_issue_557_human_input.py`（10 — 批准续跑、拒绝原因+分支终止、超时暂停、预置变量消费路径、重启 E2E 恢复至 end_turn、sub_flow 值进/出、缺失/未知 flow 报错、RPC respond + list_pending、validate）+ 画布测试（1 — 决策卡片渲染与应答）。

### 模板库 + 运行历史（v0.14.x）— #558
- ✅ **FlowStore v2 `kind` 列** — flow 与 template 共用一个 store；v1 老库自动迁移（`ALTER TABLE flows ADD COLUMN kind`），存量行保持 `kind='flow'`。`list_flows(kind=...)` 过滤（`''` 为不过滤）。
- ✅ **7 个内置图模板（方案 §7.3）** — `basic-llm-prompt`、`rag-qa`、`agent-with-tools`、`supervisor-worker`、`human-approval-flow`、`document-pipeline`、`iteration-map`；经 `register_plan_templates()` 注册，加载时全部 validate 通过。
- ✅ **`flow.template_list` / `flow.template_save` / `flow.template_instantiate` / `flow.template_delete` RPC** — 经 daemon 的模板库：内置 + 租户自存模板，instantiate 克隆出新图（`{name}-instance`、新 id），保存按租户隔离。（`template.*` 命名空间仍归 deploy dispatcher 的 agent 模板所有。）
- ✅ **RunHistoryStore（`agent_runtime/run_history.py`）** — 每次托管运行结束时归档事件帧（上限 500）；推导终态（completed/failed/cancelled）+ 每节点末次状态；`list_runs(graph_id, limit)`、`load_run`、`diff_runs`（逐节点 a/b/changed）。
- ✅ **`run.history_list` / `run.history_get` / `run.diff` RPC** — 画布消费归档；store 首次调用历史 RPC 时惰性创建。
- ✅ **托管运行归档钩子** — `_execute_managed_run` finally 块把 `run.buffer` 写入运行历史（best-effort，失败仅告警）。
- ✅ **画布界面** — 模板库按钮 + 弹窗（内置/自定义徽标，点击实例化）；"存为模板"行；运行历史面板（状态配色、逐节点状态行、回放恢复节点状态 + 治理事件、两次勾选 Diff 表格）；空画布自动打开模板库。
- 测试：`tests/test_issue_558_templates_history.py`（15 — v1 迁移、kind 过滤、内置模板校验、LLM/iteration/人工审批模板实跑、模板 RPC 往返 + 租户隔离 + 名称必填、summarize/save/list/load、500 帧截断、diff、history dispatcher 往返 + 惰性 store）+ 画布测试（2 — 模板库实例化触发 `flow.template_instantiate` + `graph.create`；历史面板回放/Diff 触发历史 RPC）。

### 证据驱动的工具裁剪遥测（v0.18.16）— #799
- ✅ **逐会话工具使用台账** — 每次放行的工具准入都记录（会话，工具）到 `~/.fusion-agent-studio/tool_usage_ledger.json`（原子写入，只保留最近 60 个会话，fail-soft：台账故障绝不影响准入）。工作面工具（file/shell/git 类）同样记录但永不进入裁剪提议。
- ✅ **确定性的未用连击提议** — `tool.pruning_report`（daemon RPC）对每个已加载工具按会话从新到旧走查，连续 ≥5 个会话未用即提议（`mcp_*`/`computer_*` 等低频类阈值 ×3；任何一次使用都会重置连击）。报告附带每工具 schema token 估算与合计 `est_tokens_saved_per_request`，在真正启用裁剪前即可量化潜在节省。设计上只做遥测——把排除项写入设置是另一独立的显式步骤（借鉴 TokenEconomizer 的决策/执行分离；裁剪路径零模型调用）。
- 测试：`tests/test_issue_799_tool_pruning.py`（17 — 台账往返/裁剪/坏文件降级、连击重置、低频类倍率、报告形态、RPC 启停、管线准入记录 + fail-soft）。

### 集成
- ✅ **fusion-mlx** — Apple Silicon 优化模型服务
- ✅ **OpenAI 兼容 API** — 兼容任何 OpenAI 兼容后端
- ✅ **HTTP REST API** — FastAPI `127.0.0.1:11442`（`start.sh` 经 daemon 启动）。路由同时挂 `/v1/*` 与 `/api/v1/*`（别名）
- ✅ **Web UI (#327)** — `web/` 下的 union-web 壳模块（React + 内嵌 `@fusion/web-ui`/`@fusion/web-sdk`）：工作流列表 + goal 提交实时 SSE 流式、运行监控仪表盘、运行详情取消/重放。经 fusion-gateway 壳内嵌于 `/shell/fusion-agent-studio/`（gateway 代理注入模块 key 鉴权），独立开发服务器 `:11460`，构建产物由 daemon 在 `GET /` 托管。#399：web/manifest.json 注册时注入 `upstream` + `api_key` 到 gateway 载荷，动态代理（UpstreamFor）据此解析 `/shell/fusion-agent-studio/`，无需静态 web_shell.modules 配置；upstream 取值 `FUSION_SHELL_UPSTREAM` 环境变量 > manifest > `http://127.0.0.1:11442`，api_key 取值 `FUSION_AGENT_STUDIO_API_KEY` 环境变量 > `~/.fusion-agent-studio/web_module_key` — 绝不写入仓库 manifest 文件。详见 `web/README_CN.md`
- ✅ **macOS 原生** — SwiftUI 应用 + WKWebView 画布集成
- ✅ **i18n** — 中英双语 UI 字符串

- ✅ **智能体商品标准（#570）** — 智能体成为一等商业商品：能力字段（prompt 包、工具白名单、知识库绑定、版本、eval 集引用、文档包）即商品本体；模型绑定是独立可替换字段。一份定义出双 SKU（`local` = MLX 本地模型，零数据出境；`pro` = 网关模型矩阵云模型），仅 `model_bindings` 不同 — 跨 SKU 能力指纹不变。文档五件套（README 中英 + Quickstart + 能力规格 + Eval 报告 + Changelog）是发布门禁：`commodity.publish` 与 `marketplace.publish` 都会拒绝缺项上架。首族：四个审查包（#549）发布为 `reviewer-architecture-contract` / `reviewer-security` / `reviewer-domain` / `reviewer-red-team`，含逐包 eval 集（`eval-sets/`）与诚实的真实模型 eval 报告（`docs/agents/<agent>/`）。RPC：`commodity.validate` / `commodity.from_reviewer_pack` / `commodity.publish`（eval 摘要随上架附着）/ `commodity.eval_report`（按 SKU 绑定跑 eval 集）。详见 `docs/guides/` 与 `docs/agents/`。

---

## 项目结构

```
fusion-agent-studio/
├── agent_runtime/          # 核心引擎
│   ├── graph.py            # AgentGraph 数据模型
│   ├── context.py          # 执行上下文
│   ├── runtime.py          # 状态机引擎
│   ├── executor.py         # 节点执行器
│   ├── orchestrator.py     # 多智能体编排
│   ├── persistence.py      # SQLite 持久化
│   ├── exporter.py         # Python 脚本导出
│   ├── templates.py        # 预设模板 (8)
│   ├── api_server.py       # FastAPI + WebSocket 服务器
│   ├── daemon_server.py    # UDS JSON-RPC 2.0 守护进程 (40 核心 RPC)
│   ├── dispatchers/        # 11 个子分发器
│   │   ├── base.py         # SubDispatcher ABC
│   │   ├── agent.py        # 智能体生命周期处理
│   │   ├── chat.py         # 聊天引擎处理
│   │   ├── deploy.py       # 部署/导出处理
│   │   ├── infra.py        # 基础设施处理
│   │   ├── knowledge.py    # 知识/RAG 处理
│   │   ├── marketplace.py  # 市场处理
│   │   ├── memory.py       # 记忆管理处理
│   │   ├── planner.py      # 规划器处理
│   │   ├── safety.py       # 安全/验证处理
│   │   ├── team.py         # 团队/编排处理
│   │   └── workflow.py     # 工作流引擎处理
│   ├── fusion_code_bridge.py # fusion-code 子进程桥接
│   ├── agent_templates.py  # 8 个智能体配置模板
│   ├── graph_editor.py     # DAG 编辑器后端
│   ├── metrics_engine.py   # 推理指标
│   ├── agent_marketplace.py# 智能体市场
│   ├── data_ingestion.py   # 文档阅读器 + ETL + 分块
│   ├── code_sandbox.py     # AST 检查 + diff + sandbox-exec
│   ├── aware_engine.py     # 三级感知级联
│   ├── fmp_router.py       # FMP v2 (@Mention + 轮询 + 去重)
│   ├── knowledge_engine.py # SQLite-vec + FTS5 混合搜索 + RRF
│   ├── llm_gateway.py      # 统一模型代理 + 回退链
│   ├── swarm_router.py     # 智能体切换 + hop 限制 + 委托
│   ├── undo_manager.py     # 画布撤销/重做
│   ├── variable_manager.py # 变量管理
│   ├── json_schema.py      # 结构化输出
│   ├── debugger.py         # 步进调试器
│   ├── prompt_templates.py # 可复用提示模板
│   ├── sub_graph.py        # 子图支持
│   ├── triggers.py         # Webhook + Cron
│   ├── i18n.py             # 国际化
│   ├── deployer.py         # 一键部署
│   ├── connectors.py       # 外部连接器管理 (OAuth2/API Key/Webhook)
│   ├── apikey_manager.py   # API Key 生命周期 (创建/轮换/吊销)
│   ├── style_manager.py    # 输出样式模板 (5 内置 + 自定义)
│   ├── workflow_engine.py  # 6 模式工作流执行引擎
│   ├── session_manager.py  # 分叉/后台会话管理器
│   ├── telemetry.py        # OTLP 兼容遥测 (spans/traces/metrics)
│   ├── verifier.py         # 对抗性 N 怀疑者验证
│   └── safety.py           # 安全网关 + 风险分类器
├── sdk/                    # 智能体 SDK (编程访问)
│   ├── __init__.py         # Agent、Tool、AgentClient 公共 API
│   ├── agent.py            # Agent 数据类 + run/stream/fork
│   ├── tool.py             # Tool 数据类 + OpenAI Schema
│   └── client.py           # JSON-RPC 2.0 AgentClient
├── plugins/                # 内置工作流插件
│   ├── code_review/        # 5 智能体代码审查 (manifest.json)
│   ├── feature_dev/        # 3 智能体功能开发
│   ├── security_scan/      # 3 智能体安全扫描
│   ├── pr_review/          # 6 智能体 PR 审查
│   └── agent_builder/      # 智能体脚手架向导
├── tools/                  # 工具系统
│   ├── base.py             # BaseTool 抽象类
│   ├── registry.py         # 工具注册表
│   ├── file_tools.py       # 文件操作
│   ├── terminal_tools.py   # Shell 执行
│   ├── git_tools.py        # Git 操作
│   ├── text_tools.py       # 文本处理
│   ├── http_tools.py       # HTTP 请求
│   ├── code_tools.py       # 代码执行
│   ├── data_tools.py       # JSON/CSV/Base64
│   ├── utility_tools.py    # Date/UUID/Hash/Path/Zip
│   ├── db_tools.py         # SQLite + 标注 + 性能监控
│   └── plugin_manager.py   # 动态插件加载器
├── server/                 # fusion-mlx 通信
│   ├── fusion_mlx_client.py# HTTP 客户端
│   └── process_manager.py  # 进程生命周期
├── tests/                  # 1591 个测试
│   ├── test_runtime.py     # 运行时引擎测试
│   ├── test_graph.py       # 图模型测试
│   ├── test_tools.py       # 工具测试
│   ├── test_business_scenarios.py # 端到端业务场景测试
│   ├── test_agent_handlers.py    # 智能体/市场处理器测试
│   ├── test_workflow_engine.py   # 工作流引擎测试
│   ├── test_session_manager.py   # 会话管理器测试
│   ├── test_telemetry.py         # 遥测引擎测试
│   └── ...                 # 18+ 测试文件
└── examples/               # 示意图
    ├── code_assistant.json
    ├── file_organizer.json
    └── terminal_automation.json
```

---

## 与竞品对比

| 维度 | Dify.AI | Coze | n8n | LangFlow | **Agent Studio (我们)** |
|------|---------|------|-----|----------|------------------------|
| **推理引擎** | Ollama/外部 API | 云 API | 外部 API | 外部 API/Ollama | **fusion-mlx (MLX 原生)** |
| **Apple Silicon 性能** | ❌ | ❌ | ❌ | ❌ | **✅ 2-bit 量化，连续批处理** |
| **本地离线** | ⚠️ 部分 | ❌ | ✅ | ✅ | **✅ 100%** |
| **隐私** | ⚠️ 自托管 | ❌ 云端 | ✅ 自托管 | ✅ 自托管 | **✅ 数据不出设备** |
| **桌面原生** | ❌ Web | ❌ Web | ❌ Web | ❌ Web | **✅ macOS SwiftUI** |
| **系统工具** | ❌ | ❌ | ⚠️ 部分 | ❌ | **✅ 终端/文件/Git/Xcode** |
| **多模型** | ❌ (Ollama 单一) | ✅ 云 | ❌ | ❌ | **✅ EnginePool + MemoryEnforcer** |
| **量化** | ❌ (有限 GGUF) | ❌ | ❌ | ❌ | **✅ 40+ 格式，2-bit 量化** |
| **成本** | 云 API 费用 | 云 API 费用 | 免费 | 免费 | **零 API 费用，无限调用** |

---

## 开发

Python 变更仍在 macOS 上运行单元测试、证明脚本和变异测试。Python 或 Web 变更仍在 macOS 上运行端到端测试。没有适用测试时，这些检查由 Ubuntu 按原名称报告，不再排队等待 macOS 执行器。

```bash
# 安装开发依赖
pip install -e ".[test]"

# 运行所有测试
pytest tests/

# 运行带覆盖率
pytest tests/ --cov=agent_runtime --cov=tools --cov=server

# 创建新工具
python -c "from tools.plugin_manager import PluginManager; from tools.registry import ToolRegistry; pm = PluginManager(ToolRegistry()); pm.create_plugin_template('my_tool')"
```

### 测试统计
- **3545 个测试**，0 失败
- **94%+ 语句覆盖率**
- **Python 3.11+** 兼容
- **16 个业务场景集成测试** 覆盖：智能体生命周期 (创建→配置→执行→删除)、技能管理、灵魂管理、市场 (发布→搜索→安装)、记忆 (存储→召回→删除)、安全 (检查→评估→策略)、规划器、部署导入/导出、模板、图 CRUD、智能体过滤、环境健康、RAG、ping

---

## 维护版发布

按[维护版流程](packaging/homebrew/README.md#maintenance-releases)在主干 PR 锁定完整文件树，维护 PR 和合并提交分别跑 CI。手动运行只构建。发布后核对 PyPI 实物、平台归档和公式更新 PR，全部通过才算分发完成。

## 许可证

Apache License 2.0

## 致谢

- [fusion-mlx](https://github.com/dahai80/fusion-mlx) — Apple Silicon 模型服务
- [MLX](https://github.com/ml-explore/mlx) — Apple 机器学习框架
- [Dify.AI](https://github.com/langgenius/dify) — 可视化智能体编排参考
