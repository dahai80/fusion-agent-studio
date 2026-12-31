---
doc_id: fusion-agent-studio/readme
product: fusion-agent-studio
class: platform
entry: service
doc_type: readme
title: {zh: Fusion-MLX Agent Studio, en: Fusion-MLX Agent Studio}
audience: engineer
status: draft
version: 0.14.17
updated: 2026-11-07
owner: "@dahai"
source_of_truth:
  - README.md
---

<div align="center">

# Fusion-MLX Agent Studio


Part of the **Fusion** ecosystem: local-first AI infrastructure for Apple Silicon. Fusion-MLX Agent Studio — Local Agent Development Platform for Apple Silicon Explore the full stack on the [dahai80 GitHub profile](https://github.com/dahai80).
<!-- readme-search-keywords -->
**Local Agent Development Platform for Apple Silicon**

Run, build, and orchestrate AI agents entirely on your Mac — no cloud, no API fees, no data leaving your device.

[![Version](https://img.shields.io/badge/v0.14.0-blue.svg)]()
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/Tests-3135-success.svg)](tests/)

**[中文文档](README_CN.md)** · [Quick Start](#quick-start) · [Architecture](#architecture) · [Documentation](docs/) · [Examples](examples/) · **[Guided Tutorials](docs/guides/README.md)**

</div>

---

## Adaptive research RPC

`research.adaptive` accepts a `question` and optional integer `max_steps` (default 10, minimum 4, capped at 20). Each run uses transient history, reserves steps for assessment and synthesis, and returns `status: "error"` on generation failure. Steps count completed turns, not transport retries. Research requires an explicit `finish_reason: "stop"` and, for streaming, a separate `[DONE]` event terminated by a blank line. The client expects one `data:` line per event and verifies the immediate HTTP peer, not the peer's upstream connection. A usage-only frame may follow the finish reason. Missing or malformed completion evidence fails the run even when KV hints are off. Generated citations are not verified web results.

For a trusted local Fusion gateway with KV branch support, set `FUSION_RESEARCH_KV_BRANCH=1` in the daemon environment. Each run requests a separate opaque eviction hint. Synthesis ends the hint without a separate generation. Cancellation or failure can leave it until engine expiry. Only the default HTTP loopback transport is eligible; the hint does not pin routing or guarantee a cache hit. Unset the variable to stop requesting hints. Ordinary chat does not opt in.

## LLM timeout contract

The LLM client owns the transport deadline: `FUSION_LLM_DEADLINE_S` (default 900s, legacy alias `FUSION_LLM_TIMEOUT`) is the total per-attempt budget, and the built-in retry ladder (`FUSION_LLM_RETRY_MAX`, default 3) repeats transient failures inside it. For the retry ladder to be meaningful, the **outer caller wait must exceed `FUSION_LLM_DEADLINE_S × 2`** — a retry that starts at the caller's boundary can never deliver.

A fully-stalled upstream (no first byte, no error) is a distinct failure mode from slow generation; in non-streaming mode the two are indistinguishable. Set `FUSION_LLM_FIRST_BYTE_S` (seconds, default 0 = disabled) to cap the per-read wait: a stalled attempt fails early and retries while the caller is still waiting. Only enable it when legitimate upstreams always start producing bytes within the budget (e.g. streaming/first-token upstreams behind the gateway) — a non-streaming upstream that sends nothing until full completion would have slow generations cut off. Native streaming transport is the proper fix and remains future work.

## Quick Start

### Prerequisites

- macOS with Apple Silicon (M1–M5)
- Python 3.11+
- [fusion-mlx](https://github.com/dahai80/fusion-mlx) (for model serving)

### Install

```bash
# Clone
git clone https://github.com/dahai80/fusion-agent-studio.git
cd fusion-agent-studio

# Install
# From PyPI (published automatically on each GitHub release):
pip install fusion-agent-studio
# From source (repo checkout):
pip install -e .

# With local vector search (sqlite-vec + FTS5 + RRF hybrid)
pip install -e ".[rag]"

# With fusion-plugins-ecosystem bridge (PluginManifest/MCP/Claude gateway)
# fusion-plugins-ecosystem resolves from PyPI (>=0.3.0)
pip install -e ".[plugins]"

# With the shared harness kernel (fusion-harness: funnels/hooks/permissions/compactor)
# fusion-harness is a base dependency, resolved from PyPI (pin >=0.14.0,<0.17)
# — nothing extra to install

# Run tests
pip install -e ".[test]"
pytest tests/
```

### Minimal Example

```python
import asyncio
from agent_runtime import AgentRuntime, AgentGraph, NodeConfig
from tools import create_default_registry
from server.fusion_mlx_client import FusionMLXClient


async def main():
    # 1. Connect to fusion-mlx (must be running)
    mlx = FusionMLXClient(base_url="http://localhost:11434/v1")

    # 2. Build a simple agent graph
    graph = AgentGraph(name="My First Agent")
    graph.add_node("start", NodeConfig(type="start", label="Start"))
    graph.add_node("llm", NodeConfig(type="llm", label="Think", model="qwen3.5-9b"))
    graph.add_node("end", NodeConfig(type="end", label="End"))
    graph.add_edge("start", "llm")
    graph.add_edge("llm", "end")

    # 3. Execute
    registry = create_default_registry()
    runtime = AgentRuntime(mlx, registry)
    async for event in runtime.execute_graph(graph, "Hello!"):
        print(f"[{event.type.value}] {event.content[:100]}")


asyncio.run(main())
```

### Start fusion-mlx (required)

```bash
# Terminal 1: Start the model server
fusion-mlx serve --model qwen3.5-9b --port 11434

# Terminal 2: Run your agent
python my_agent.py
```

---

## Architecture

```
┌───────────────────────────────────────────────────────────────┐
│  fusion-studio (SwiftUI GUI)                                  │
│  IPCClient ──UDS JSON-RPC──> /tmp/fusion-studio.sock         │
│  AgentBridge ──IPCClient──> graph.* / mlx.* / planner.* ...  │
└──────────────────────────┬────────────────────────────────────┘
                           │ UDS JSON-RPC 2.0
┌──────────────────────────▼────────────────────────────────────┐
│  fusion-agent-studio (Python daemon)                          │
│                                                               │
│  ┌─────────────────────┐   ┌─────────────────┐               │
│  │  Agent Runtime      │   │  Tool System     │               │
│  │  ┌───────────────┐  │   │  ┌───────────┐  │               │
│  │  │ State Machine │  │   │  │ 37 tools  │  │               │
│  │  │ Graph Executor│  │   │  │ Registry  │  │               │
│  │  │ Orchestrator  │  │   │  │ Plugin    │  │               │
│  │  │ Debugger      │  │   │  └───────────┘  │               │
│  │  │ Persistence   │  │   │                 │               │
│  │  └───────┬───────┘  │   └─────────────────┘               │
│  └──────────┼──────────┘                                     │
│             │ HTTP API                                        │
│  ┌──────────▼──────────────────────────────────────────────┐  │
│  │  FusionMLX Client (httpx → localhost:11434)             │  │
│  │  Never imports MLX/engine/pool — pure HTTP               │  │
│  └─────────────────────────────────────────────────────────┘  │
│                                                               │
│  Daemon Server (UDS JSON-RPC 2.0)                             │
│  11 Sub-Dispatchers: agent · chat · deploy · infra ·          │
│  knowledge · marketplace · memory · planner · safety ·        │
│  team · workflow + 40 core RPCs                               │
└──────────────────────────┬────────────────────────────────────┘
                           │ HTTP
┌──────────────────────────▼────────────────────────────────────┐
│  fusion-mlx (model serving)                                   │
│  /v1/chat/completions  /v1/models  /admin/api/*               │
│  MLX runtime · EnginePool · 40+ quant formats                 │
└───────────────────────────────────────────────────────────────┘
```

### Key Modules

| Module | Description | Files |
|--------|-------------|-------|
| `agent_runtime/` | Core engine: graph, state machine, orchestrator, debugger, persistence, API server, daemon server (UDS JSON-RPC), 11 sub-dispatchers, templates, bridge, editor, metrics, marketplace, data ingestion, sandbox, aware, FMP, knowledge, gateway, swarm, plaza, planner, RAG pipeline, connectors, apikey manager, style manager, workflow engine, session manager, telemetry | 54 files |
| `agent_runtime/dispatchers/` | 11 Sub-Dispatchers extracted from DaemonServer — agent, chat, deploy, infra, knowledge, marketplace, memory, planner, safety, team, workflow | 13 files |
| `agent_runtime/sdk/` | Agent SDK: Agent, Tool, AgentClient for programmatic access over JSON-RPC | 3 files |
| `agent_runtime/plugins/` | Built-in workflow plugins: code_review, feature_dev, security_scan, pr_review, agent_builder | 5 manifests |
| `tools/` | Built-in tool system: 38 tools + plugin system (file, terminal, git, http, code, db, computer-use, artifact, plan, utility, cowork) | 18 files |
| `server/` | fusion-mlx HTTP client + process manager | 2 files |

---

## Features

### Agent Runtime
- ✅ **State machine engine** — LLM → tool → observe → decide loop
- ✅ **9 node types** — Start, LLM, Tool, Condition, Loop, End, Error Handler, RAG, Planner
- ✅ **Multi-agent orchestration** — Sequential, parallel, master-worker
- ✅ **Step debugger** — Breakpoints, pause/resume, step-over
- ✅ **Variable manager** — Cross-node variable passing with interpolation
- ✅ **JSON Schema** — Structured output enforcement
- ✅ **Sub-graphs** — Reusable composed workflows
- ✅ **Checkpoint/resume** — SQLite persistence for long-running agents
- ✅ **Python export** — Export graphs as standalone scripts
- ✅ **Template system** — 8 preset templates (code review, file organizer, etc.)
- ✅ **Fusion-code bridge** — Subprocess bridge to fusion-code CLI agent
- ✅ **API server** — FastAPI + WebSocket for graph management and streaming execution
- ✅ **v1 API versioning** — All endpoints under /v1 prefix with pagination (page/limit/sort)
- ✅ **Standard error responses** — 30 error codes with Chinese user_message, aligned with Anthropic API format
- ✅ **Auth middleware** — x-api-key header auth, API key validation with IP whitelist and agent restrictions
- ✅ **Rate limiter** — Token bucket per-key and per-agent QPS limiting
- ✅ **Daemon server** — UDS JSON-RPC 2.0 server for fusion-studio GUI integration, 11 sub-dispatchers + 40 core RPCs
- ✅ **Sub-Dispatcher architecture** — DaemonServer decomposed from 191 RPCs into 11 independent sub-dispatchers (agent, chat, deploy, infra, knowledge, marketplace, memory, planner, safety, team, workflow) with backward-compatible `__getattr__` proxy
- ✅ **Agent lifecycle** — draft → published → archived status flow with version tracking, API endpoint generation, clone, debug execute_stream, and `agent.unpublish` RPC (#159) to revert published/archived back to draft
- ✅ **Agent version/snapshot** — VersionRecord store, snapshot/restore/duplicate agent versions
- ✅ **Knowledge Base entity** — First-class KB CRUD, file upload, agent binding, ETL pipeline
- ✅ **Audit logging** — SQLite-backed admin action audit trail with query/export
- ✅ **Prompt injection detection** — 14 pattern regex detector for jailbreak/injection attempts
- ✅ **Dashboard endpoint** — Aggregated today requests, token usage, active agents, errors
- ✅ **Connector security** — Removed to_dict_full(), internal _get_full_config() only
- ✅ **Connector manager** — OAuth2/API Key/Webhook external integration lifecycle (CRUD, connect/disconnect, test)
- ✅ **API Key manager** — API key creation (fk-* prefix), rotation, revocation, permissions, agent access, IP whitelist
- ✅ **Style manager** — 5 builtin output styles (formal-report, technical-doc, creative-writing, json-structured, concise-summary) + custom styles
- ✅ **Dashboard overview** — Aggregated stats: agent counts, daily requests, token usage, error rates, alerts
- ✅ **Analytics** — Per-agent usage tracking by time range (day/week/month)
- ✅ **Alert system** — Budget warnings, session error alerts, acknowledgement
- ✅ **Knowledge injection** — Runtime knowledge base context injection with RAG strategy selection (hybrid/keyword/semantic)
- ✅ **SwiftUI end-to-end** — IPCClient (29 convenience methods) + AgentBridge (8 modules) + 4 new Views (PlannerView, MemoryView, SafetyView, DeployView) + RAGPipelineView/TemplateMarketView bridge integration + AgentStudioView (agent CRUD + configure + execute + BackendAgentDetailView + ConfigureAgentSheet)
- ✅ **Graph editor** — DAG validation, auto-layout, visual editor backend (CRUD + duplicate)
- ✅ **Metrics engine** — SQLite-backed inference/session metrics with aggregation queries
- ✅ **Agent marketplace** — Import/export .fusion-agent packages, search, categories, install
- ✅ **Data ingestion** — Document readers (txt/md/json/csv/html), ETL pipeline, chunking (fixed-size, sentence, markdown-heading)
- ✅ **Cluster manager** — Moved to [fusion-multi-node](https://github.com/dahai80/fusion-multi-node) — standalone multi-node cluster for Apple Silicon
- ✅ **Code sandbox** — AST safety analysis, diff preview, macOS sandbox-exec isolation for code execution; multi-language support (#161) — python/shell/bash/javascript/swift/go (interpreted) + cpp/c (compiled via clang), with `agent.code_languages` RPC returning the environment's actually-available languages so the frontend renders the selector dynamically
- ✅ **3-Tier aware engine** — Debounce → AST diff → LLM gate cascade for file-change significance detection
- ✅ **FMP router v2** — @Mention routing, round-robin turns, per-agent circuit breaker, message dedup
- ✅ **Knowledge engine** — SQLite-vec + FTS5 hybrid search, RRF fusion, scoped namespaces, auto-embedding
- ✅ **LLM gateway** — Unified model proxy with priority routing, capability matching, fallback chain, per-model circuit breaker
- ✅ **Swarm router** — Agent handoff with hop_count limit (max 3), task delegation, auto-escalation
- ✅ **Plaza broadcast** — Multi-agent shared log stream with @Mention triggers, 3-round circuit breaker, human break-in, supervisor designate
- ✅ **HITL L1/L2/L3 governance** — Autonomous (L1), diff preview (L2), gateway approval (L3) safety levels with category-based policies; **`SafetyGateway` wired into the runtime (#174)** — the daemon now passes `safety_gateway` to `AgentRuntime`, so `evaluate_action` fires on tool calls in the loop and approve/reject RPCs operate against the live runtime; env `FUSION_SAFETY_LEVEL` (default L1) / `FUSION_SAFETY_INJECTION` (default off) preserve prior behavior
- ✅ **Standing reviewer (#353/#349)** — deterministic review on the event stream flags `graph_mismatch` (undeclared transitions / unknown nodes) and `untraceable_conclusion` (conclusion markers sharing no distinctive token with tool/RAG evidence). Node-level resident mode (`verify` node `resident=true`) takes precedence; otherwise the runtime-level reviewer attaches automatically (`FUSION_RUNTIME_REVIEW=0` disables). No LLM calls.
- ✅ **List dedupe & residue purge (#335)** — `graph.list` and `agent.list` dedupe identical names for display (newest kept, `duplicate_count` reported; `dedupe=false` returns the raw inventory). `graph.purge_test` and `agent.purge_test` batch-remove test residue by exact name or prefix with `dry_run`.
- ✅ **RAG pipeline** — KnowledgeEngine retrieval → context assembly → LLM generation, integrated as DAG node type
- ✅ **Fusion-RAG integration** — `FusionRAGClient` (HTTP proxy to fusion-rag at `:11436/kb/*`) with semantic search, hybrid BM25+Vector (RRF), contextual retrieval, reranking, RAG Q&A, directory scan/watch, project KB mapping; daemon `kb.search/ask/scan/health` RPC; REST `POST /v1/knowledge-bases/{kb_id}/search|ask|scan`, `GET /v1/knowledge-bases/rag-status`; graceful fallback when fusion-rag unavailable
- ✅ **Memory auto-compression** — Tiered memory (short_term/long_term/archive) with LLM-based summarization and age/importance promotion; **wired into the runtime execution loop (#174)** — `MemoryEngine` (auto-recall at session start, auto-store at session end, compaction summaries) is now constructed by the daemon and passed to `AgentRuntime`, so memory recall/store actually fires; cross-thread SQLite writes serialized via RLock + `check_same_thread=False`, `memory.db` co-located with `store.db` (test-isolated alongside `store_path`)
- ✅ **Planner node** — OpenDevin-style "plan-confirm-execute" workflow with risk assessment (low/medium/high)
- ✅ **Data readers** — Web, GitHub, Notion, PDF, Directory readers for LlamaIndex-style document ingestion
- ✅ **AgentPackage workspace** — Snapshot/restore workspace dirs, .git snapshots, source management, skill DAG import/export
- ✅ **Skill terminal action (#152, #156)** — `skill.execute` step supports `action="terminal"` (runs `command` via TerminalTool, `cwd`/`timeout` passthrough) with `capture_to` variable interpolation. Interpolation works all three directions (#156): `terminal→generate` (into prompt), `terminal→terminal` (into command), and `generate→terminal` (generate step `capture_to` captures LLM output for a later terminal command); enables self-contained `terminal(fetch) → generate(score) → terminal(publish)` pipelines in one skill
- ✅ **Agent Loop (内生回灌)** - `loop_mode="agent"` LLM node re-invokes itself after each tool round until end_turn; per-node `max_loop_iterations` cap, stop_reason-driven termination, Compaction/Hooks 接入点
- ✅ **Per-node model unload (optional, #149)** - Env `FUSION_AGENT_UNLOAD_MODEL_AFTER_NODE=1` asks fusion-mlx to unload the served model after an LLM node advances, lowering peak memory on multi-model workflow chains. Default OFF (preserves model reuse across consecutive same-model nodes); non-fatal — a failed/already-evicted unload never aborts the workflow; never fires during tool-call re-entry on the same node
- ✅ **Per-node model override (#176)** — LLM nodes with an explicit `model` now route to that model instead of the graph-level first-LLM fallback; nodes without a model inherit the graph model. Multi-LLM-node workflows run each node on its configured model
- ✅ **Context compaction** - 4-stage pipeline (microcompact → smart-truncate → hard-compact) + `reactive_strip` 413 recovery; deterministic-first, MLX optional; wired into Agent Loop each round; reactive 413 auto-retry wired into `LLMGateway` (strip + retry same model before fallback); compaction summaries persisted to `memory_engine` (auto-summary, scope=`compaction`)
- ✅ **Hooks lifecycle** - `HookEngine` with 10 events (PRE/POST_TOOL_USE, SESSION_START/END, STOP, PRE_COMPACT, SUBAGENT_*, USER_PROMPT_SUBMIT); callback + command hooks, regex matcher, block/approve decisions, `~/.fusion-agent-studio/hooks.json` config; exposed via daemon `hooks.list/register/test`; **all 7 lifecycle events now fire in the execution loop (#175)** — SESSION_START/USER_PROMPT_SUBMIT at session open, SESSION_END on clean completion, STOP on iteration cap (graph + agent-loop), PRE_COMPACT before every compaction site, SUBAGENT_START/STOP around sub-graph execution
- ✅ **Workflow engine** — 6 execution patterns (pipeline, parallel_barrier, loop_until_dry, loop_until_budget, adversarial_verify, judge_panel); WorkflowConfig + WorkflowRun lifecycle; daemon `workflow.*` RPC (9 methods)
- ✅ **Session manager** — Fork sessions (async background tasks), attach/detach event streams, background_list/kill; daemon `session.*` RPC (5 methods)
- ✅ **Telemetry engine** — OTLP-compatible spans/traces/metrics; **runtime-instrumented** (graph.execute/llm.call/tool.call spans — counters/latencies/tokens populated live); export to JSON/OTLP/console with HTTP-JSON push; daemon `telemetry.*` RPC (5 methods)
- ✅ **Agent SDK** — `Agent` + `Tool` + `AgentClient` classes for programmatic access; JSON-RPC 2.0 over UDS; scaffold_agent templates (basic/coder/reviewer/researcher); daemon `sdk.*` RPC (3 methods)
- ✅ **Built-in plugins** — 5 workflow manifests: code_review (5-agent parallel→judge), feature_dev (3-agent 7-phase pipeline), security_scan (3-agent parallel→adversarial→pipeline), pr_review (6-agent parallel→adversarial→judge), agent_builder (pipeline→pipeline→adversarial)
- ✅ **Safety classifier** — Keyword-based risk scoring → auto_approve/preview/human_approve classification; daemon `safety.classify_action` RPC
- ✅ **Adversarial verify** — N-skeptic majority vote pattern; configurable voter_count + threshold; daemon `verify.adversarial_verify` RPC
- ✅ **Team limits** — Concurrent agent + depth limits; daemon `team.set_limits/get_limits` RPC
- ✅ **AX accessibility** — Semantic annotations + screen-reader descriptions for agent outputs; daemon `session.accessibility` RPC
- ✅ **Mid-turn model switch** — Switch LLM mid-conversation; daemon `mlx.switch_model` RPC
- ✅ **Tool schema lazy load** — On-demand OpenAI-compatible schema generation; daemon `tool.get_schema` RPC
- ✅ **True streaming (#182)** — Per-token delivery across all boundary layers, no buffering. `execute_graph_stream` (stream=True) emits a `TOKEN` event per LLM delta; the WS path `/ws/execute/{graph_id}` now calls it (pushes `TOKEN` events instead of one buffered `THINK`); new SSE endpoint `GET /v1/graphs/{graph_id}/execute/stream?input=...` returns `text/event-stream` with per-event `data:` lines (TOKEN/THINK/TOOL_CALL/TOOL_RESULT/.../done); `agent.execute_stream` RPC yields TOKEN events. For incremental push-as-you-go use SSE or WS; the SDK `Agent.stream()` collects the full RPC event list
- ✅ **Soul unified loading + memory type classification (#200, C16)** — `resolve_soul_prompt(agent_id, fallback)` loads `~/.fusion-agent-studio/agents/<id>/.fusion-agent/soul.md` (soul.md takes precedence over `manifest.system_prompt`) and is now injected across **all execution paths**, not just `agent.execute`: chat (`_inject_soul` prepends soul as a system message, merging an existing one), workflow (`_run_agent` soul override + start-node backfill), and background sessions (`_run_background`). Memory gains a semantic `memory_type` column (user/feedback/project/reference, default project) on `MemoryEntry` + SQLite, with `store`/`recall`/`list_recent`/`count`/`recall_relevant` filtering by type, old-db ALTER migration, and a `classify_memory_type` heuristic auto-applied in `_auto_store_memory` (user-classified before feedback — "I prefer X" is identity, not a correction). RPC `memory.*` passes `memory_type` through.
- ✅ **stop_on_tool_error graph flag (#202)** — Opt-in `AgentGraph.stop_on_tool_error: bool` (default `False`, backward compatible). When `True`, a direct tool node that errors (raises, `"Error:"` prefix, or `{"error":...}` JSON) sets `ctx.error`, emits a tagged `ERROR` event (`metadata={"tool_error": True, ...}`), and **returns before `output_mapping`** so no downstream variable is written — `execute_graph` stops the cascade the same way the LLM-driven tool path already does. An exact boolean `ToolResult.success` takes precedence over display-text prefix classification across direct, sequential LLM, parallel, and self-repair tool execution, including durable session-log status; plain strings retain legacy behavior. Executor-reported success is not proof of an external world-state effect. Previously a tool error was silently flattened into a normal result and the DAG kept going, finishing `status=success` with 0 real output (cron-driven fan-growth graphs burned GPU past a gate then reported success). `daemon_server._handle_graph_execute` now counts `tool_errors` from event metadata and returns them; `_cron_default_handler` surfaces the count + first error into the cron execution `result_preview`, so `cron.list_executions` no longer hides a silent partial-success
- ✅ **AgentClient RPC timeout (#207)** — `AgentClient.call` now takes an optional `timeout` (per-call) and `default_timeout` (`__init__`) so a daemon that accepts the request but never responds cannot hang the caller forever. The `reader.readline()` is wrapped in `asyncio.wait_for`; a timeout returns `{"error": "rpc timeout <s>s for <method>"}` instead of awaiting permanently. `None` everywhere (default) preserves the legacy hang-forever path for in-process cron handlers that call the daemon directly. Connection errors (`ConnectionRefusedError`/`FileNotFoundError`) are unified into a friendly `"Daemon not running at <path>"` message. Prevents CLI/cron-trigger scripts from wedging on a daemon with a stuck event loop or long graph task
- ✅ **UDS socket security hardening (#209)** — The central router socket is no longer world-writable: `os.chmod` changed `0o666` → `0o600` (daemon + team dispatcher) so only the same-UID caller can connect. `_handle_client` now verifies the peer UID via `LOCAL_PEERCRED` (SOL_LOCAL, macOS) and closes non-owner connections — defense-in-depth against a widened-permission or `/tmp` TOC-TOU bind. Optional `FUSION_SOCKET_DIR` env moves the socket into a `0o700` private dir (roots out the `/tmp` race entirely); the default path `/tmp/fusion-studio.sock` is unchanged so downstream callers (fusion-cli) keep working without coordinated changes. `start.sh` resolves the socket path with the same env precedence (`FUSION_STUDIO_SOCKET` > `FUSION_SOCKET_DIR` > default)
- ✅ **Graph correctness bundle (#211–#215)** — Five downstream-driven graph-engine fixes: **#211** `variable_manager.interpolate` now emits valid JSON for complex types (dict/list/tuple → `json.dumps` double-quoted, `None`→`null`, bool→`true`/`false`) instead of Python `repr` (single quotes, bare `True`) that broke downstream `json.loads`; **#212** `ConditionEngine._resolve_literal` normalizes bool literals case-insensitively and `_coerce_pair` aligns cross-type operands before `_compare` so `True == "true"` and `5 == "5"` route correctly instead of silently mis-routing; **#213** `AgentGraph.stable_id()` hashes name+nodes+edges+start (md5[:16], sort_keys) for a content-stable graph_id; `graph.create` opt-in `stable_id=true` upserts so cron/cache/GUI bindings survive sync/rebuild; **#214** `FUSION_GRAPH_CONCURRENCY=N` env creates an `asyncio.Semaphore(N)` (in `start()`'s loop) throttling concurrent `graph.execute` — over-limit requests queue (not rejected), `0`/empty = unlimited (backward compatible); **#215** `AgentGraph.validate(tool_registry)` adds content-schema checks — unknown `tool_name`, unparseable `condition_expr` are hard errors; `output_mapping`/`tool_params` unknown keys are soft `warning:`; `graph.create` logs issues always, opt-in `strict_validate=true` rejects hard errors. Condition-expr checks are gated behind a registry so the runtime's pre-execute structural validate (no registry) doesn't block a condition node's own exception path

### Tools (36 built-in)
| Category | Tools |
|----------|-------|
| **File** | `file_read`, `file_write`, `file_edit` (in-place old→new), `file_delete`, `file_list`, `file_grep` (recursive content search), `file_glob` (recursive pattern find) |
| **Terminal** | `terminal` (shell execution) |
| **Git** | `git` (status, log, diff, commit, branch, pull, push, fetch, checkout, merge, rebase, reset, stash, show) |
| **Text** | `text_process`, `text_search` |
| **HTTP** | `http_request` (GET/POST/PUT/DELETE/PATCH) |
| **Code** | `code_execute` (subprocess sandbox), `code_sandbox` (sandbox-exec isolation + AST check, 8 languages) |
| **Data** | `json_parse`, `csv_parse`, `base64` |
| **Utility** | `date_time`, `uuid`, `hash`, `path_ops`, `zip` |
| **Database** | `sqlite_query` |
| **Annotation** | `annotation` (documentation notes) |

### Triggers
- ✅ **Webhook** — External event triggers
- ✅ **Cron** — Scheduled execution (cron expressions)
- ✅ **Task store** — Generic Task persistence (SQLite `~/.fusion-agent-studio/tasks.db`); status machine pending→running→completed/failed/canceled; triggers immediate/cron/run_at; daemon `task.*` RPC (8 methods: submit/list/get/status/cancel/rerun/delete/add_artifacts); cron-triggered tasks auto-register a CronJob and write back `cron_job_id`
- ✅ **Project aggregation** — Multi-Task board container via `project_id` label on tasks; daemon `project.*` RPC (project.list aggregates task counts/status distribution, project.tasks filters by project+optional status) for TaskBoardView
- ✅ **Task executor (#604)** — daemon-resident worker (`agent_runtime/task_executor.py`, same lifecycle pattern as the inbox consumer): every unclaimed pending task is dequeued (priority DESC, `depends_on` gated) and dispatched — plain `agent_id` runs through `subagent.run_task` with the agent package spec (soul prompt/model/tools), `graph_id` runs through `graph.execute_async`. `max_retries` requeues failed tasks with a fresh attempt token; orphan `running` tasks reset to pending at startup; the four-hour terminal wait threshold only logs a warning and retains monitoring and the execution slot until a real terminal state; non-loop cron jobs converge onto the board (CronManager submits, executor executes); events `task.updated`/`task.completed`/`task.failed`/`task.canceled` broadcast. `POST /v1/runs` inline paths (spec override / graph binding / multi-node delegation) pre-claim with `owner_agent=api` so the worker never double-executes. Env: `FUSION_TASK_EXECUTOR_CONCURRENCY` (default 4), `FUSION_TASK_EXECUTOR_DISABLED=1` to turn the worker off.
- ✅ **Shutdown lifecycle** — `daemon.stop()` disconnects idle UDS peers, cancels and drains owned background tasks (wakeup eval, MLX re-attach, cluster, shell registry, HTTP), closes MCP transports, stops the persona watcher, drains cron iteration persistence before closing the cron SQLite connection, and cancels in-flight task-executor children. The MLX re-attach worker honors a pending cancellation immediately after a health probe instead of entering the next backoff sleep. The E9 worker pool defaults its workspaces to `studio_home()` so `FUSION_AGENT_STUDIO_HOME` redirection is respected everywhere.

### Plugin System
- ✅ Dynamic loading of user-defined Python tools
- ✅ **Artifact FC tools** — 5 artifact tools (get_source, create, update, create_snapshot, list_all) with context injection and proactive pruning
- ✅ Plugin directory at `~/.fusion-agent-studio/plugins/`
- ✅ Template generator for new plugins

### MCP (Model Context Protocol) — inbound
- ✅ **Three transports** — `http` (JSON-RPC POST), `stdio` (spawn MCP server subprocess, JSON-RPC over stdin/stdout), `sse` (Server-Sent Events + POST)
- ✅ **Tool discovery** — `MCPRegistry.register_server()` discovers MCP tools via `tools/list` and registers each as an `MCPTool` (BaseTool) into the ToolRegistry, callable by agents
- ✅ **Resources & prompts** — `resources/list` and `prompts/list` discovery
- ✅ **Transport lifecycle** — the registry owns registered transports without exposing them in JSON RPC metadata. Re-registering or unregistering a server closes its previous transport; daemon shutdown cancels and drains owned background tasks and closes all MCP transports. Stdio shutdown closes stdin, waits for exit, then escalates to terminate/kill if the child does not exit. **Breaking Python API change:** `MCPRegistry.unregister_server` is now `async` (it awaits transport teardown); the `mcp.unregister_server` RPC shape is unchanged. Library callers must `await` it — a bare sync call now silently returns an unawaited coroutine.
- ✅ **Daemon RPC** — `mcp.register_server` / `mcp.list_servers` / `mcp.unregister_server` / `mcp.list_resources` / `mcp.list_prompts` (lazy registry, no idle spin until a server is registered)
- Usage: `mcp.register_server {"server_url": "http://localhost:3000/rpc"}` or `{"stdio_cmd": ["npx", "mcp-server-fs"]}` or `{"sse_url": "...", "post_url": "..."}`

### MCP — outbound (local servers, third-party client reachable)
- ✅ **Launch entrypoints** — `fusion-mcp` console script and `python -m agent_runtime.mcp_server` serve a local toolset as a standard MCP stdio server (JSON-RPC 2.0, newline-delimited, protocol `2024-11-05`). Verified with a standard `initialize`/`tools/list` client handshake.
- Registries: `--registry mlx` (default; gateway chat + status, `FUSION_MLX_MCP_BASE`/`FUSION_MLX_MCP_KEY`), `--registry rag` (fusion-rag `:11436` kb_search/kb_ask/kb_list_bases, `FUSION_RAG_MCP_BASE`), `--registry model-hub` (fusion-model-hub `:11444` modelhub_list/modelhub_search, `FUSION_MODEL_HUB_MCP_BASE`), `--registry comfyui` (ComfyUI `:11445` comfy_status/comfy_nodes, `FUSION_COMFYUI_MCP_BASE`). `--base-url` overrides per invocation.
- Example: `fusion-mcp --registry mlx` — point any standard MCP client at it via stdio (e.g. `{"stdio_cmd": ["fusion-mcp", "--registry", "mlx"]}` in `mcp.register_server`).

### Plan-as-Mode (C6) — read-only explore + human approval gate
- ✅ **`graph.plan_mode` flag** — when `True` the graph runs in a read-only explore phase. Write tools (`file_write`, `file_edit`, `file_delete`, `terminal`, …) are gated off with a `plan_mode_blocked` tool result; read tools (`file_read`, `file_list`, `file_grep`, `file_glob`, `text_search`, `text_process`, `exit_plan_mode`, `register_tool`, `unregister_tool`) execute normally.
- ✅ **`exit_plan_mode` tool** — the transition primitive. The agent calls `exit_plan_mode {plan: "…"}` once a complete plan is presented. The runtime detects the `__EXIT_PLAN_MODE__` sentinel, flips `plan_mode=False`, emits a `PLAN_MODE_EXIT` event, and unlocks write tools for the rest of the run. Tool stays a pure `BaseTool` (no runtime coupling — sentinel is detected in the tool-call loop).
- ✅ **Planner node in-graph block** — a `planner` node with `tool_params={"await_approval": True}` blocks execution via an `asyncio.Future` keyed by `plan_id`, emitting `PLAN_APPROVAL` events (`pending_approval` → `approved`/`rejected`). RPC `planner.approve_plan` / `planner.reject_plan` resolve the in-graph future in addition to the `PlannerEngine` status flag (solves the two-`PlannerEngine`-instance problem — dispatcher's vs node's).
- Events: `PLAN_MODE_EXIT`, `PLAN_APPROVAL`. Tool count: 38.

### Parallel Tool Calls + tool_choice (C1)
- ✅ **`tool_choice` passthrough (end-to-end)** — `NodeConfig.tool_choice` (string, empty = omitted) accepts OpenAI values: `"auto"` | `"none"` | `"required"` | a JSON-encoded `{"type":"function","function":{"name":"…"}}`. The runtime threads it through all 3 LLM call sites (stream, non-stream, self-repair retry) → `LLMGateway.chat`/`chat_stream` (`**kwargs`) → `_call_model_async`/`_call_default_client` → `FusionMLXClient.chat`/`chat_stream` → HTTP payload (`payload.update(kwargs)`). Verified the value lands in the POST body.
- ✅ **`parallel_tool_calls` (asyncio.gather)** — `NodeConfig.parallel_tool_calls: bool` (default `False`, zero behavior change). When `True` and `plan_mode` is off and **no control-flow tool** is present, the LLM's batch of tool calls executes concurrently via `asyncio.gather` (results yielded in input order — deterministic). Control-flow tools (`__sub_graph__`, `register_tool`, `unregister_tool`, `exit_plan_mode`) and `plan_mode`-active runs fall back to the existing sequential loop (sequential side-effects + gating required). Default `False` → no regression.

### Parallel Graph Node + Workflow Persistence (C5)
- ✅ **`parallel` node real fan-out/gather** — a `parallel` node's N outgoing edges = N branches; each branch runs concurrently via `asyncio.gather` as an independent sub-runtime over its sub-graph (branch target → merge node). `_find_merge_node` computes the common successor via intersection of per-branch reachable sets (deterministic BFS discovery order — fixes set-iteration nondeterminism). `_build_branch_subgraph` isolates branch-reachable nodes excluding the merge/parallel node. Branch events carry `[parallel:label]` tags; merged outputs (edge order) land in the parent context as an assistant message. **Fallbacks (zero behavior change):** single outgoing edge → direct first-edge traversal; `plan_mode` active → sequential first-edge (read-only explore, no write side-effects); no outgoing edges → terminal. Default graphs with no parallel node → no regression.
- ✅ **Workflow SQLite persistence** — `WorkflowEngine` accepts an `AgentStore`; all write ops (create/get/list/delete + run execute/pause/resume/cancel) dual-write memory + disk; read ops fall back memory → disk. Two new tables (`workflows`, `workflow_runs`) + 8 CRUD methods on `AgentStore`. `_restore_run` resets the non-serializable `asyncio.Event`/cancel flag after a restart. `cancel_run` now sets `status=CANCELLED` + `finished_at` (was flag-only — lost on restart). No-`store` path stays pure in-memory for backward compatibility.

### SDK Programmatic Agent Surface (C12)
- ✅ **`Agent.query()` unified entry** — Claude-SDK-style: `query(client, input, stream=True)` returns an async generator (yield events for `async for`); `stream=False` returns a coroutine (full result dict). Idempotent `_ensure_created` builds the agent + applies config on first call; subsequent calls reuse `agent_id`. `run()`/`stream()` record the per-call `graph_id` returned by `agent.execute`/`execute_stream`.
- ✅ **Programmatic config fields** — `Agent` dataclass gains `hooks`, `memory`, `context_window`, `tools`, `max_iterations`, `temperature`. `_apply_config` wires them via `agent.configure` + `hooks.register` + `memory.store` RPCs. `configure(**kwargs)` sets known fields, routes unknown keys to `metadata` (round-trips via `to_dict`/`from_dict`).
- ✅ **Tool daemon registration** — `Tool.to_daemon_dict()` serializes a Python handler via `inspect.getsource` (fallback `terminal` if no handler); `register_to_daemon(client)` routes to `tool.register_python` (Python handler) or `tool.dynamic_register` (schema-only).
- ✅ **`tool.register_python` RPC** — daemon execs the dedented source in an isolated namespace, detects `async def` via regex, builds a concrete `BaseTool` subclass via `types.new_class` with `exec_body` (`execute` in the namespace satisfies `@abstractmethod` at class-creation; `name`/`description`/`parameters` set post-create to avoid the `__init_subclass__` kwarg error). `_SAFE_TOOL_NAME_RE` guards the name. Registered in both dispatch dicts. Example: `examples/sdk_programmatic.py`.

### Telemetry Instrumentation + OTLP Export (C13)
- ✅ **Runtime span instrumentation** — `TelemetryEngine` had complete span/counter/latency structures but the runtime never called `start_span`/`end_span` (all dashboard metrics stayed zero — dead code). Now wired on 3 hot paths in `AgentRuntime`: `graph.execute` (wraps `_run_with_trajectory`, reuses trajectory `trace_id` for correlation), `llm.call` (attributes `prompt_tokens`/`completion_tokens` from `usage`; error status on LLM failure), `tool.call` (around `tool.execute`, ok/error status). All span calls are `try/except` log-only — telemetry never blocks the main path.
- ✅ **OTLP/HTTP JSON export** — `export(fmt="otlp", push=True)` POSTs `resourceSpans` JSON to `config.endpoint` via stdlib `urllib` (**no `opentelemetry-sdk` dependency**), 5s timeout, failures log-only. Compatible with Jaeger/Tempo/OTel-collector HTTP-JSON ingesters. `telemetry.export` RPC passes the `push` param through (returns `{format, push, data}`).
- Tests: `tests/test_c13_telemetry.py` (13) — instrumentation fires on all 3 paths (counters non-zero after a graph run), token recording, latency, error status, no-engine no-crash, OTLP payload + push mock + failure log-only, `telemetry.export`/`telemetry.metrics` RPC.

### GitTool Extended Actions (C15)
- ✅ **14 git actions** — `GitTool` (`tools/git_tools.py`) extended from 6 (`status, log, diff, commit, branch, pull`) to **14**: added `push`, `fetch`, `checkout` (`-b` via `create_new`), `merge`, `rebase`, `reset` (`soft`/`mixed`/`hard` modes), `stash` (save / `pop`), `show`. All reuse the async `_git_cmd` subprocess helper (30s timeout, STDERR merged). Write actions (`push`/`merge`/`rebase`/`reset`) already covered by `SafetyGateway` L3 policies (`git_push`/`git_*`). Unified params: `branch`, `remote` (default `origin`), `target` (commit/ref), `mode`, `create_new`, `pop`. (Audit's "no file delete" gap was already closed in an earlier release via `FileDeleteTool`.)
- Tests: `tests/test_c15_git_tools.py` (15) — each new action exercised in a real temp git repo (local bare remote for `push`/`fetch`; branch + commit + merge/rebase; `reset` keeps changes staged on `soft`); invalid-mode + requires-branch guards; enum registered in default registry; existing actions still pass.

### Audit 0825 Hardening (v0.3.45) — P0-P3 全量修复
- ✅ **P0 fatal (D-1..D-7)** — WebSocket default-off + token auth; LLM path `evaluate_action` safety gate; sub-runtime inherits `safety_gateway`/`plan_mode`; self-repair path gated; `register_tool`/`unregister_tool` removed from readonly set; HTTP graph-execute auth + CORS tightened (default localhost origin, no `allow_origins=*`+credentials); PRE_TOOL_USE/POST_TOOL_USE hooks fail-closed (timeout/non-JSON block, other events fail-open).
- ✅ **A-3 tool sink hardening** — secure-by-default + env opt-out across 5 sinks: terminal catastrophic-denylist (`rm -rf /`, `mkfs`...; `FUSION_TERMINAL_UNRESTRICTED=1`), db read-only-by-default + ATTACH always blocked (`FUSION_DB_ALLOW_WRITE=1`), file write-blocks system/sensitive paths (`.ssh`/`.aws`/`/etc`...; `FUSION_FILE_ALLOW_SYSTEM=1`, `FUSION_FILE_ROOTS` allowlist), `code_execute` rerouted from bare `exec()` to `CodeSandbox` (macOS sandbox-exec + AST checks), plugin auto-load opt-in (`FUSION_PLUGINS_ENABLE=1`).
- ✅ **A-2 memory source labeling** — LLM-sourced content never classified `user` type (reserved for human input); reclassified user→project, tagged `source=llm`, injection-suspect detection.
- ✅ **L-1/L-2** — `AgentGraph.validate()` rejects unknown `node.type`; LLM path honors `stop_on_tool_error`.
- ✅ **P-1/P-2/P-3/P-4** — MLX stop lifecycle correct sequence; MLX start locked; `chat_stream` closes stream on timeout; `TrajectoryWriter` eviction cap (256) for abandoned SSE sessions.
- ✅ **L-3/L-4/M-1/M-2/M-3** — silent JSON-swallow logging; dead `Task.session_id` field deleted; MLX list/health logging; checkpointer log escalation after 3 consecutive fails.
- Tests: `tests/test_audit_0825_fixes.py` (21) + `tests/test_hooks.py` D-7 fail-closed/fail-open.

### Migration 1018 Hardening (v0.9.0) — #381-#391
- ✅ **#381 parallel tool-call context** — every parallel tool branch now receives the real `ExecutionContext`; plan mode and role rules can no longer be bypassed by `ctx=None`.
- ✅ **#382 single LLM entry** — self-heal retries, `chat_engine`, and `workflow_engine` route through `LLMFunnel`; `llm_gateway` direct calls remain only inside the funnel.
- ✅ **#383 hook budget fail-closed** — when the `max_fire_ms` budget is exhausted, any hook skipped at `PRE_TOOL_USE`/`POST_TOOL_USE` denies the action instead of falling through.
- ✅ **#384 permissions** — plan mode is an independent mode (`FUSION_PLAN_MODE`), graph/node rules persist in SQLite, A3 rule noise is metered, and rule checks are armed by default.
- ✅ **#385 compaction** — real 45-minute session proof (`tests/proof/prove_long_session_compaction.py`) and summaries produced through the local MLX server.
- ✅ **#386 canvas** — JSON topology editing removed from `WorkflowsPage`; the React Flow canvas gains undo/redo, connect-end node search, breakpoints, pinned nodes, and `from_node`/`stop_after` debug runs.
- ✅ **#387 SLO consumption** — `telemetry.export_slo` appends schema-versioned JSONL (`FUSION_SLO_BASELINE_PATH`) for `fusion-bench` ingestion; RPC surface `telemetry.session_slo_export`.
- ✅ **#388 MCP funnel** — `mcp.list_resources`/`mcp.list_prompts` pass through `ToolFunnel` like every other tool path.
- ✅ **#389 subagents** — explicit `MAX_SUBAGENT_DEPTH` guard, durable roster + mailbox (`agent_runtime/durable_roster.py`, SQLite WAL), wired to team RPCs.
- ✅ **#390 memory/persona/protocol** — tenant/team isolation, decay sweep + cleanup suggestions + conflict detection, memory write auditing, agents.md import/export, frontmatter declarations, persona hot reload (`PERSONA_RELOADED`), `x-fusion-*` extension fields, strict protocol plane, plugin package/install/uninstall.
- ✅ **#391 hooks/budget** — `ERROR`, `CHECKPOINT`, `TEAM_MESSAGE`, `PERSONA_RELOADED` events (26 total), day-level and graph-level budgets, and an explicit deny when `permissions=None` while enforcement is armed.

### Langflow Parity Canvas (v0.10.0) — #393-#398
Audit `audit/fusion-agent-studio-vs-langflow-audit-1020.md` closed end-to-end; single graph JSON schema remains the only source of truth (no view fork).
- ✅ **#393 schema-driven inspector** — generated config forms from `FieldSpec` (`web/src/lib/graphSchema.ts`): basic + advanced sections per node type, tool-name dropdown fed by `tool.list`, tags/kv/number/select/boolean widgets, collapsed raw-JSON escape hatch. No more free-form JSON editing for node config.
- ✅ **#394 sidebar drag-onto-canvas** — grouped palette (execution-flow vs intelligence), click-to-add and HTML5 drag with `screenToFlowPosition` drop at cursor; nodes drop straight onto the canvas like Langflow's sidebar.
- ✅ **#395 pre-save validation** — client `validateGraphClient()` blocks hard errors before the RPC; `graph.update` now validates server-side (soft by default — issues returned in the response and rendered as clickable notes that locate the problem node; `strict_validate=true` rejects hard errors, opt-in toggle on the canvas).
- ✅ **#396 import/export + templates** — export the current graph as JSON, import via file picker into a new graph, and 7 bundled `examples/*.json` templates rendered as one-click starters.
- ✅ **#397 orchestration patterns GUI** — new Orchestrations section on Workflows: create multi-phase orchestrations (6 patterns: pipeline / parallel_barrier / loop_until_dry / loop_until_budget / adversarial_verify / judge_panel) with agent multi-select, execute with input, 5s run-status polling, cancel, delete; `workflow.*` RPCs added to the web bridge allowlist.
- ✅ **#398 single-node run + edge labels + grouping** — `only_node` SSE param executes exactly one node via a start-wired subgraph + `stop_after` ("Run this node only"); edge selection with condition branch-label editing; multi-select visual grouping via a dashed `fusionGroup` container persisted through the additive `NodeConfig.parent` field (runtime ignores it).
- Tests: `tests/test_issue_393_398_langflow_parity.py` (23) — incl. a regression that invalid `from_node`/`only_node` return HTTP 400 (they previously raised a nonexistent `ErrorCode.PARAM_INVALID` attribute).

### Cowork Workflow Tool (v0.11.0) — #402
- ✅ **`cowork_workflow_run` tool** — agent graphs can invoke fusion-cowork workflows (DAG runs) as a tool step: start by `workflow_id` or natural-language `prompt` (cowork generates the DAG server-side via `/api/ai/generate-workflow`), optional `inputs` forwarded verbatim in the run body, `wait=true` polls to terminal state and returns run status + final node outputs + artifacts; `wait=false` fire-and-forget returns the `run_id` for later polling (`action=status`). Human-gated runs never block: `paused` runs and runs stalled on node-level CONFIRM approvals return `pending`/`pending_approval` with the approvals list instead of blocking. Upstream `FUSION_COWORK_URL` (default `http://127.0.0.1:11461`), auth `FUSION_COWORK_WEB_API_KEY` (X-API-Key). Registry: 38 built-in tools (39 with fusion-browser).
- Tests: `tests/test_issue_402_cowork_tool.py` (16).

### Shell Embedding Fix + GUI/UX Upgrade (v0.12.0 / v0.12.1) — #405 / #406 / #407
- ✅ **#405 embedded RPC path** — `rpc()` now prefixes `apiBase()`: inside the union-web shell iframe the host bridge fetches the path verbatim at gateway origin root, where the bare `/v1/rpc` hit the SPA catch-all and returned 200 HTML ("Unexpected token '<'"). Same rule as every other `api.*` call.
- ✅ **#406 run event waterfall** — the daemon writes a per-run structural event log (`<out>/<team>/evidence/executions/spans/<execution_id>.jsonl`, capped at 5000 lines, token frames counted not stored) and aggregates it into per-node spans (`task.events` RPC + `GET /v1/runs/{id}/events`). The run detail page renders a waterfall with proportional bars, duration/token/tool-call badges, red failed spans with the error text, and one-click "re-run to this node" via the `only_node` SSE contract (#398). Canvas gains live per-node token/tool-call badges fed by the run SSE stream (coalesced at 400 ms so per-token frames don't re-render the graph), a run totals strip, and a pre-save diff card listing added/removed/changed nodes and edge counts before `graph.update` is sent. Navigation is task-centric: Agents / Workflows / Canvas / Runs stay top-level, every secondary console collapses into "More".
- ✅ **#407 shell manifest ext fields** — `web/manifest.json` declares `pages` (18 deep-linkable hash routes with zh/en titles), `searchProviders` and `notifications`, backed by new endpoints `GET /v1/search` (graphs + runs) and `GET /v1/notifications/runs` (terminal runs as `{count, items}`), each mirrored under `/api/v1/*`.
- Tests: `tests/test_issue_405_406_407.py` (19).

### Run Span Inspector + Agents Card Grid (v0.12.2) — #410 / #411
- ✅ **#410 span inspector drawer** — the span aggregator now records per-node I/O summaries from the structural event log: tool-call arguments as JSON, tool-result/think content, streamed token concatenation, and an event count, capped at 4000 chars input and 8000 chars output. Clicking a waterfall row opens an inspector drawer with duration, tokens, tool calls, event count, and input/output/error blocks, plus the "re-run to this node" action. Nodes with no recorded payload show an explicit "no I/O summary" note instead of an empty panel. The `/v1/runs/{id}/events` payload was extended — no new endpoint.
- ✅ **#411 agents card grid** — the Agents console is now a responsive 2–4 column card grid (`sm:2 / lg:3 / xl:4`) with a dashed create-card as the first tile. Each card shows name, description, model, status, run count and last-run time aggregated client-side from the existing runs list (no new backend surface), keeping detail/publish/unpublish/clone/archive/delete actions per card.
- Tests: `tests/test_issue_405_406_407.py` (22).

### Agents Crash Fix + Error Boundary (v0.12.3) — #413
- ✅ **legacy model objects** — old agent manifests store `model` as `{provider, name, temperature, max_tokens}` while newer ones store a string; rendering the object as a React child threw error #31 and unmounted the entire module on the live 188-agent registry. `modelLabel()` (`web/src/lib/agentModel.ts`) normalizes to `model.name`, and agent cards use it.
- ✅ **router-level error boundary** — `ErrorBoundary` keyed by route wraps all pages, so a single page's render error shows an inline retry instead of blanking the shell; navigating away remounts it.
- ✅ **capability bridge diagnostics** — unreachable-bridge errors now carry the exception type (`TimeoutError` stringifies empty).
- Tests: `tests/test_issue_413_agents_page_model.py` (3).

### Studio Parity Batch (v0.12.5) — #416 #417 #418 #419
- ✅ **request storm fix (#418, P0)** — `useT()` returned a fresh function identity per render, so every effect with `t` in its deps re-ran each render and the canvas/runs pages refetched `/v1/graphs` + `/v1/rpc` in an infinite loop (~4300 req/s per endpoint, 86,637 requests in 10s, `ERR_INSUFFICIENT_RESOURCES` flood). `t` is now a `useCallback` keyed on lang. Idle 10s: canvas 0 requests, runs 2 (5s poller as designed).
- ✅ **dashboard accuracy (#419, P1)** — `dashboard.overview` counts the name-deduped agent view (same tie-break as `agent.list`, live 258 → 15); today requests + tokens aggregate TaskStore tasks + run spans (live 0/0 → 14 / 11,823); `mlx.status` probes engine health when the daemon owns no MLX process (standalone `start.sh`) and guards `pid` on the fallback path; DashboardPage reads the flat mlx payload — model status now shows the loaded model list instead of 暂无模型状态.
- ✅ **Composer parity (#416, P1)** — first-class nav entry; `@` mentions (graphs/agents/knowledge, deduped), `/` skill selector, four-class permission pre-flight card sharing the vendor `PermissionCards` component with the Safety console + cowork approval-card vocabulary, forkable sessions; `knowledge.list` added to the `/v1/rpc` bridge allowlist; streaming + thinking channel unchanged (verified with a real engine round-trip).
- ✅ **agent card parity (#417, P2)** — color dot (`color:<hex>` tag, id-hash fallback), tools count, per-agent runs/tokens/last-run usage; 5-step create wizard (name → system prompt → tools → model → color); inline run button with `agent.execute` modal; `analytics.agent_usage` aggregates TaskStore + run spans and attributes graph-scoped runs via the graph's bound `agent_id` (`list_graphs` surfaces it).
- Tests: `tests/test_issue_419_dashboard_accuracy.py` (9); legacy mlx "not running" tests hardened against a locally running engine. 3135 passed.

### Capability Tool Schema Fix (v0.12.4)
- ✅ **schema-level required params** — registry capability specs declare required arguments as a JSON-Schema array (`"required": ["query"]`); the bridge-tool sync only read per-property `required: true`, so array-form specs registered a tool with an empty `properties` map and the model could not call it. Both forms are now unioned. Covered by `tests/test_capability_tool_schema.py` (3).
- ✅ **adhoc graph contract** — agent ad-hoc graphs no longer chain static capability tool nodes (they executed unconditionally with empty params); the LLM node receives the registered bridge tools through its schema and calls them with real arguments. The shape test now asserts `start -> llm`.

### langgraph Shell Deleted — #456
- ✅ **Option A landed (delete)** — `agent_runtime/langgraph_engine.py` was an empty shell wearing the langgraph name: it never imported langgraph, skill/connector nodes no-op'd, "approve" flipped a status field without resuming execution, and all state was in-memory. Removed along with its 8 `langgraph.*` RPC handlers (workflow dispatcher), the daemon `_get_langgraph_engine` getter, and all test/README references. The visual canvas and workflow GUI are backed by the primary engine only (`graph.py` + `_runtime_nodes.py` + `workflow_engine.py`, SQLite-persisted).
- ✅ **capability door re-routed** — the approved `graph.create` mutation now builds its START→END skeleton through the real `graph.create` RPC (AgentStore-persisted, primary runtime) instead of the in-memory shell.

### Agent SDK Parity (v0.13.0) — #421-#434
- ✅ **declarative subagents (#421)** — `AgentDefinition` dataclass + markdown frontmatter (`description`, `prompt`, `tools`, `disallowedTools`, `model`, `effort`, `memory`, `mcpServers`, `skills`, `maxTurns`, `background`, `permissionMode`). Project `.claude/agents/*.md` overrides the user tier; definitions register programmatically via `team` RPC and appear in the roster.
- ✅ **tool allow/deny (#422)** — excluded tools are removed from the subagent's schema (no prompts, no call-time denial). Supports glob and MCP patterns (`mcp__server`, `mcp__server__*`).
- ✅ **subagent lifecycle (#423/#424)** — independent JSONL transcripts with stable `agentId`, resume from full history, `partial` marking at the turn limit, async-by-default spawns with status/tree listing and cancellation.
- ✅ **session surface (#425)** — `GET /v1/sessions`, `/messages`, `resume`, `fork`, `PATCH` rename/tag/summary, all backed by a pluggable `SessionStore` (#429: SQLite default + file backend for cross-host resume).
- ✅ **file checkpointing (#426)** — per-run workspace snapshots with named checkpoints and rollback; forking branches conversation, rollback branches files.
- ✅ **live injection (#427)** — `sessions.inject_input` / `POST /v1/sessions/{id}/inject` queues a user turn consumed at the next boundary.
- ✅ **per-subagent compaction + effort (#428)** — `autoCompactWindow` and `effort` ride the definition into the LLM request; global defaults are untouched.
- ✅ **markdown skill packages (#430)** — `SKILL.md` + frontmatter (`command`, `parameters`, `output-template`), auto-loaded from `~/.fusion-agent-studio/skills` and project dirs, slash-command forms in the Composer, `skills.commands` / `skills.invoke`.
- ✅ **full-bundle packages (#431)** — one manifest installs agents, graphs, skills, hooks, connectors and MCP servers; credentials are `env:`/`keychain:` references only; any facet failure rolls the whole install back; uninstall removes every facet.
- ✅ **fusion-agent CLI (#432)** — `submit / attach / resume / fork / inject / list / show / cancel` over REST+SSE, with `--sandbox local|multi-node:<node>`. Multi-node runs are delegated to the cluster router and fail loudly when it is unreachable.
- ✅ **approvals CLI (#578)** — `approvals create|list|approve|reject` + `approvals webhooks add|list|remove` for the G-gate approval gateway and decision webhook registry (agent-platform REST, `x-api-key` from env/flag, decider identity from `--decided-by` or `FUSION_APPROVAL_DECIDER`); `create` prints the poll URL, decisions enforce the server-side requester≠decider / assigned-to rules.
- ✅ **loopback admin-key recovery (#579)** — `fusion-agent apikeys recover --name ... [--rotate <key_id>]` issues/rotates an admin API key with no existing HTTP credential, over the peer-uid-verified UDS control plane only (`apikey.loopback_create/rotate`: pre-auth allowlisted, UDS-transport-gated via a ContextVar, denied on the HTTP bridge; every issuance writes an `apikey.create`/`apikey.rotate` audit entry with actor `loopback-cli`). Key lifecycle GUI (create/rotate/revoke/list) already lives on the web Apikeys page.
- ✅ **TypeScript SDK (#433)** — `sdk/typescript` (`@fusion/agent-studio-sdk`): typed agents/graphs/runs/sessions, SSE async iterators, API-key auth, retries/timeouts, injectable transports. `web/src/api.ts` now uses it instead of a hand-rolled fetch layer.
- ✅ **standalone GUI runtime key (#584)** — the web UI served by the daemon on :11442 authenticates writes via a runtime access key pasted into the standalone-only card on the API Keys page (persisted to that browser's localStorage, attached by `sdk.ts` as `x-api-key` on every HTTP call and on SSE query strings). Embedded shell-iframe mode keeps the no-keys-in-UI invariant — the host bridge injects the module key and the localStorage entry is never read. Build-time `VITE_API_KEY` remains a dev fallback only.
- ✅ **cluster ops + observability web surface (#583)** — the Cluster page (`#/cluster`) runs multi-node task cancel/degrade/migrate, node listing, autoscaler config edits and routing-strategy switching; the Observability page (`#/observability`) shows cluster alerts + routing suggestions with one-click log export. Both ride a same-origin daemon proxy (`/v1/cluster-ops/*` → cluster_server :11457, `FUSION_CLUSTER_OPS_URL` overridable) that fails visibly with 503 when the cluster is unreachable — read-only GETs stay open, mutating PUT/POSTs enforce auth under the D-6 rule. Run detail pages gained session fork / live-turn inject actions (previously CLI-only). Guide: `docs/guides/14-cluster-observability.md`.
- ✅ **built-in multi-repo governance steward (#588)** — a `Multi-Repo Governance Steward` agent is seeded into the agents index on daemon startup (idempotent, zero manual setup) and shows up in the Agents page in both standalone (:11442) and shell-embedded views. Its prompt/commands encode the G1-G5 gate model of the multi-repo automation system (G1 proposal approval, G2/G3 review gates, G4 in-acceptance verification, G5 rollout sign-off) over the five pilot repos, with tool surface for approval create/list/decide, decision-webhook register/list and issue label state-machine queries; defaults: `decided_by=owner`, requester != reviewer (server-side self-approval guard), loopback base URL `http://127.0.0.1:11442`. See `architecture/multi-repo-automation-setup-guide-1104.md`.
- ✅ **subagent memory scopes (#434)** — `memory: user|project|local` injects scoped memories before the run and commits durable outcomes after it; `memory: off` disables traffic.
- ✅ **product-delivery pipeline agent seats (#598)** — seven built-in seat presets seeded alongside the governance steward (same idempotent daemon + REST index seeding, `published`/`public`), defined as a **declarative config pack** (`agent_runtime/seats/delivery_seats.yaml`, code is only the loader `agent_runtime/seat_pack.py` — no Python seat constants): `delivery-ba` (requirement text → PRD artifact), `delivery-architect` (PRD → architecture doc + project plan + task breakdown with per-task acceptance criteria), `delivery-env-mock` (mock pack: stub services, fixtures, compose overlay, seed scripts), `delivery-security-reviewer` + `delivery-privacy-reviewer` (PR-diff reviewers whose `findings_schema` — verdict pass|blocking, finding fields {severity, file, line, desc}, blocking iff P0/P1 — and `checklist` are data fields; prompts are rendered by the loader from the pack), `delivery-doc` (doc pack between Leader acceptance n8 and deployment n9: README/README_CN sync + tutorials/cases + release notes, deterministic triggers n4/n7/n10 + drift sweep, doc-only rejection loop, gate-C preconditions), `delivery-devrel` (community promotion drafts + media pack sourced from the doc pack, triggers only after gate C, **no automatic posting** — drafts land in the approval inbox for owner decision). User overrides at `~/.fusion-agent-studio/seats/*.yaml|json` win per seat id; invalid override files fail visibly (logged error + skipped, never silently partial). See `architecture/product-delivery-pipeline-1105.md`. Tests: `tests/test_issue_598_delivery_seats.py`, `tests/test_issue_598_seat_pack.py`.
- ✅ **decision-card evidence in the approval inbox (#599)** — GovernancePage approval cards now surface the delivery evidence carried in `params`: the associated PR as an external link (`pr_url`/`pr_link`/`pr`/`pull_request_url`), artifact preview ids (`artifact_ids`/`artifact_id`/`artifacts`) and a reviewer-verdict summary over `items[]` (per the #309 contract; rendered as `N blocking / M pass — reviewer: verdict`), rendered under the issue reference and hidden when no evidence is present.
- Tests: `tests/test_issue_421_subagent_definitions.py`, `test_issue_423_subagent_lifecycle.py`, `test_issue_425_session_surface.py`, `test_issue_430_skills_commands.py`, `test_issue_431_bundle_packages.py`, `test_issue_432_cli.py`, plus `sdk/typescript/tests/client.test.ts`. Guide: `docs/guides/13-cli-and-sdk.md`.

### Container Workspace Backend — #495
- ✅ **optional container isolation for shell/code tools** — `terminal`, `code_execute` and `code_sandbox` accept a `workspace` argument (`auto`/`docker`/`local`, also settable per tool via manifest `config: {workspace: docker}` or env `FUSION_WORKSPACE_BACKEND`). Docker mode runs each call in a throwaway container (`--rm`, `--network none`, 512m memory, 256 pids, workdir bind-mounted at `/workspace`); image via `FUSION_WORKSPACE_IMAGE` (default `python:3.12-slim`). Python AST safety checks still run before container exec; non-container languages (node/go/swift/cpp) stay on the local sandbox-exec path.
- ✅ **graceful degradation** — when Docker is absent, `docker`/`auto` resolve to the local path with a logged warning; the sandbox-exec fallback is covered by tests. Availability is probed once per 60s, never per call.
- Tests: `tests/test_issue_495_workspace.py` (22) — backend resolution/fallback, container command construction, terminal/code tools on both backends (PATH-shimmed fake `docker`), catastrophic-pattern deny still enforced, manifest-config selection.

### ACP Client — #496
- ✅ **external agent CLIs as graph nodes** — new `acp` node type drives any Agent Client Protocol agent (e.g. Claude Code via `npx -y @zed-industries/claude-code-acp`) over stdio JSON-RPC: `agent_runtime/acp_client.py` spawns the CLI (`command`/`args`/`cwd`/`env`/`timeout` from `tool_params`; default command from `FUSION_ACP_COMMAND`), then initialize → new_session → prompt → close_session, returning stop reason, joined message, session id and token usage. Depends on `agent-client-protocol>=0.12.1` (PyPI).
- ✅ **external-agent events on the graph event stream** — ACP session updates map onto native `AgentEvent`s (`agent_message_chunk`→TOKEN, `agent_thought_chunk`→THINKING_TOKEN, `tool_call`→TOOL_CALL_START, `tool_call_update`→TOOL_CALL), so the SSE surface and run waterfall render external agents like any other node. The final message lands in the context messages with `acp_message`/`acp_stop_reason` variables and a THINK summary carrying stop reason, session id and usage.
- ✅ **graceful failures + safe defaults** — missing CLI, dead session and timeout surface as structured `AcpRunResult(success=False, error=…)` → graph ERROR events, never crashes. Permission requests default to deny (policy `permission: allow` auto-selects the first option); fs/terminal client-side callbacks and elicitations decline with JSON-RPC `-32601`/decline responses — unattended runs never block. `error_handler` nodes can retry failed `acp` nodes.
- Tests: `tests/test_issue_496_acp.py` (15) — fake ACP agent over real stdio JSON-RPC covers success/stream order/missing CLI/dead session/timeout, graph end-to-end with event mapping, and per-kind mapping units.

### Event Tree + Conversation Fork — #497
- ✅ **every run is a linked event tree** — `AgentEvent` gains `event_id`/`parent_id` (default empty; flat consumers unaffected); the runtime stamps both on every yielded event in one choke point (`_run_with_trajectory`), so `execute_graph` and `execute_graph_stream` produce a chained event history per run. Per-token frames are never tree nodes.
- ✅ **SQLite event log + branch registry** — `agent_runtime/event_tree.py` (`EventTreeStore`, reusing the AgentStore WAL connection) persists three tables: `run_event_log` (per-event JSON + a conversation `messages` snapshot, keyed run+event), `run_meta` (lineage: `root_run_id`/`parent_run_id`/`fork_event_id`, task-id indexed) and `run_branches` (family branch rows with an active pointer). Everything survives daemon restart by construction.
- ✅ **fork any finished/failed run and continue** — `run.fork` copies the path-to-root event prefix into a new run id, registers a branch, and returns the conversation snapshot at the fork point; `graph.execute_async` accepts `fork_from: {run_id, at_event_id}` to seed the new run's context with that snapshot (validated fail-fast — unknown run rejected within the ≤5s contract). REST: `POST /v1/runs/{run_id}/fork`, `GET /v1/runs/{run_id}/branches`, `POST /v1/runs/{run_id}/branches/{branch_id}/activate`; `run_id` accepts either the execution id or its task id.
- Tests: `tests/test_issue_497_event_tree.py` (16) — store units (append/skip-token/path/messages/fork prefix copy/branch activate/task-id resolution/restart durability on a fresh `AgentStore`), legacy-event round-trip, runtime id stamping, and daemon flow (execute → fork at END → fork_from continuation with seeded history → branch list/activate → cross-instance durability).

### AgentSkills SKILL.md Compatibility — #498
- ✅ **stock SKILL.md loads and triggers unmodified** — `SkillMeta` gains a `triggers` surface parsed from every frontmatter shape OpenHands/AgentSkills uses (`triggers:` dict with keywords/paths, bare list, bare string, flat `keywords:`/`paths:` keys); unknown trigger keys are consumed, never dumped into `meta.extra`. `SkillsStore` accepts SKILL.md dirs beyond user/project — `~/.fusion-agent-studio/plugins/<skill>/SKILL.md` is discovered alongside native `.py` plugins, and a frontmatter name different from the directory still resolves.
- ✅ **keyword + path-glob trigger matching** — `SkillsStore.match_skills(text, path)` matches case-insensitive keyword substrings against the user text and `fnmatch` globs against a working-file path. `skills.match` RPC (`{text, path}`) returns matched skill metadata and auto-registers each match's allowed-tools onto the runtime permission engine in one step.
- ✅ **allowed-tools enforced by the permission engine** — `agent_runtime/skill_permissions.py` maps each declared tool to a role-scoped allow rule (`roles=["skill:<name>"]`); a `role="skill:<name>"` execution auto-allows its declared tools while anything else escalates to "ask" (registration arms the engine). Skill surface tools (`skill_search`/`skill_invoke`/`skill.invoke`) stay globally allowed so the flow never locks itself out; registration is idempotent.
- ✅ **matched skills auto-exposed to the LLM** — two new runtime-registered tools (`tools/skill_tools.py`): `skill_search` (trigger match + rule registration, returns name/description/triggers/allowed-tools/command) and `skill_invoke` (renders the skill prompt via the existing progressive-disclosure store).
- Tests: `tests/test_issue_498_skill_md_compat.py` (24) — trigger-shape parsing matrix, keyword/path matching, plugin-dir discovery, role-scoped enforcement (allowed→allow, non-allowed→ask, role mismatch, surface tools, idempotency), LLM tools, runtime wiring, `skills.match` RPC.

### Managed team execution API — #1000

`POST /v1/team-executions` accepts `team.execution.v1`, a structured SpawnBrief, a team/member, and an idempotency key. Save its execution ID and status reference. Use `GET /v1/team-executions/by-key?team=...&idempotency_key=...` if the response is lost. Read status and `/result` separately; send `POST` to `/cancel` to request cancellation. An unknown outcome requires reconciliation, not a new execution. Legacy `description` is an alias for absent `detail`; conflicting values are invalid.

Register `metadata.managed_execution` through the trusted Studio team configuration with `organization_id`, `workspace_id`, `project_id`, `grants` keyed by API key ID, and optional `artifact_refs` and `requires_independent_review`. Each grant lists authorized `members` and `operations` (`submit`, `query`, `result`, `cancel`, `review`); the API key also needs `team:execute:<organization_id>`. Independent review requires a separate credential with a distinct bound `reviewer` member. `POST /v1/team-executions/{execution_id}/review` takes `{"verdict":"approved"}` or `{"verdict":"needs_fix"}`. Generic Web RPC team writes remain forbidden.

Managed workers are not listed, read, waited on, or resumed through generic subagent RPCs, and managed task attempts are not available through generic team replay. Use the managed execution endpoints for status, results, cancellation, and review.

Web `apikey.*` RPCs require a separate Studio operator key with `apikey:manage`. A gateway-injected module key is not an operator credential. For standalone Studio, use the operator key on the API Keys page. On the daemon host, `fusion-agent apikeys recover --name <name> --permissions apikey:manage` issues an operator key over the peer-verified local socket.

### Confirmation Policy Tiers — #499
- ✅ **graph-level confirmation policy** — `AgentGraph.confirmation_policy` configures OpenHands-parity confirmation tiers on top of the safety approval flow: `{"tier": "always"|"never"|"risk", "risk_threshold": 0.5, "tool_overrides": {"file_write": "never"}}`. `None` (default) keeps legacy behavior — the safety gateway alone decides approval. Stashed into `ctx.metadata` per execution (concurrency-safe, mirrors plan_mode), read at the single approval chokepoint.
- ✅ **deterministic risk scoring, never LLM-judged** — `agent_runtime/confirmation_policy.py` scores each gated action on fixed bands: 0.9 destructive command patterns (`rm -rf`, `drop table`, `git push --force`, …), 0.6 network egress in params, 0.3 write-class tools, 0.0 read-only. `ConfirmRisk` confirms at/above `risk_threshold`, auto-approves below; `AlwaysConfirm` confirms everything; `NeverConfirm` auto-approves pending verdicts. Per-tool `tool_overrides` win over the graph tier.
- ✅ **escalation + visible decisions** — `AlwaysConfirm`/`ConfirmRisk` escalate actions the safety funnel auto-passed into the human approval flow (synthesized verdict); hard safety blocks are untouched — the policy only governs the confirmation step. Every decision is logged and surfaces in `SAFETY_APPROVAL` event metadata as `confirmation_policy: {tier, risk_score, decision}`. Parallel fan-out paths cannot pause, so an escalated call degrades fail-closed with an explicit "retry sequentially" error.
- Tests: `tests/test_issue_499_confirmation_policy.py` (51) — policy object matrix, risk-band scorer, graph field round-trip/subgraph propagation, chokepoint tier behavior (never auto-approves, risk below/at threshold, always escalates auto-passed, tool override wins, no-policy unchanged), end-to-end graph execution with approval, and mutation-hardening assertions (exact error messages, to_dict shape, warning prefix, default-arg and separator boundaries).

### E2E Suite + Mutation Testing — #500
- ✅ **hermetic Playwright E2E against the real daemon** — `tests/e2e/` boots the actual daemon as a subprocess (private UDS socket, SQLite store, ws/cluster/http ports, `HOME` redirected, deterministic `FUSION_AGENT_STUDIO_API_KEY`) with a stub fusion-mlx: a threading HTTP server on an ephemeral port answering OpenAI-shaped `/v1/models` + `/v1/chat/completions`. Five tests cover the #500 acceptance path end-to-end: dashboard/workflows pages render from the daemon-served `web/dist`, a REST-created graph appears in the workflows list, REST graph execution returns stub-LLM events, same-origin SSE streaming (`EventSource` cannot set headers, so the endpoint takes `?api_key=`), and the full HITL loop — `confirmation_policy: always` pends a tool action, the Safety page approves it in the browser, and the blocked run completes with `pending_approval`/`approved` in the event stream. Guard-down fail-closed behavior is preserved (no product change): a PYTHONPATH stub package duck-types `fusion_guard.NativeGuardClient` for CI where no guard daemon runs.
- ✅ **`e2e` pytest marker, self-skipping** — `pyproject.toml` registers the marker and default `addopts` deselects it (`-m "not e2e"`), so the standard suite is untouched; `pytest tests/e2e -m e2e` runs the browser suite. Fixtures skip cleanly when playwright or the built dist is missing.
- ✅ **mutation pilot at 100%** — `setup.cfg` scopes mutmut to `agent_runtime/confirmation_policy.py` (108 mutants, pilot for the #500 core-runtime target). Weak-test findings were fixed by 21 hardening tests: survivors covered error-message content, `to_dict` key names, the parse-failure log line, the `""` default tool name (must never collide with override keys), and the single-space param join in risk scoring. Final run: 108/108 killed.
- ✅ **CI jobs** — `.github/workflows/ci.yml` gains an `e2e` job (build web dist, install playwright + chromium, run `pytest tests/e2e -m e2e`) and a `mutation` job (`continue-on-error`, publishes `mutmut results` + a junit artifact — informational, never gates merges).
- Tests: `tests/e2e/test_core_flows.py` (5) + `tests/test_issue_499_confirmation_policy.py` mutation-hardening additions (21).

### MCP Outbound Caveats Fixed — #488
- ✅ **ToolSearch ON by default** — lazy tool-schema loading no longer hides behind `FUSION_TOOLSEARCH=1`: it ships enabled, so schemas beyond `TOOLSEARCH_INLINE_LIMIT` (default 25) are deferred out of the prompt and the LLM finds them via `tool_search`. `FUSION_TOOLSEARCH=0|false|no` is now the opt-out restoring full inline schemas; `daemon.status` capabilities report the effective state. `tool_search` registers on the top-level LLM surfaces (daemon / api_server, via `_register_toolsearch()`) only — subagent/orchestrator registries stay caller-filtered so allowlist/denylist isolation keeps asserting exact tool sets.
- ✅ **StdioMCPTransport JSON-RPC id matching** — `_rpc` no longer treats the first stdout line as the answer. It reads until the response carrying the request's own id arrives, safely skipping interleaved notifications (`notifications/initialized`, progress, logging), blank/non-JSON lines, and server-to-client requests (foreign ids). Quiet servers and chatty standard servers both pair correctly.
- Tests: `tests/test_issue_343_toolsearch.py` — default-on + opt-out runtime tests, plus a spawned-subprocess chatty MCP server (notifications and a `sampling/createMessage` request interleaved before every response) proving stable pairing across consecutive requests.

### Process Title Remediation — #490
- ✅ **Product name in `ps`/Activity Monitor** — every long-running entrypoint (daemon, standalone REST api, cluster server, `fusion-mcp` stdio server) sets its process title via `agent_runtime/proctitle.py`, so `ps -axww -o comm` shows `fusion-agent-studio daemon` instead of bare homebrew `Python`. The helper prefers the shared `fusion_core.set_process_title`, falls back to a direct `setproctitle` import, then to a no-op log — services always start.
- ✅ **start.sh process matching updated** — `pgrep -f` now matches `agent_runtime.daemon_server|fusion-agent-studio daemon` (setproctitle rewrites argv on macOS, so both the pre-title module invocation and the post-title name must match); stop/status/restart verified against the retitled daemon.
- Dependency: `setproctitle>=1.3.0` added to core deps (helper still degrades gracefully without it).
- Tests: `tests/test_issue_490_proctitle.py` — helper layering (fusion_core → direct → no-op), api_server wiring, a real subprocess probe asserting the title lands in `ps`, and the start.sh pattern guard.

### Reasoning-Token Metering — #483
- ✅ **separate reasoning axis in budget accounting** — `TokenBudget` records `reasoning_tokens` alongside prompt/completion; hard caps (session/day/graph) keep evaluating on the prompt+completion total (documented contract — servers embed reasoning inside `completion_tokens`, so adding it to the total would double-count), while the split is visible in `budget.status`.
- ✅ **usage normalization at the client** — `FusionMLXClient` normalizes server usage into a flat `reasoning_tokens` key in both the non-streaming and SSE streaming paths, accepting the flat key (mlx-lm/gateway) or OpenAI-style `completion_tokens_details.reasoning_tokens`; `AgentContext.token_usage()` aggregates the split across all messages.
- ✅ **telemetry/SLO surfaces expose the split** — `llm.call` span attributes carry `reasoning_tokens`, and the telemetry engine meters a `tokens_reasoning` counter next to `tokens_prompt`/`tokens_completion` (visible in `telemetry.metrics` counters).
- Tests: `tests/test_issue_483_reasoning_tokens.py` — budget split + total-only thresholds + roundtrip, context aggregation (flat and nested), client normalization, telemetry counter, and the runtime metering call-signature contract.

### Subagent Roster + Default-On Delegation — #487
- ✅ **spawned subagents auto-register into the DurableRoster** — `SubAgentRunner.run()` registers the agent (name/team/capabilities) with status `running` right after spawn and settles it to `done`/`failed` at completion, so team queries see live subagents immediately; roster failures are logged and never break the run.
- ✅ **`subagent_spawn` is ON by default** — the LLM-facing delegation tool no longer requires `FUSION_SUBAGENT_TOOLS=1`; opt out with `FUSION_SUBAGENT_TOOLS=0/false/no`. Registration follows the toolsearch/skill-tools pattern: top-level LLM surfaces (daemon/api_server) call `_register_subagent_tools()`, while bare runtimes and subagent registries keep exact tool-set isolation (#341).
- ✅ **capability flag updated** — `daemon.status` reports `subagent_tools: true` under the same default-on/opt-out rule, so the GUI can state delegation availability accurately.
- Tests: `tests/test_issue_487_subagent_roster_default.py` — roster queryable after spawn (team + done status), failed-run roster status, roster-outage resilience, default-on + opt-out values, idempotent registration, and bare-runtime isolation.

### Approval-Noise Baseline Measurement — #486
- ✅ **before/after baseline exists and runs in CI** — `tests/proof/prove_approval_noise.py` (CI proof job) replays a fixed 100-call workload (60 readonly / 20 loopback HTTP / 15 write / 5 destructive) through the permission engine twice: baseline arm (auto-grading off — every non-denied call asks: 95 asks/100-calls) vs the production armed engine (readonly + loopback auto-allow: 15 asks/100-calls).
- ✅ **measured result: 84.2% approval-noise reduction** on that workload (claim was ≥ 70%) — printed by the proof, asserted by CI, and reproducible by anyone via `python tests/proof/prove_approval_noise.py`.
- ✅ **metric exposed in telemetry** — `TelemetryEngine.record_permission_noise()` computes asks-per-100-decisions into the `approval_asks_per_100_calls` gauge (plus `permission_decisions`); `telemetry.metrics` RPC refreshes it from the live permission engine, so the number is continuous, not a one-off.
- Tests: `tests/test_issue_486_approval_noise.py` — rate computation, zero/all-asks edges, gauge isolation, and the proof workload reduction assertion.

### LifecycleBus Production Consumer — #485
- ✅ **the lifecycle bus has a production subscriber** — `SessionLifecycleFeed` (`agent_runtime/lifecycle_consumer.py`) attaches to the runtime `LifecycleBus` when the daemon creates the runtime; bus events (tool/llm/agent domains, per session) mirror into a bounded per-session ring and forward into the daemon WS event ring as `lifecycle.event` (Last-Event-ID catch-up), so governance/canvas consumers read one stream instead of poking internals.
- ✅ **`sessions.lifecycle` RPC** — new session-dispatcher surface returning a session's event sequence + per-domain summary; when the in-memory feed is empty (post-restart daemon) it reconstructs state from the bus JSONL persistence (`FUSION_LIFECYCLE_JSONL_DIR`) transparently.
- ✅ **replay + JSONL round-trip verified** — restart reconstruction (fresh feed reloads identical event sequence and summary from JSONL) and write/reload/replay identity are test-asserted end-to-end, including through the RPC on a fresh daemon.
- Tests: `tests/test_issue_485_lifecycle_consumer.py` — feed subscription/mirroring, sink forwarding, daemon wiring into the event ring, RPC serving, post-restart RPC reconstruction, JSONL round-trip identity, disabled/missing-path edges.

### Web Component Tests for Governance Surfaces — #489
- ✅ **vitest + jsdom + Testing Library setup** — `web/vitest.config.ts` (React plugin, jsdom, `globals`, auto-cleanup) and `web/src/test/setup.ts` (jest-dom matchers, ResizeObserver/DOMMatrix stubs for React Flow, in-memory localStorage/sessionStorage fallbacks); dev-only deps, `bun run test` script, no build-path changes.
- ✅ **GovernancePage covered** — budget tab renders status and fires `budget.set` on submit (success toast), permissions tab renders agents + tool levels and fires `permission.update` on Allow/Deny toggle, events tab renders SLO cards + telemetry counters, artifacts tab opens a run-artifact triple (graph/environment/conversation). Two error paths: `budget.status` 401 surfaces the ErrorState with retry control (not a silent blank), and a failed `budget.set` shows the error toast while the tab keeps its data.
- ✅ **WorkflowCanvasPage safety surface covered** — pending approvals render in the governance panel; Approve/Deny fire `safety.approve`/`safety.reject`, refresh, and confirm via toast; a failed approval surfaces the error toast and the action stays pending (a failed decision never drops it). The panel-load path is exercised the way production reaches it (preselected graph in sessionStorage → loadGraph → refreshGovernance).
- ✅ **CI runs them** — the web job runs `bun run test` between typecheck and build, so a page regression that typechecks still fails the build.

### Graph Version History + Canvas Test Sidebar — #484
- ✅ **immutable per-save version records** — every `save_graph` records an immutable snapshot into the new `graph_versions` table (PK `graph_id, version`, `MAX(version)+1` per graph) in the same SQLite transaction as the upsert — a save lands with its version record or not at all. History is capped at 50 per graph (oldest pruned on write). Ships as migration v4 (idempotent, rollback-safe); fresh DBs get the table from the base schema.
- ✅ **version RPCs** — `graph.version_list` (newest first, no `data` blobs) and `graph.version_restore` (loads a record and saves it back as a NEW version — the replaced current state stays in history, nothing is lost). Invalid/missing `graph_id`/`version` raise typed errors.
- ✅ **canvas history panel** — left sidebar "Version history" section lists versions (newest first, timestamped) and restores with one click; restore reloads the canvas and refreshes the list.
- ✅ **canvas test sidebar** — right sidebar canned-input test runs reusing the SSE stream: run the selected node only (`only_node`), run downstream from it (`from_node`), or run the whole graph, each with the sidebar's input text; the last node result is captured and displayed for inspection.
- ✅ **cache-marker descope (rationale)** — the PRD's per-node cache markers (§7.4, item 4) are deferred: canvas already ships "run selected node only" + "run downstream", which delivers the don't-rerun-everything value; LLM node outputs are nondeterministic so cross-run result reuse risks silently serving stale answers; and the runtime has no per-node result store to key reuse on. Revisit if profiling shows the rerun cost matters.
- Tests: `tests/test_issue_484_graph_versioning.py` (10) + 3 canvas component tests (version list/restore RPCs, test-sidebar controls).

### GUI Persona File Editor — #504
- ✅ **shard-level persona file RPCs** — the N16 persona layers are shard directories (`agent.md` + `persona/*.md` + `rules/*.md`), but the GUI could only edit the flat merged layer (`agent.get/set_persona_layer`). Three new allowlisted RPCs close the gap: `agent.list_persona_files {layer,name}` lists the shard files (`agent.md` first, then sorted `persona/`+`rules/` fragments), `agent.get_persona_file` and `agent.set_persona_file` read/write a single file. A path allowlist regex (`^(agent\.md|(?:persona|rules)/[A-Za-z0-9_-]+\.md)$`) blocks traversal and arbitrary-extension writes — nothing escapes the layer directory.
- ✅ **persona tab in agent detail page** — new "Persona" tab renders the **effective persona** (applied layers, rules/memory-scope/skills declarations, conflict records from `agent.resolve_persona`) plus a **layer file editor**: pick global/tenant/team, enter the tenant/team name, load the file list, open a file in a markdown editor, create new shard files, and save through `agent.set_persona_file` — an end-to-end round-trip through the same on-disk format `load_layer` merges.
- ✅ **web RPC allowlist + standalone HTTP fix (live-verify finds)** — the three new methods are added to `WEB_RPC_ALLOWLIST` (the /v1/rpc bridge rejects non-allowlisted methods, so the tab would have 404'd), and the standalone+auth `keyedHttp()` transport in `web/src/sdk.ts` now forwards `method`/`body`/`headers` instead of silently forcing GET (every standalone RPC was landing as `GET /v1/rpc` → 404; embedded shell mode was unaffected).
- Tests: `tests/test_issue_504_persona_gui.py` (7) — file roundtrip + ordering, empty/missing layers, path allowlist (traversal/extension/case, nothing escapes the layer dir), global-vs-named layer contract, multiline rules preserved, web allowlist membership, and a daemon RPC roundtrip (list → set → list → get → bad-path error → resolve declarations).

### Persona-Pack Marketplace Distribution — #503
- ✅ **pack format** — a persona pack is a directory holding one layer stack (`agent.md` + `persona/*.md` shards + `rules/*.md`) plus a `manifest.json` carrying per-file sha256 checksums and a pack signature (sha256 over the canonical JSON of the file list — same hash family as the v0.8.9 marketplace sha256 work). `build_manifest()` signs; `verify_manifest()` re-checks every hash and the signature.
- ✅ **signed publish + verified install** — `PersonaPackManager.publish` verifies the source pack, copies it into the store (`~/.fusion-agent-studio/persona_packs/`), **re-verifies the copy**, and indexes it with tenant + visibility (`private` packs are invisible to other tenants). `install` re-verifies hashes and signature before anything is written, then unpacks into the persona root — tenant packs land in the **installing tenant's** scope (`persona/tenants/<tenant>/`), team packs in `persona/teams/<team>/`, global packs at the root.
- ✅ **deny-loosening rejection** — a pack whose `rules/` would remove an existing deny rule (same first-non-empty-line contract as `load_layer`) is refused with an explicit error and nothing is written; persona rules tighten permissions, a pack must never loosen them. Restating the same deny passes.
- ✅ **audit trail** — publish/install/refusals append to the marketplace JSONL audit trail (`persona_pack_publish` / `persona_pack_install` / `persona_pack_install_refused`, tenant-scoped per #481). RPC surface: `marketplace.persona_pack_publish` / `.persona_pack_install` / `.persona_pack_list`.
- Tests: `tests/test_issue_503_persona_pack.py` (13) — manifest roundtrip + tamper rejection (file hash, signature, missing manifest), publish/install roundtrip with tenant scoping, audit entries, private-pack visibility, store-side tamper refusal, deny-removal rejection (unit + e2e), and daemon RPC roundtrip.

### Automations REST Surface + Cron Failure Alerting — #501
- ✅ **trigger definitions editable over REST** — cron trigger definitions are plain JSON data managed via six authenticated routes: `GET/POST /v1/cron` (list / register: `id`, `name`, `expression`, `graph_id`, `input_data`, `loop_mode`, `interval_seconds`, …), `GET /v1/cron/{job_id}`, `DELETE /v1/cron/{job_id}` (404 when missing), `GET /v1/cron/executions?job_id=&limit=` (run history) and `POST /v1/cron/{job_id}/trigger` (manual fire; RPC-level `status:error` maps to HTTP 4xx, never a silent 200). Every mutation is audit-logged (`cron.create` / `cron.delete` / `cron.trigger`).
- ✅ **scheduled runs survive daemon restart** — jobs persist in the CronManager SQLite store (`cron.db`, WAL) and reload on boot; the daemon starts the scheduler loop on startup, so a graph registered with a cron expression fires on schedule with no user interaction. Firing is deduplicated by `idempotency_key=cron:{job_id}:{fire_time}` → `task.submit(TRIGGER_CRON)` (M1-5).
- ✅ **failure alerting hook** — `CronManager` accepts a `failure_callback(job, execution)` invoked on execution timeout/exception (after retry accounting); callback exceptions are logged and swallowed — a broken alert sink can never kill the scheduler loop. The daemon wires `_on_cron_execution_failure`: broadcasts a `cron.execution_failed` WS event (job id/name, graph id, execution id, status, error[:500]) and writes an audit record (`actor_id=cron:{job_id}`, result=failure). Webhook HMAC triggers were already verified in #455 and are not duplicated here.
- Tests: `tests/test_issue_501_automations.py` (10) — REST CRUD roundtrip + 404s + error mapping (TestClient, `_rpc` monkeypatched), restart durability (register → close → reload from same DB → due job fires with no user action), failure callback delivery (`exe.status="failed"`) and callback-exception isolation.

### Agents Console + Capability Door — #437
- ✅ **native agents console** — the f-ecommerce Agents console is now hosted by fusion-agent-studio itself (the `fas_client` HTTP proxy hop is gone): `web/console/` (agents list, Form/YAML/Test editor, assistant drawer, capability spine, seeded templates) is served at `/console` with its data surface on native REST routes (`/v1/agents-platform/*` — CRUD, compile, templates, assistant, publish, test).
- ✅ **capability door** — `agent_runtime/agent_platform/` ships a single audited dispatch door (`POST /v1/agent-platform/call`): capability lookup, status check, publisher-role resolve (registry wins; module-key callers are admin), draft denial (`version < 1`), write-role check, param re-validation, then dispatch by route kind — self-hosted REST routes dispatch in-process (no HTTP loop back to `:11442`), other modules route via the gateway shell proxy, node via ToolRegistry, RAG via FusionRAGClient, skill via SkillsStore. Mutations never execute directly — they land in the approval workbench (`/v1/agent-platform/approvals`, requester ≠ approver enforced), and an approved mutation executes through the same door (e.g. `graph.create` builds a minimal START→END skeleton on the primary engine via the real `graph.create`, persisted in AgentStore); every outcome is audited.
- ✅ **authoring YAML is the contract** — create/update compile through `yaml_compiler` (capability checks, effort → temperature mapping, no authority granting) and persist an `authoring.yaml` sidecar next to the manifest so the Form ↔ YAML round-trip is lossless; the Form is a view, not the source of truth.
- ✅ **publish registry resolves authority server-side** — publishing records the agent in `~/.fusion-agent-studio/publish_registry.json`; bridge tools (`bt_<agent>_<capability>`) dispatch in-process through the door instead of the removed HTTP console hop.
- Tests: `tests/test_issue_437_agents_console.py` (23).

### Conversational Agent Creation — #441
- ✅ **describe → draft → editor** — the studio Agents page (`#/agents`) now opens with the f-ecommerce conversational creator: a one-sentence composer ("Describe the agent you want…") + **Generate draft** wired to `POST /v1/agents-platform/compose` (NL → authoring YAML over the model gateway, honest failure returns), the "one sentence in, an editable draft YAML out" hint, and seeded sample cards (Use → compiles the template and opens it). A generated draft is saved via `/v1/agents-platform/agents` and lands straight in the Form/YAML/Test editor — `web/console/agents.html` accepts `?agent=<id>` deep links, so compile & sync, the capability picker (⚡ approval-gated / ◇ read-only), the sandbox test tab, and save → publish continue unchanged.
- ✅ **legacy quick-create kept** — the 5-step name/prompt/tools/model/color wizard remains as a secondary path ("Quick create").
- ✅ **SPA REST helper fix** — `apiPost` now sends `content-type: application/json` explicitly; FastAPI model endpoints (unlike `/v1/rpc`) answer 422 without it.

### External Approval Tasks + Decision Webhooks — #446
- ✅ **approval workbench as a service** — external consumers (e.g. EnviPermit) create review tasks on the shared workbench instead of a bespoke state machine: `POST /v1/agent-platform/approvals` with `{title, requester, assigned_to, payload, agent_id}` (`payload` is opaque consumer data, echoed back on decision). The store distinguishes `kind=mutation` records (door-created, approve dispatches the capability) from `kind=external` records (decision recorded only — no studio dispatch), with an in-DB schema migration for the new `kind`/`assigned_to`/`title` columns.
- ✅ **separation-of-duties enforced** — `requester == assigned_to` is rejected at creation (422); the requester can never decide their own task (403); when a task carries an assigned reviewer only that reviewer (or the workbench operator) may decide (403 otherwise). Decisions are idempotent-conflict-guarded (409 on double decide).
- ✅ **signed decision webhooks** — `POST /v1/agent-platform/webhooks` `{url, secret(≥16 chars), events}` registers a consumer endpoint (one per URL, re-register rotates the secret; secrets never appear in `GET` listings or `DELETE` responses). Every approve/reject fires an `approval.decided` webhook: HMAC-SHA256 of the raw body in the `x-fusion-signature` header, 3 attempts with backoff, delivery status tracked per endpoint, and a failed/unreachable webhook never breaks the decision path. REST: `GET/POST /v1/agent-platform/webhooks`, `DELETE /v1/agent-platform/webhooks/{id}`, decisions via `POST /v1/agent-platform/approvals/{id}/approve|reject` with `{decided_by, reason}`.

### Inbound Webhook Triggers — #455
- ✅ **external systems can start runs** — the `WebhookManager` is now wired to REST: `POST /v1/webhooks` `{name, graph_id, secret?, enabled?, rate_limit_per_min?}` registers an inbound trigger (secret auto-generated when omitted, returned exactly once at creation; never appears in `GET` listings). `GET /v1/webhooks` lists, `DELETE /v1/webhooks/{id}` removes, `POST /v1/webhooks/{id}/enabled` `{enabled}` toggles. Registrations persist to `~/.fusion-agent-studio/inbound_webhooks.json` (atomic write, 0600).
- ✅ **per-hook HMAC auth, mandatory** — `POST /v1/webhooks/{id}/invoke` authenticates with the HMAC-SHA256 hexdigest of the **raw request body** in the `X-Signature` header (never a re-serialization). Missing/invalid signature → 401, no run started, audit row written. Disabled/unknown hook → 404. Payloads are JSON objects, capped at 64KB (413).
- ✅ **idempotency + rate limit + audit** — optional `X-Idempotency-Key` header: a duplicate within the 10-minute window returns the original `run_id` (`deduped: true`) instead of double-firing. Per-hook token-bucket rate limit (default 30/min, 429 on burst). Every invoke is audited (hook id, source IP, signature validity, run_id, latency) and counters persist (`invoke_count`, `last_invoked_at`).
- ✅ **end-to-end curl example** (verifiable against a running daemon):
  ```bash
  # 1. register (needs studio API key when auth is configured)
  curl -s -X POST http://127.0.0.1:11442/v1/webhooks \
       -H 'content-type: application/json' -d '{"name":"demo","graph_id":"<graph-id>"}'
  # → {"webhook":{"id":"wh-…","secret":"…",…}}   # keep the secret, shown once

  # 2. trigger (no API key — the HMAC secret is the credential)
  BODY='{"text":"hi"}'
  SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "<secret>" | awk '{print $2}')
  curl -s -X POST http://127.0.0.1:11442/v1/webhooks/wh-…/invoke \
       -H "x-signature: $SIG" -H 'content-type: application/json' -d "$BODY"
  # → {"run_id":"<task-id>","status":"pending","deduped":false}
  ```

### Per-Run Agent Overrides on POST /v1/runs — #460
- ✅ **HTTP/UDS parity for per-run control** — `POST /v1/runs` now accepts an optional `spec` object (or top-level `tools` / `model` / `max_turns` / `budget_tokens`) with the same `SubAgentSpec` semantics the UDS `subagent.run` channel uses, so HTTP-only deployments (e.g. fusion-cowork `AgentExecutor` without daemon-socket access) no longer silently drop turn/token caps. Unknown spec keys and bad types are rejected with 400 (explicit, not ignored).
- ✅ **same execution machinery** — a run submitted with overrides dispatches through the new `subagent.run_task` RPC: background `SubAgentRunner` execution linked to the task record, with TaskStore writeback (`running` → `completed`/`failed`, `last_result` carries report/turns/tokens/agent_id), so `/v1/runs/{id}` polling and `/v1/runs/{id}/result` work unchanged. Cluster (`sandbox: multi-node:…`) delegation keeps its own path — overrides are local-only.
- ✅ **owned cancellation and shutdown** — task-linked subagent runners register with the daemon active-execution/run-control owner, and duplicate dispatch cannot replace an active execution's ownership. `task.cancel` waits for runner cleanup before writing a terminal TaskStore state and broadcasting a terminal event; if a cancellation-resistant runner returns a real completed/failed result during the drain, that outcome is preserved. Unresolved external effects or outstanding resources preserve `outcome_unknown`, `cleanup_complete=false`, and a nonterminal TaskStore row, including cancellation of graph guarded tools and successful runner completion with unresolved evidence. Successful completion never transiently writes `completed` when its effective run-control outcome is unknown; coroutine cancellation is not external-effect rollback. A cleanup timeout returns `cancel_timeout` over RPC and HTTP, leaves the task running, retains execution ownership, and can be reconciled by a later cancellation after the runner drains. Shutdown uses a bounded, non-canceling wait for subagent runners: it does not interrupt cleanup a second time, retains persistence if any runner remains alive after the deadline, and a later `stop()` retries the drain before closing persistence. Once an async-only cancellation timeout has drained with no unresolved operations, shutdown reconciles it to `canceled` and emits exactly one `task.canceled`; unresolved effects remain `outcome_unknown`. A stopped daemon instance reopens its prior task DB even if `FUSION_TASK_DB` changes before same-process restart; fresh startup honors the environment setting, and injected store paths survive restart.
- ✅ **max_turns off-by-one fix (pre-existing)** — `max_turns` was conflated with the graph-level node-visit iteration cap, so a complete single-answer subagent run consumed the cap on `start`+`llm` before the `end` node ran and reported `Max iterations exceeded` as a failure. The graph cap now gets +2 headroom; `max_turns` caps actual LLM turns.
- ✅ **end-to-end** (verified against a live daemon + loaded Qwen2.5-32B via fusion-mlx):
  ```bash
  curl -s -X POST http://127.0.0.1:11442/v1/runs -H 'content-type: application/json' -d '{
    "goal": "Reply with exactly the word: acknowledged",
    "spec": {"model": "mlx-community/Qwen2.5-32B-Instruct-4bit", "tools": [],
              "max_turns": 2, "budget_tokens": 2000}
  }'
  # → {"run_id":"task_…","status":"running","deduped":false,"spec_applied":true}
  # poll GET /v1/runs/{run_id} → completed; result carries turns=1 tokens=57 report="acknowledged"
  ```

### `agent_overrides` Contract on POST /v1/runs — #461
- ✅ **constraints, never expansions** — `POST /v1/runs` accepts an `agent_overrides` object (`tools`, `disallowed_tools`, `model`, `max_turns`, `budget_tokens`) on top of the #460 `spec` surface. When `agent_id` targets an agent with its own tool allowlist, the caller's `tools` is **intersected** with it — a caller cannot grant tools the agent doesn't have; the intersection is what runs.
- ✅ **strict validation, no orphans** — unknown `agent_overrides` keys and bad types → 400; tool names are checked against the live tool registry (`subagent.toolset`) **before** `task.submit`, so an unknown tool name (400) never leaves an orphan pending task behind. Also fixed a latent #460 bug: a `spec` without `max_turns`/`budget_tokens` no longer 400s.
- ✅ **who constrained what, verifiable** — every overridden run writes a `run.overrides` audit row (`actor=api`, effective overrides in `details`), and `effective_overrides` is exposed in three places: the POST response, `GET /v1/runs/{id}`, and the run's `last_result` (so `GET /v1/runs/{id}/result` carries it). Explicit `spec` values win over `agent_overrides` when both are sent.
- ✅ **end-to-end** (live daemon + loaded model):
  ```bash
  curl -s -X POST http://127.0.0.1:11442/v1/runs -H 'content-type: application/json' -d '{
    "goal": "Reply with exactly: ok",
    "agent_overrides": {"tools": [], "max_turns": 2, "budget_tokens": 2000}
  }'
  # → {"run_id":"task_…","status":"running","spec_applied":true,
  #    "effective_overrides":{"tools":[],"max_turns":2,"budget_tokens":2000}}
  # GET /v1/runs/{id} → completed, effective_overrides echoed
  # GET /v1/runs/{id}/result → last_result.effective_overrides present, report="ok"
  # unknown tool → 400 "unknown tool names: nuclear_launch", no task created
  ```

### Autonomous Inbox Consumer — #457
- ✅ **agents read their own mail** — rostered agents registered with `autonomous_inbox: true` and a `graph_id` binding get a daemon-resident background consumer (`FUSION_INBOX_POLL_INTERVAL`, default 5s): each unread mailbox message becomes a durable agent run (message body as input, sender/team context injected), acked **after** the task is durably submitted (at-least-once — a crash mid-conversation redelivers on restart), and the run's final output is posted back to the sender's mailbox as a `kind=reply` message. Human-driven agents are untouched (mail waits for RPC pull). Runs are idempotency-keyed by mailbox message id, so redelivery never double-fires.
- ✅ **roster config** — `team.roster_register` gains `graph_id` and `autonomous_inbox` (schema migration for pre-existing team.db is automatic). Observability via `team.inbox_metrics` RPC: processed/replies/errors counters, inbox depth, dispatch latency, per-agent breakdown.

### Peer-Daemon Push Wake on Mailbox Send — #459
- ✅ **push instead of poll-only** — after every successful mailbox insert, `Mailbox.send`/`Mailbox.broadcast` fire a best-effort POST to the configured peer daemons (fusion-cowork `POST /api/team/notify` contract, dahai80/fusion-cowork#194), so the cowork `RunnerPool` wakes immediately instead of waiting out its poll interval. The `InboxConsumer` poll loop (#457) stays as the safety net — a down, slow, or unreachable peer degrades silently to poll delivery.
- ✅ **never blocks, never raises** — notify runs on a fire-and-forget daemon thread (2s timeout); failures log at debug and the send path is unaffected. `broadcast` sends one wake for the whole batch (not one per recipient) since the peer consumer drains the inbox in a single pass.
- ✅ **env config** — `FUSION_TEAM_PEER_NOTIFY` (`0/false/off/no` disables, default on), `FUSION_TEAM_PEER_NOTIFY_URLS` (comma-separated, e.g. `http://127.0.0.1:11461/api/team/notify`), `FUSION_TEAM_PEER_NOTIFY_KEY` (optional static key sent as `Authorization: Bearer …` for peers whose web API has auth configured; cowork accepts Bearer or `x-api-key`). Unset URLs = disabled — zero behavior change for existing installs.
- ✅ **end-to-end** (verified against a live daemon pair): AS daemon log `peer notify url=http://127.0.0.1:11461/api/team/notify status=200` after `team.mailbox_send`, cowork log `POST /api/team/notify 200 OK`.

### Single-Point Key Resolution — #509
- ✅ **fusion_core.config adoption** — MLX client key, gateway client/admin key, and daemon-side key attach all resolve through `fusion_core.config` single points (`client_key()` / `gateway_admin_key()` / `admin_key()` / `resolve_api_key()`): `FUSION_CLIENT_KEY`, `FUSION_GATEWAY_API_KEY`, and `FUSION_ADMIN_KEY` are the standard env names; legacy aliases (`FUSION_MLX_API_KEY`, `MLX_API_KEY`) still work with a one-time deprecation warning; dev profile falls back to anonymous or `~/.fusion-mlx/settings.json` (`auth.api_key` / `shell.gateway_admin_key`), and `FUSION_PROFILE=prod` fails fast (RuntimeError) on a missing key. `fusion-core>=0.8.0` is now a hard dependency (on PyPI since 0.12.1 — plain pip resolution).
- Tests: `tests/test_issue_509_config_adoption.py`.

### Marketplace Robustness + Connector Grant Gate (v0.13.6) — #536 / #537
- ✅ **dict-shaped draft tools (#536)** — drafts written through the connector builder path store tool entries as `{"name": ..., "type": ...}` objects. `GET /v1/marketplace/agents` keyed catalog titles by that raw entry and 500ed every published agent in the workspace (`TypeError: unhashable type: 'dict'`). Entries now normalize to `name` (falling back to `id`), the full definition is preserved on the capability, and unrecognizable entries are skipped for that agent with a warning instead of failing the listing.
- ✅ **wiring example path (#537)** — the Apikeys page curl example now targets the real deployed-agent test route (`/v1/agents-platform/agents/<agent_id>/test`); the old `/v1/agents/<agent_id>/test` 404ed verbatim.
- ✅ **connector authorization gate (#537)** — builder capability chips backed by a connector (`source=connector`) show 🔐/授权 until that connector reports `connected`, then open an auth modal (OAuth2 / API key / webhook, per-type fields) instead of silently attaching. `connector.create` accepts the catalog's stable `connector_id`, `connector.connect` surfaces the failed auth probe reason through the RPC bridge `message`, and a capability attaches to the draft only after the grant succeeds; ungranted capabilities in an existing draft are marked 🔐.
- Tests: `tests/test_issue_536_marketplace_dict_tools.py`, `tests/test_issue_537_connector_grant.py`, `web/src/pages/studio/__tests__/BuilderPage.test.tsx` (connector gate cases).

### OAuth2 Grant + Sensitive-Scope Approval Binding (v0.13.7) — #539
- ✅ **OAuth2 grants complete end-to-end (#539 R1)** — the builder's OAuth2 modal collected `client_id`/`client_secret` while the backend auth probe (`connectors._test_auth`) requires `auth_config.access_token`, so every OAuth2 grant dead-ended at `Authentication test failed`. The modal now collects the access token directly — the field the contract actually requires — and the grant flow (create → connect → attach) completes; API-key and webhook paths unchanged.
- ✅ **sensitive-scope approval binding (#539 R2)** — connectors accept `sensitive_scopes` at create (and via update); `connector.connect` refuses to complete for a sensitive-scope connector without an `approval_ref`, and on success records `approval_ref` + `approved_at` on the persisted config for the audit trail. Connector capabilities pass channel-declared `sensitive_scopes` through the catalog, the builder modal shows an approval-reference field for them (submit disabled until filled), and the reference rides the connect call.
- Tests: `tests/test_issue_539_oauth2_sensitive_scopes.py` (7) — OAuth2 grant end-to-end, token-less failure reason, sensitive connect blocked without reference, reference recorded (trimmed + timestamped), non-sensitive unaffected, persistence round-trip, catalog pass-through; `BuilderPage.test.tsx` OAuth2 token submission + sensitive approval gating.

### Long-Context Prefix Cache (v0.13.8) — #541
- ✅ **Stable prompt-head contract** — fusion-mlx serves a block-aware prefix cache: a session only hits it when the assembled message list keeps a byte-identical head across turns. Two sites in the LLM node executor used to append the volatile per-turn artifact-context snapshot (and the artifact-long-text rendering, which embeds it) directly into `messages[0]`, churning the entire prefix every turn. Both now go into their own system message AFTER the stable head (system prompt + agent definition + constant suffixes), before conversation history. The contract is documented at the message-assembly site in `agent_runtime/_runtime_nodes.py` and enforced by a unit test asserting the head is byte-identical across calls with a changing snapshot.
- ✅ **Per-call prefix-cache visibility** — when the serving engine reports `usage.prompt_tokens_details.cached_tokens` (fusion-mlx OpenAI-compatible chat does), the `llm.call` telemetry span carries `prefix_cache_hit_tokens` + `prefix_cache_hit_rate`, so long-session cache behavior is visible per run in the run/metrics view.
- ✅ **Low-hit-rate operator signal** — a long session (prompt ≥ 4096 tokens, > 3 messages) with a hit rate under 50% logs a WARNING pointing at the prompt-ordering contract, so head churn is caught without waiting on dashboard checks.
- ✅ **Ops-level aggregate** — `mlx.status` / `mlx.pool` RPCs now surface the fusion-mlx prefix-cache aggregate (`hits` / `misses` / `hit_rate` / `tokens_saved` / lookup-latency percentiles) plus per-model `partial_tokens_skipped` counters from the admin stats endpoint.
- Tests: `tests/test_issue_541_prefix_cache.py` (9) — byte-identical head across calls, volatile snapshot outside the head, history after volatile blocks, span hit attributes present/absent, low-hit warning on long sessions (and none on short), pool-state prefix-cache passthrough.

### Acceptance Hardening (v0.13.9) — #543
- ✅ **KB/RAG ask contract pinned (#543-1)** — the acceptance run reported a 404 on `POST /kb/bases/{id}/ask`; live verification against fusion-rag v0.8.17 shows the nested `/kb` prefix IS mounted (`routes.py` prefix + `routes_search.py` no-prefix sub-router) and ask returns grounded answers. A contract test now pins the exact client paths (`/health`, `/kb/status`, `/kb/bases`, `/kb/bases/{id}/search`, `/kb/bases/{id}/ask`) so a prefix drift 404s the test suite instead of surfacing as a silent `rag_available=false` at run time. Live e2e verified: create base → ingest → chunk_count=1 → grounded ask with source → cleanup.
- ✅ **Graph creation validates structure, 422 not 500 (#543-2)** — `POST /v1/graphs` (and the `/graphs` alias) now runs structural validation before saving; a missing start node / dangling edge is rejected with 422 + `Graph has no start node`-style messages instead of saving fine and blowing up at run time. Content-schema checks (tool registry, condition expressions) stay on the daemon `graph.create` RPC — same soft/strict split as before.
- ✅ **Type-aware session error contract (#543-3)** — `GET /v1/sessions/{id}/messages` (and get/resume/fork/rename) on a run session id returns `SESSION_TYPE_MISMATCH` (expected=chat_session, actual=run, with a pointer to `/v1/runs/{id}`); an unknown id returns `SESSION_NOT_FOUND` — no more misleading `AGENT_NOT_FOUND` for a same-domain-different-resource mistake.
- ✅ **API key bootstrap guidance (#543-4)** — the keys page shows a first-run hint panel: full secret is shown once at create/rotate, the list only carries the prefix/id, lost secrets are rotated not recovered, and keys authorize `Authorization: Bearer` calls against published agents.
- Tests: `tests/test_issue_543_acceptance.py` (8) — rag client contract paths, knowledge-base ask delegation, graph 422 (missing start / dangling edge / valid saved), session type-mismatch + not-found; `ApikeysPage.test.tsx` bootstrap panel.

### Acceptance Residuals Round 2 + Web Workflow Canvas Foundation (v0.14.0) — #546, #550, #551
- ✅ **Graph create 500 → 422 (#546-2)** — `POST /v1/graphs` ran `AgentGraph.from_dict` outside any try; malformed payloads (e.g. `nodes: [42]`) raised and surfaced as 500. Now rejected with the same 422 `PARAM_FORMAT_ERROR` envelope as the structural check ("Graph data unparseable: …").
- ✅ **Execute-loop start-node validation (#546-3)** — `POST /v1/graphs/{id}/execute` now runs the structural validation before the runtime walks the graph; graphs saved before create-time validation (or built via daemon RPC) with no start node / dangling edges return 422 instead of a runtime error swallowed into `status="error"`.
- ✅ **KB ask 404 claim: not reproducible in code (#546-1)** — the route `POST /v1/knowledge-bases/{kb_id}/ask` exists (registered since v0.6.x) and `KnowledgeBaseManager.ask` degrades to a `rag_available=false` envelope, never a 404. The OpenAPI spec contract is pinned by test (ask/search/scan/graphs/execute paths), answering the issue's "confirm which endpoints actually exist" — a 404 from the acceptance run points at the shell/gateway proxy path or a stale build, not this service.
- ✅ **TS WorkflowGraph model + GraphCodec (#550)** — `web/src/lib/workflowGraph.ts` mirrors the studio unified model (studio#421, plan §6.2): `WorkflowGraph` / `WorkflowNode` / `WorkflowEdge` / `Port` with the `.message/.data/.tool/.json/.array/.any` port-type vocabulary, `schemaVersion` field with parse warnings for forward compat, and a `GraphCodec` (`toAgentStudioGraph` / `fromAgentStudioGraph`) round-tripping to the server `AgentGraphModel` shape in-process. Port compatibility matrix (same-type ok, `.any` escape hatch with warning, `.data`→`.json` migration mapping, reject-with-reason otherwise). Golden-file test: a studio-authored flow fixture loads, validates, and converts to a graph the existing server-schema validator accepts.
- ✅ **NodeDefinition + NodeRegistry — 17-type unified taxonomy (#551)** — `web/src/lib/nodeRegistry.ts` registers the full unified set (start, end, llm, agent, tool, mcp_tool, condition, question_classifier, loop, iteration, variable_aggregator, knowledge_retrieval, code, template, http_request, human_input, sub_flow) with keys identical to studio#427, palette metadata grouped by category, and typed `configSchema` forms (text/multiline/number/boolean/select/secret/tags/model) that drive the inspector without per-node bespoke forms. Metadata only on this surface — `run()` stays backend-side (execution is W1-4). A shared `node-taxonomy-17.json` fixture pins the cross-surface contract.
- Tests: `tests/test_issue_546_acceptance.py` (8) — OpenAPI route contract, ask degraded-not-404, create 422 unparseable, execute 422 pre-validation, execute valid path; `web/src/lib/__tests__/workflowGraph.test.ts` (12) + `nodeRegistry.test.ts` (7) — parse/validate, port matrix, codec round-trip + drop reporting, golden-file cross-surface, 17-key taxonomy parity.

### Reviewer Packs (v0.14.0) — #549
- ✅ **Four first-party reviewer packs as installable agent bundles** — `architecture-contract` (interface consistency, data-format drift, boundary violations, breaking-change risk), `security` (STRIDE pass, authn/authz gaps, injection/SSRF/path-traversal, secret leakage), `domain` (domain-correctness with pluggable per-domain knowledge notes), `red-team` (mandatory dissent — strongest-objective finding required, empty verdicts rejected). Each ships as a standard bundle (manifest.json + agent.md + skills) installable via `bundle.install` or `reviewer.seed`.
- ✅ **Structured findings contract** — every finding is `{severity: P0-P3, location, rationale, recommendation, pack}`; free-text-only verdicts are rejected at parse time and surface as a per-pack error, never a silent empty review.
- ✅ **Blind-review mode** — default `blind: true`: pack input = artifact + original request only; author reasoning/notes excluded from every pack prompt (configurable off, rendered as untrusted section).
- ✅ **Parallel fan-out with per-pack attribution** — N packs run concurrently (`asyncio.gather`); merged findings sorted by severity with per-pack status/count, and a failing pack is isolated (its error does not affect the others).
- ✅ **RPC + UI** — `reviewer.packs` / `reviewer.schema` / `reviewer.seed` / `reviewer.run` on the daemon; studio web 评审包 (Review) page (`#/review`) with pack selection, blind toggle, severity-badged findings and per-pack summary.
- ✅ **Pack authoring guide** — `docs/guides/13-reviewer-packs.md` (EN) + `_CN` (中文): findings contract, RPC surface, domain knowledge hooks, bundle layout, output-contract requirements for customer-authored packs.
- Live acceptance: 4 packs in parallel on a real design doc via fusion-mlx (Qwen3-0.6B) — 9.4 s wall clock (concurrent, not 4× serial), all findings schema-conforming, attribution correct, author note absent from every pack input (blind verified).
- Tests: `tests/test_issue_549_reviewer_packs.py` (19) — findings validation (free-text rejected), parse (fenced/scalar/prose), fan-out concurrency timing + attribution, blind/non-blind input assertions, per-pack failure isolation, severity ordering, 4-pack registry contract, bundle seeding, dispatcher wiring incl. run/seed/unknown-pack paths; `ReviewPage.test.tsx` (3).

### Flow Store (v0.14.x) — #555
- ✅ **First-class flow documents** — `FlowStore` (SQLite, `~/.fusion-agent-studio/flows.db`) persists web canvas WorkflowGraph documents: create / save / list / load / delete, no schema-migration framework in v1.
- ✅ **Version snapshots** — every save that changes the graph JSON records a snapshot; `list_versions` + `restore` write the snapshot back as a new current version (idempotent when graph unchanged).
- ✅ **Tenant-scoped** — flows carry `tenant_id` from the fusion-identity TenantContext (`''` in local mode); every read/write is tenant-filtered, cross-tenant load/delete is not-found.
- ✅ **Visible corruption** — a corrupt flow document raises an actionable error naming restore-from-snapshot or delete; invalid graphs (empty nodes, node missing id/type) rejected at save.
- ✅ **RPC + REST** — `flow.create` / `flow.save` / `flow.list` / `flow.load` / `flow.delete` / `flow.versions` / `flow.restore` on the daemon; REST `/v1/flows` CRUD + `/versions` + `/restore` (OpenAPI pinned). First-class API objects so cowork web GUI (#261) and studio can reference them.
- Tests: `tests/test_issue_555_flow_store.py` (9) — round-trip, snapshots+restore, tenant isolation, corrupt-flow error, invalid-graph rejection, unknown version, daemon wiring, OpenAPI, REST surface.

### Web Canvas Authoring Surface (v0.14.x) — #552
- ✅ **Palette derived from the #551 node registry** — groups follow the 17-type unified taxonomy by category; server-executable entries are draggable with their server node type (agent→planner, variable_aggregator→parallel, knowledge_retrieval→rag), types without a server executor render disabled with a planned marker (code, template, http_request, human_input, sub_flow, mcp_tool, question_classifier, iteration); server-native `error_handler` and `verify` stay first-class entries.
- ✅ **Snap-to-grid (16px, matching the dot background)** + `Delete`/`Backspace` node deletion + explicit Shift multi-select key.
- ✅ **Duplicate (⌘/Ctrl+D) and copy/paste (⌘/Ctrl+C/V)** of the current selection — internal clipboard, cloned nodes re-labeled, internal edges cloned and remapped, undo-history recorded.
- ✅ **Cross-surface structural parity** — golden fixture round-trips through the #551 codec so the same graph JSON renders identically in structure on studio and web (positions may differ); see `web/src/lib/__tests__/fixtures/studio-flow-fixture.json`.
- Deliberately deferred (not in the issue's acceptance criteria, tracked for W2): sticky note node, on-demand auto-layout.
- Tests: `web/src/lib/__tests__/palette.test.ts` (4 — registry coverage, all 11 server types reachable, planned set exact) + canvas palette component tests (2). Full web: 63 vitest, typecheck + build green.
### Canvas Inspector + Session-Only Secrets (v0.14.x) — #554
- ✅ **All unified node types configurable inline** — `fieldsForNode` now merges the server-mirrored `NODE_FIELDS` with the #551 registry `configSchema`, so every non-trivial node type (agent, mcp_tool, knowledge_retrieval, code, template, http_request, human_input, sub_flow, question_classifier, …) gets inspector fields with zero bespoke forms.
- ✅ **Secret fields, session-only** — masked `type=password` inputs backed by an in-memory session store (`secretStore.ts`); values are never written to node config, localStorage, or persisted JSON. Defense in depth: `stripSessionSecrets` removes any secret-typed key (`api_key`/`auth_token`/`password`/…) from the graph at save time — a test asserts the leaked value never reaches the `graph.update` payload.
- ✅ **Node card summary live-updates** — deterministic priority (model > tool_name > agent_id > flow_id > url > …), truncated to 48 chars, rendered from node state so inspector edits reflect on the card immediately.
- ✅ Registry additions: `http_request.api_key` and `mcp_tool.auth_token` as advanced secret fields.
- Tests: `secretStore.test.ts` (8 — store semantics, 17-type field coverage, secret-widget mapping, strip correctness + idempotence, summary priority/truncation) + canvas tests (2 — card summary rendering, save-payload secret stripping through the #396 diff confirm).

### Iteration + Variable Aggregator + FlowState (v0.14.x) — #556
- ✅ **`iteration` node type (server)** — runs the embedded sub-graph (`graph_json`, via the audited `__sub_graph__` path with depth gates) once per item from `tool_params.items_var`; per-item `item`/`item_index` variables thread into `input_mapping`; per-item output = the sub-graph's last RESULT (or LLM THINK) event, prefix-stripped. Results accumulate in `output_var` as a JSON list.
- ✅ **`variable_aggregator` node type (server)** — merges declared `input_vars` into one output (single var → value, multiple → dict); the gather counterpart of iteration and C5 parallel branches.
- ✅ **Visible cap breach** — `max_items` (default 100): over-cap input fails with an ERROR event (`cap_breach: true`) instead of silent truncation; sub-graph error stops iteration with partial results kept.
- ✅ **FlowState** — declared at the start node (`tool_params.flow_state`); seeded from a JSON-object input at run start; loop / iteration / aggregator events carry a `flow_state` snapshot in metadata.
- ✅ **Bounded execution** — items bounded by `max_items`, each sub-run bounded by graph `max_iterations`; recorded no-hang test at the cap (asyncio.wait_for).
- ✅ **Web variable inspector** — sidebar Variables panel live-updates from run SSE `metadata.flow_state`; `iteration` + `variable_aggregator` palette entries now server-executable (planned markers removed), `parallel` stays first-class.
- Tests: `tests/test_issue_556_flow_iteration.py` (8 — per-item subgraph + aggregation, flow_state seeding + snapshots, visible cap breach, missing/non-list items, aggregator contract, multi-var merge, no-hang at cap, validate) + canvas test (1 — inspector renders snapshot) + palette tests updated (iteration/aggregator reachable, parallel preserved).

### Managed SSE Runs (v0.14.x) — #553
- ✅ **Execution decoupled from the HTTP connection** — graph streaming runs in a background `asyncio.Task` (`RunRegistry` / `ManagedRun`); a dropped browser no longer kills the run. Every frame carries a monotonic `seq` into a 5000-frame replay buffer.
- ✅ **Cancel while streaming** — `POST /v1/graphs/{graph_id}/execute/stream/{run_id}/cancel` aborts the background task; the stream receives a `cancelled` frame. Canvas shows a Cancel button while running.
- ✅ **Reconnect without duplicates** — the stream endpoint accepts `resume_run_id` + `last_seq`; the server replays exactly the frames past `last_seq` marked `replay: true` (client skips re-rendering them). Unknown run = 404; resuming past `done` terminates immediately.
- ✅ **Canvas run controls** — `run_started` frame captured client-side; EventSource errors auto-reconnect with resume (3 retries, backoff) instead of dying silently, then fail visibly in the event feed. **Step** button executes exactly one hop (`only_node` = first non-start node).
- ✅ **Run lifecycle hygiene** — finished runs reaped after 300 s TTL, hard cap 50 runs, keepalive SSE comments on 15 s idle.
- Tests: `tests/test_issue_553_managed_runs.py` (11 — run_started/seq ordering, resume replay + no-leak + past-done termination, unknown-run 404, cancel endpoint, only_node managed path, buffer cap, TTL/hard-cap reap, cancel task semantics) + canvas tests (2 — Step fires `only_node` of first non-start node; Cancel closes the stream and POSTs the cancel endpoint).

### Run-Loop Parity (v0.14.x) — #561
- ✅ **stop_reason on every LLM hop** — THINK events now carry `metadata.stop_reason` from the documented semantic set: `tool_use` (model requested tool calls; auto-continue feeds the result back), `max_tokens` (finish_reason `length`, truncated output), `end_turn` (turn finished without tool calls). Pending approvals surface `pause_turn` on the `safety_approval` event. Terminal reasons remain on the END event (`end_turn` / `max_iterations` / `budget_exceeded` / `cancelled`).
- ✅ **Tool_use auto-continue verified at graph level** — an `llm` node with `loop_mode="agent"` emitting tool_use triggers the tool and continues the run without any hand-wired return edge; each hop is a THINK event with its own stop_reason. Live evidence: `tests/proof/prove_run_loop_parity_561.py` (2 hops, `['tool_use', 'end_turn']`, json_parse tool called and result fed back, real local model).
- Tests: `tests/test_issue_561_run_loop_parity.py` (6) — hop stop_reason sequence, multi-hop auto-continue (no return edge), non-agent node tool_use surfacing, max_tokens hop, pause_turn on pending approval, semantics documented.

### Human-in-the-Loop + Flow-as-Tool (v0.14.x) — #557
- ✅ **`human_input` node type (server)** — pauses the run for a human decision: persists a checkpoint, emits a `safety_approval` event (`kind: human_input`, with `input_id` / `input_var` / `prompt` / `fields`), and waits on an in-process future. Approve (with value) sets `input_var` and continues; reject terminates the branch visibly with an ERROR event carrying the reason; timeout emits a `paused` CHECKPOINT and ends the stream (`stop_reason: paused_human_input`).
- ✅ **Resume across backend restart** — `resume_from_checkpoint` accepts `human_inputs={input_var: value}`; a NEW runtime on the SAME store re-executes the paused node, sees the seeded decision, and runs to `end_turn` (restart E2E covered).
- ✅ **`human_input.respond` / `human_input.list_pending` RPC** — answer pending inputs over the daemon; consumer-safe (future registered before the request event is emitted).
- ✅ **`sub_flow` node type (server)** — flow-as-tool: loads a saved graph by `flow_id` from the store and reuses the audited sub-graph path (depth gates, input/output mapping). Output mapping now reads post-execution sub values with pre-exec fallback.
- ✅ **Canvas decision card** — `safety_approval` frames with `kind: human_input` render an "Awaiting human input" card with value input + Approve/Reject, answered via `human_input.respond`; palette entries for both node types are now server-executable.
- Tests: `tests/test_issue_557_human_input.py` (10 — approve resolves + continues, reject reason + branch termination, timeout pause, pre-seeded consume path, restart E2E resume-to-end_turn, sub_flow values in/out, missing/unknown flow errors, RPC respond + list_pending, validate) + canvas test (1 — decision card renders and responds).

### Template Library + Run History (v0.14.x) — #558
- ✅ **FlowStore v2 `kind` column** — flows and templates share one store; v1 databases migrate automatically (`ALTER TABLE flows ADD COLUMN kind`), existing rows keep `kind='flow'`. `list_flows(kind=...)` filters (`''` = no filter).
- ✅ **7 builtin graph templates (plan §7.3)** — `basic-llm-prompt`, `rag-qa`, `agent-with-tools`, `supervisor-worker`, `human-approval-flow`, `document-pipeline`, `iteration-map`; registered via `register_plan_templates()` and validated clean at load.
- ✅ **`flow.template_list` / `flow.template_save` / `flow.template_instantiate` / `flow.template_delete` RPC** — template gallery over the daemon: builtin + tenant-saved templates, instantiate clones a fresh graph (`{name}-instance`, new id), tenant-scoped saves. (`template.*` stays owned by the deploy dispatcher's agent templates.)
- ✅ **RunHistoryStore (`agent_runtime/run_history.py`)** — every managed run archives its event frames (capped 500) on completion; derives terminal status (completed/failed/cancelled) + per-node last-status; `list_runs(graph_id, limit)`, `load_run`, `diff_runs` (node-by-node a/b/changed).
- ✅ **`run.history_list` / `run.history_get` / `run.diff` RPC** — canvas consumes the archive; the store is created lazily on first history call.
- ✅ **Managed-run archive hook** — `_execute_managed_run` finally-block saves `run.buffer` into run history (best-effort, failure only warns).
- ✅ **Canvas surfaces** — template gallery button + modal (builtin/custom badges, click to instantiate); "Save as template" row; run history panel with status colors, per-node status line, Replay (restores node stats + governance events), two-pick Diff table; empty canvas auto-opens the gallery.
- Tests: `tests/test_issue_558_templates_history.py` (15 — v1 migration, kind filter, builtin validation, LLM/iteration/human-approval template runs, template RPC roundtrip + tenant isolation + name-required, summarize/save/list/load, 500-frame cap, diff, history dispatcher roundtrip + lazy store) + canvas tests (2 — gallery instantiate fires `flow.template_instantiate` + `graph.create`; history panel Replay/Diff fire history RPCs).

### Create-New-Graph Entry (v0.14.x) — #605
- ✅ **Canvas inline graph creation** — graph creation was API-only (`graph.create` reachable only via import/templates); the canvas workflow selector now offers a `+ New workflow…` inline entry that opens a name input (Enter or Create to submit) and builds a fresh empty graph, refreshes the selector and loads it for editing. Create failures surface through the toast instead of silently no-oping.
- Tests: canvas component tests (2 — selector entry fires `graph.create` + loads the new graph; failure shows the `Create failed` toast).

### Web GUI Live-Use Fixes (v0.14.x) — rpc-bridge allowlist + UX
- ✅ **13 missing `WEB_RPC_ALLOWLIST` rows** — shipped GUI features silently 400'd on the deny-by-default `/v1/rpc` bridge: flow templates (gallery empty dialog), reviewer packs (`HttpError: status 400` on the Review page), graph version history, NL builder (`graph.nl_plan`), HiTL responses (`human_input.respond`), run history/diff. Each row now allowlisted + contract-tested; `respond` added to the audited mutating verbs. Live-verified against a restarted daemon: `flow.template_list` 200 (8 templates), `reviewer.packs` 200 (4 packs).
- ✅ **StudioNav "More" dropdown** — the panel was absolutely positioned inside a `overflow-x-auto` nav, which clips vertical overflow (CSS: one non-visible axis forces the other to auto) — it opened but rendered invisibly. Now portaled to `<body>` with fixed positioning at the button's viewport rect.
- ✅ **Chat delete two-step confirm** — `window.confirm()` is suppressed in the sandboxed shell iframe (returns false with no dialog), so Delete appeared dead. Replaced with an inline two-step "Confirm delete?" button.
- ✅ **Marketplace card grid** — flat `DataTable` replaced with a package-card grid: per-type lucide icon, version/type/author/downloads badges, clamped description, installed state, hover elevation; token-based colors (dark-mode safe).
- ✅ **Template gallery empty state** — the auto-opened gallery now shows "No templates available" instead of a blank dialog when the list is empty.
- Tests: `tests/test_issue_330_rpc_bridge.py` +5 allowlist contract rows; web suite 110/110.

### Evidence-Based Tool Pruning Telemetry (v0.18.16) — #799
- ✅ **Per-session tool-usage ledger** — every allowed tool admission is recorded (session, tool) into `~/.fusion-agent-studio/tool_usage_ledger.json` (atomic writes, most-recent 60 sessions kept, fail-soft: a broken ledger never affects admission). Work-surface tools (file/shell/git-class) are recorded too but never proposed for pruning.
- ✅ **Deterministic unused-streak proposals** — `tool.pruning_report` (daemon RPC) walks each loaded tool newest-first across sessions and proposes tools unused for ≥5 consecutive sessions (rarely-needed classes such as `mcp_*`/`computer_*` get a 3× longer streak; any observed use resets the streak). The report attaches per-tool schema token estimates and an aggregate `est_tokens_saved_per_request`, so the would-be saving is measurable before any pruning is enabled. Telemetry-only by design — writing exclusions into settings is a separate explicit step (borrowed from TokenEconomizer's decide-vs-apply separation; zero model calls in the pruning path).
- Tests: `tests/test_issue_799_tool_pruning.py` (17 — ledger roundtrip/pruning/corrupt-file degrade, streak reset, rare-class multiplier, report shape, RPC enable/disable, pipeline admission recording + fail-soft).

### Integration
- ✅ **fusion-mlx** — Apple Silicon optimized model serving
- ✅ **OpenAI-compatible API** — Works with any OpenAI-compatible backend
- ✅ **HTTP REST API** — FastAPI on `127.0.0.1:11442` (launched by `start.sh` via the daemon). Routes under both `/v1/*` and `/api/v1/*` (alias) so external clients using either convention resolve. Agent index auto-rebuilt from on-disk manifests on startup.
- ✅ **Role HTTP service (#921)** — authenticated async runs for the four deck-building roles (`fusion-cowork#823` adapter surface): `POST /v1/roles/{researcher,editor,patch,visual-qa}/runs` returns `202 {run_id, role, status, trace_id}` over a pre-claimed durable TaskStore record, and `GET /v1/roles/runs/{run_id}[/result]` polls canonical results (`dossier` / `deck` / `operations` / `slide_assessments` + `total_tokens`). Mandatory API-key auth (no trusted mode), `x-trace-id` echo on every response and error, structured `{detail:{error:{...}}}` envelopes, bounded arXiv retrieval, visual QA limited to validated base64 PNG/JPEG (8 MB/slide, max 20 slides — no caller filesystem reads). Model work goes through the daemon-wired LLMGateway only. Structured-output runs retry once without `response_format` when constrained decoding returns zero tokens; `FUSION_ROLE_VQA_MODEL` points `visual-qa` at a vision-capable model (`MODEL_UNSUPPORTED_MODALITY` otherwise). Guide: `docs/guides/18-role-http.md`; proof: `python tests/proof/prove_role_http.py`.
- ✅ **fusion-multi-node cluster store (#450)** — `FUSION_SESSION_STORE=cluster` selects a `ClusterSessionStore` HTTP client of the multi-node master's shared session store (`GET/PUT/DELETE /api/v1/session-store[/{id}]`, `POST .../{id}/fork`), so a session checkpointed on node A resumes on node B; base URL from `FUSION_CLUSTER_URL` (default now the registered master port `http://127.0.0.1:11452`, was an unregistered 11457), Bearer auth from `FUSION_CLUSTER_TOKEN` (also sent on sandbox run delegation). SQLite default path unchanged; unreachable clusters fail visibly instead of falling back.
- ✅ **supervisor disposition (#453)** — the fusion-supervisor (`fusion-sv`) manifest no longer manages ports that have no always-on process: `fusion-agent-studio-ws` (11433, opt-in `FUSION_ENABLE_WS=1` feature port), `fusion-agent-studio-web` (11460, vite dev server — production serves the static dist via the daemon/gateway), and `fusion-agent-studio-deployer` (11453, `deployer.py` is an export library with no listener) are marked `supervise: false` in `architecture/port-registry.yaml`. `fusion-agent-studio` (11442) and `fusion-agent-studio-cluster` (11457, embedded in the daemon) remain supervised.
- ✅ **fusion-projects** — project_service binds agents via `GET /api/v1/agents` (set `FUSION_AGENT_STUDIO_URL=http://127.0.0.1:11442`)
- ✅ **Web UI (#327, #330/#331)** — union-web shell module under `web/` (React + vendored `@fusion/web-ui`/`@fusion/web-sdk`): workflow list + JSON create/edit, run monitor, run detail, plus the migrated AgentStudio console (#330/#331) — Agents/AgentDetail CRUD, Dashboard, Team (swarm/plaza/orchestrate), Memory, Safety, Connectors, Apikeys, Cron, Hooks, Tools (dynamic register), Skills, Marketplace, Chat, and the AIAgent per-token SSE chat with Logs/Events debug tabs. N9 GUI parity adds four-class permission cards (folder/code/network/remote) on the Safety page, a thinking-channel toggle (`thinking=0|1` on the SSE routes) with a dedicated reasoning panel, and versioned run artifacts (graph + environment + conversation) surfaced in the Governance page. Studio pages talk through the deny-by-default `POST /v1/rpc` allowlist bridge; agent streaming uses `GET /v1/agents/{id}/execute/stream`. Embedded via the fusion-gateway shell at `/shell/fusion-agent-studio/` (module-key auth injected by the gateway proxy), standalone dev server on `:11460`, and the built SPA served by the daemon at `GET /`. #399: registration of web/manifest.json injects `upstream` + `api_key` into the gateway payload so the dynamic proxy (UpstreamFor) resolves `/shell/fusion-agent-studio/` without static web_shell.modules config; upstream = `FUSION_SHELL_UPSTREAM` env > manifest > `http://127.0.0.1:11442`, api_key = `FUSION_AGENT_STUDIO_API_KEY` env > `~/.fusion-agent-studio/web_module_key` — never written to the repo manifest. See `web/README.md`.
- ✅ **macOS native** — SwiftUI app with WKWebView canvas integration
- ✅ **i18n** — English and Chinese UI strings

- ✅ **Agent commodity standard (#570)** — the agent is the first-class commercial commodity: capability fields (prompt pack, tool allowlist, KB binding, version, eval-set ref, docs pack) are the product; the model binding is a separate replaceable field. One definition ships dual SKUs (`local` = MLX local model, zero data egress; `pro` = cloud model via gateway model matrix) differing only in `model_bindings` — the capability fingerprint is invariant across SKUs. Docs five-pack (README EN/CN + Quickstart + Capability spec + Eval report + Changelog) is a release gate: `commodity.publish` and `marketplace.publish` both reject listings missing any item. First family: the four reviewer packs (#549) published as `reviewer-architecture-contract` / `reviewer-security` / `reviewer-domain` / `reviewer-red-team` with per-pack eval sets (`eval-sets/`) and honest live eval reports under `docs/agents/<agent>/`. RPCs: `commodity.validate` / `commodity.from_reviewer_pack` / `commodity.publish` (attaches eval summary to the listing) / `commodity.eval_report` (runs the eval set through the reviewer runner on the selected SKU binding). See `docs/guides/` and `docs/agents/`.

---

## Project Structure

```
fusion-agent-studio/
├── agent_runtime/          # Core engine
│   ├── graph.py            # AgentGraph data model
│   ├── context.py          # Execution context
│   ├── runtime.py          # State machine engine
│   ├── executor.py         # Node executor
│   ├── orchestrator.py     # Multi-agent orchestration
│   ├── persistence.py      # SQLite persistence
│   ├── exporter.py         # Python script export
│   ├── templates.py        # Preset templates (8)
│   ├── api_server.py       # FastAPI + WebSocket server
│   ├── daemon_server.py    # UDS JSON-RPC 2.0 daemon (40 core RPCs)
│   ├── dispatchers/        # 11 Sub-Dispatchers
│   │   ├── base.py         # SubDispatcher ABC
│   │   ├── agent.py        # Agent lifecycle handlers
│   │   ├── chat.py         # Chat engine handlers
│   │   ├── deploy.py       # Deploy/export handlers
│   │   ├── infra.py        # Infrastructure handlers
│   │   ├── knowledge.py    # Knowledge/RAG handlers
│   │   ├── marketplace.py  # Marketplace handlers
│   │   ├── memory.py       # Memory management handlers
│   │   ├── planner.py      # Planner handlers
│   │   ├── safety.py       # Safety/verify handlers
│   │   ├── team.py         # Team/orchestration handlers
│   │   └── workflow.py     # Workflow engine handlers
│   ├── fusion_code_bridge.py # fusion-code subprocess bridge
│   ├── agent_templates.py  # 8 agent config templates
│   ├── graph_editor.py     # DAG editor backend
│   ├── metrics_engine.py   # Inference metrics
│   ├── agent_marketplace.py# Agent marketplace
│   ├── data_ingestion.py   # Document readers + ETL + chunking
│   ├── code_sandbox.py     # AST check + diff + sandbox-exec
│   ├── aware_engine.py     # 3-Tier aware cascade
│   ├── fmp_router.py       # FMP v2 (@Mention + turns + dedup)
│   ├── knowledge_engine.py # SQLite-vec + FTS5 hybrid search + RRF
│   ├── llm_gateway.py      # Unified model proxy + fallback chain
│   ├── swarm_router.py     # Agent handoff + hop limit + delegation
│   ├── undo_manager.py     # Canvas undo/redo
│   ├── variable_manager.py # Variable management
│   ├── json_schema.py      # Structured output
│   ├── debugger.py         # Step debugger
│   ├── prompt_templates.py # Reusable prompt templates
│   ├── sub_graph.py        # Sub-graph support
│   ├── triggers.py         # Webhook + Cron
│   ├── i18n.py             # Internationalization
│   ├── deployer.py         # One-click deploy
│   ├── connectors.py       # External connector manager (OAuth2/API Key/Webhook)
│   ├── apikey_manager.py   # API key lifecycle (create/rotate/revoke)
│   ├── style_manager.py    # Output style templates (5 builtin + custom)
│   ├── workflow_engine.py  # 6-pattern workflow execution engine
│   ├── session_manager.py  # Fork/background session manager
│   ├── telemetry.py        # OTLP-compatible telemetry (spans/traces/metrics)
│   ├── verifier.py         # Adversarial N-skeptic verification
│   └── safety.py           # Safety gateway + risk classifier
├── sdk/                    # Agent SDK (programmatic access)
│   ├── __init__.py         # Agent, Tool, AgentClient public API
│   ├── agent.py            # Agent dataclass + run/stream/fork
│   ├── tool.py             # Tool dataclass + OpenAI schema
│   └── client.py           # JSON-RPC 2.0 AgentClient
├── plugins/                # Built-in workflow plugins
│   ├── code_review/        # 5-agent code review (manifest.json)
│   ├── feature_dev/        # 3-agent feature development
│   ├── security_scan/      # 3-agent security scanning
│   ├── pr_review/          # 6-agent PR review
│   └── agent_builder/      # Agent scaffold wizard
├── tools/                  # Tool system
│   ├── base.py             # BaseTool abstract class
│   ├── registry.py         # Tool registry
│   ├── file_tools.py       # File operations
│   ├── terminal_tools.py   # Shell execution
│   ├── git_tools.py        # Git operations
│   ├── text_tools.py       # Text processing
│   ├── http_tools.py       # HTTP requests
│   ├── code_tools.py       # Code execution
│   ├── data_tools.py       # JSON/CSV/Base64
│   ├── utility_tools.py    # Date/UUID/Hash/Path/Zip
│   ├── db_tools.py         # SQLite + annotation + perf monitor
│   └── plugin_manager.py   # Dynamic plugin loader
├── server/                 # fusion-mlx communication
│   ├── fusion_mlx_client.py# HTTP client
│   └── process_manager.py  # Process lifecycle
├── web/                    # Web UI (#327, union-web shell module)
│   ├── src/                # React app: studio console (15 tabs) + workflows / runs pages
│   ├── vendor/@fusion/     # Vendored web-ui + web-sdk sources (CI self-contained)
│   ├── manifest.json       # Shell manifest registered with fusion-gateway
│   └── dist/               # Built SPA, served by the daemon at GET /
├── tests/                  # 1591 tests
│   ├── test_runtime.py     # Runtime engine tests
│   ├── test_graph.py       # Graph model tests
│   ├── test_tools.py       # Tool tests
│   ├── test_business_scenarios.py # End-to-end business scenario tests
│   ├── test_agent_handlers.py    # Agent/marketplace handler tests
│   ├── test_workflow_engine.py   # Workflow engine tests
│   ├── test_session_manager.py   # Session manager tests
│   ├── test_telemetry.py         # Telemetry engine tests
│   └── ...                 # 18+ test files total
└── examples/               # Example graphs
    ├── code_assistant.json
    ├── file_organizer.json
    └── terminal_automation.json
```

---

## Comparison with Alternatives

| Dimension | Dify.AI | Coze | n8n | LangFlow | **Agent Studio (us)** |
|-----------|---------|------|-----|----------|----------------------|
| **Inference engine** | Ollama/external API | Cloud API | External API | External API/Ollama | **fusion-mlx (MLX native)** |
| **Apple Silicon perf** | ❌ | ❌ | ❌ | ❌ | **✅ 2-bit quant, continuous batching** |
| **Local offline** | ⚠️ Partial | ❌ | ✅ | ✅ | **✅ 100%** |
| **Privacy** | ⚠️ Self-host | ❌ Cloud | ✅ Self-host | ✅ Self-host | **✅ Data never leaves device** |
| **Desktop native** | ❌ Web | ❌ Web | ❌ Web | ❌ Web | **✅ macOS SwiftUI** |
| **System tools** | ❌ | ❌ | ⚠️ Some | ❌ | **✅ Terminal/File/Git/Xcode** |
| **Multi-model** | ❌ (Ollama single) | ✅ Cloud | ❌ | ❌ | **✅ EnginePool + MemoryEnforcer** |
| **Quantization** | ❌ (limited GGUF) | ❌ | ❌ | ❌ | **✅ 40+ formats, 2-bit extreme** |
| **Cost** | Cloud API fees | Cloud API fees | Free | Free | **Zero API cost, unlimited calls** |

---

## Development

CI runs Python tests, proof scripts and mutation checks on macOS for Python changes. E2E also runs on macOS for web changes. When these checks have no applicable tests, they report under their existing names on Ubuntu without waiting for a macOS runner.

```bash
# Install dev dependencies
pip install -e ".[test]"

# Run all tests
pytest tests/

# Run with coverage
pytest tests/ --cov=agent_runtime --cov=tools --cov=server

# Reproduce the Researcher multi-hop retrieval ablation (#913)
python tests/proof/prove_researcher_ablation.py
```

The Researcher ablation uses 18 manually authored synthetic cases (nine 2-hop, nine 3-hop), equal search budgets, and the production citation-pool lock. It writes raw rows and metrics to `tests/proof/evidence/issue_913_ablation.json`. The deterministic treatment improves evidence coverage, but production integration remains disabled until live local-model citation selection, an independent held-out set, and Editor evidence-bundle acceptance are verified. `answer_accuracy` in this fixture means all gold evidence is cited; it is not a natural-language model-quality score.

# Create a new tool
python -c "from tools.plugin_manager import PluginManager; from tools.registry import ToolRegistry; pm = PluginManager(ToolRegistry()); pm.create_plugin_template('my_tool')"

# Web UI (bun required) — dev server on :11460, proxies /v1 to daemon :11442
cd web && bun install && bun run dev
```

### Test Stats
- **3545 tests**, 0 failures
- **94%+ statement coverage**
- **Python 3.11+** compatible
- **16 business scenario integration tests** covering: agent lifecycle (create→configure→execute→delete), skill management, soul management, marketplace (publish→search→install), memory (store→recall→delete), safety (check→evaluate→policy), planner, deploy export/import, templates, graph CRUD, agent filtering, env health, RAG, ping

---

## Release & PyPI Publishing

Patch releases ride the release-PR flow (bump → PR → CI green → squash merge → tag → GitHub release). Publishing to PyPI is automatic: `.github/workflows/publish.yml` fires on `release: published`, builds the sdist/wheel, sanity-installs the wheel, and uploads via PyPI trusted publishing (OIDC, no stored token; `environment: pypi`).

One-time PyPI setup (pending publisher): on pypi.org register project `fusion-agent-studio` with a pending trusted publisher — owner `dahai80`, repo `fusion-agent-studio`, workflow `publish.yml`, environment `pypi`.

A `workflow_dispatch` dry-run (build only, no upload) is available for checking packaging without shipping.

The wheel ships the Python service (daemon RPC + REST API + CLI `fusion-agent` / `fusion-mcp`); the React web UI is served separately via fusion-web-shell (`web/dist` degrades gracefully when absent).

Every published release also carries per-platform bundles in the release assets — `fusion-agent-studio-<ver>-windows.zip`, `-ubuntu.tar.gz`, `-macos.tar.gz` (universal wheel + OS-specific `INSTALL.txt` + sha256), built by the `release-assets` matrix job in `publish.yml` (windows-latest / ubuntu-latest / macos-15).

---

## License

Apache License 2.0

## Acknowledgments

- [fusion-mlx](https://github.com/dahai80/fusion-mlx) — Apple Silicon model serving
- [MLX](https://github.com/ml-explore/mlx) — Apple's machine learning framework
- [Dify.AI](https://github.com/langgenius/dify) — Reference for visual agent orchestration
