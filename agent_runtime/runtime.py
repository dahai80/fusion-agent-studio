"""Agent Runtime Engine — state machine that drives the agent execution loop.

The runtime coordinates the LLM -> tool -> observe -> decide cycle,
calling fusion-mlx via HTTP API for LLM inference and executing tools
locally. Supports streaming, condition expressions, variable interpolation,
debugger hooks, structured output, and sub-graph execution.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator

from .budget_engine import RunBudget, RunBudgetTracker
from .compactor import Compactor
from .context import AgentContext, AgentEvent, AgentEventType
from .debugger import StepDebugger
from .graph import AgentGraph
from .llm_gateway import LLMGateway
from .prompt_templates import PromptTemplateManager
from .sub_graph import SubGraphRegistry
from .token_budget import TokenBudget
from .tool_pipeline import PipelineScopedFunnel
from .tool_pruner import PROTECTED_TOOL_PREFIXES
from .trajectory_writer import get_trajectory_writer
from .variable_manager import VariableManager

# P1-6: tool-name prefixes deferred out of the inline prompt by default
# (schema recoverable via tool_search; the tool itself stays callable by
# name). MCP inbound tools and per-agent capability tools (`bt_*`, see
# capability_tools.py) are high-count low-frequency — a pure per-request
# schema tax. Mirrors tool_pruner.RARE_TOOL_PREFIXES.
_DEFAULT_DEFERRED_PREFIXES = ("mcp_", "bt_")
# Protected work-surface tools are the LAST to defer when over the inline
# cap (same prefix list tool_pruner never proposes for pruning).
_PROTECTED_INLINE_PREFIXES = PROTECTED_TOOL_PREFIXES

if TYPE_CHECKING:
    from server.fusion_mlx_client import FusionMLXClient
    from tools.registry import ToolRegistry

    from .memory_engine import MemoryEngine
    from .persistence import AgentStore
    from .safety import SafetyGateway

from ._runtime_checkpoint import _CheckpointMixin
from ._runtime_dynamic_tools import _DynamicToolsMixin

# Audit 0826 P2-4 god-object split: module-level helpers/constants/logger moved
# to _runtime_helpers, mixin modules import from that leaf module to avoid
# circular deps. Re-exported here for backward compatibility
# (external `from .runtime import _env_flag` still works).
from ._runtime_helpers import (  # noqa: F401
    _MAX_RETRY_CONTEXT_MESSAGES,
    _MAX_TOOL_CALL_CHAIN,
    ConditionEngine,
    _env_flag,
    _max_sub_graph_depth,
    _parallel_branch_concurrency,
    logger,
)
from ._runtime_nodes import _NodeExecutorsMixin
from ._runtime_safety import _SafetyApprovalMixin


class _FunnelAuditAdapter:
    # #479: adapt the harness funnel audit contract (.log(actor, action,
    # resource, details)) onto the repo AuditLogger (log_action). Deny
    # decisions from any funnel gate land in ~/.fusion-agent-studio/audit.db.
    def __init__(self, audit_logger):
        self._audit_logger = audit_logger

    def log(self, actor, action, resource, details=None):
        try:
            self._audit_logger.log_action(
                actor_id=actor,
                action=action,
                resource_type="tool",
                resource_id=resource,
                details=details or {},
                result="deny",
            )
        except Exception as e:
            logger.warning("funnel audit adapter write failed action=%s err=%s", action, e)


class AgentRuntime(_SafetyApprovalMixin, _CheckpointMixin, _DynamicToolsMixin, _NodeExecutorsMixin):
    """Agent runtime engine — state machine driving the agent execution loop.

    Integrates debugger, variables, structured output, prompt templates,
    sub-graph execution, and streaming support.

    Audit 0826 P2-4: method groups split into mixins (_SafetyApprovalMixin/
    _CheckpointMixin/_DynamicToolsMixin/_NodeExecutorsMixin), method bodies moved
    as-is, public interface unchanged.
    """

    def __init__(
        self,
        mlx_client: "FusionMLXClient | None" = None,
        tool_registry: "ToolRegistry | None" = None,
        max_iterations: int = 25,
        debugger: StepDebugger | None = None,
        variables: VariableManager | None = None,
        templates: PromptTemplateManager | None = None,
        sub_graphs: SubGraphRegistry | None = None,
        condition_engine: ConditionEngine | None = None,
        llm_gateway: LLMGateway | None = None,
        safety_gateway: "SafetyGateway | None" = None,
        store: "AgentStore | None" = None,
        auto_checkpoint: bool = False,
        memory_engine: "MemoryEngine | None" = None,
        artifact_manager: Any = None,
        telemetry_engine: Any = None,
        *,
        record_session: bool = True,
    ):
        self.mlx = mlx_client
        self.tools = tool_registry
        self.max_iterations = max_iterations
        self.debugger = debugger
        self.variables = variables or VariableManager()
        self.templates = templates or PromptTemplateManager()
        self.sub_graphs = sub_graphs or SubGraphRegistry()
        self.condition_engine = condition_engine or ConditionEngine()
        self.safety_gateway = safety_gateway
        self.store = store
        self.auto_checkpoint = auto_checkpoint
        self._record_session = record_session
        self.memory_engine = memory_engine
        self.artifact_manager = artifact_manager
        # C13: structured telemetry engine (span/counter/latency). Instruments
        # graph.execute/llm.call/tool.call spans; end_span adds counter+latency.
        self.telemetry_engine = telemetry_engine
        self.compactor = None
        # N1: hook engine wiring point. Backing attr + property below —
        # assigning rt.hooks = HookEngine() propagates to both funnels so
        # late daemon wiring (daemon_server._get_hooks) stays in sync.
        self._hooks_engine = None
        self._tool_call_chain_count = 0
        # Flywheel trace emitter (flywheel step 1): lazy init at teardown,
        # one JSONL record per session under ~/.fusion/flywheel/agent-studio.
        self._trace_emitter = None
        # Audit P3-1: consecutive checkpoint failure count moved to per-exec
        # ctx.checkpoint_fail_count (was a singleton; concurrent executions clobbered
        # each other and misjudged the threshold). See _save_checkpoint.
        self._safety_futures: dict[str, asyncio.Future[bool]] = {}
        # Audit P1-21/R-4: _safety_timeout was hardcoded 60.0; headless/CI with no
        # human approval always stalled the full 60s. Read FUSION_SAFETY_TIMEOUT env
        # (seconds), default 60.
        try:
            self._safety_timeout = float(os.environ.get("FUSION_SAFETY_TIMEOUT", "60"))
        except ValueError:
            self._safety_timeout = 60.0
        # Audit A-1 Tier1: exec_id -> {action_id/plan_id} reverse index. Records the
        # owning exec at future creation; reaps futures left over by that exec when the
        # exec ends/raises (safety net for the exception path that skips pop). Does not
        # clear other execs' futures (concurrency-safe).
        self._exec_future_keys: dict[str, set[str]] = {}
        self.tool_configs: dict[str, dict[str, Any]] = {}
        # C6 plan-as-mode: when True, write tools are gated off (read-only
        # explore phase). Flipped to False by exit_plan_mode tool call or by
        # graph.plan_mode at dispatch entry. _plan_futures blocks planner
        # nodes awaiting approval (mirrors _safety_futures pattern).
        self.plan_mode: bool = False
        self._plan_futures: dict[str, asyncio.Future[bool]] = {}
        # Plan-exit HiTL: exit_plan_mode no longer self-approves. The sentinel
        # handler parks on a future here until an operator resolves it via
        # planner.approve_plan_exit / planner.reject_plan_exit. The LLM saw
        # its own "Plan approved" echoed back before — a model could unlock
        # write tools without any human in the loop. Kill switch:
        # FUSION_PLAN_EXIT_APPROVAL=0 restores the legacy auto-approve.
        self._plan_exit_futures: dict[str, asyncio.Future[bool]] = {}
        self._plan_exit_approval = os.environ.get(
            "FUSION_PLAN_EXIT_APPROVAL", "1"
        ).strip().lower() not in ("0", "false", "no")
        try:
            self._plan_exit_timeout = float(os.environ.get("FUSION_PLAN_EXIT_TIMEOUT", "300"))
        except ValueError:
            self._plan_exit_timeout = 300.0
        # #557/#756 human_input HiTL: queue mechanics run on
        # fusion_harness.HumanGate (persistent JSON queue under studio home,
        # single-winner resolve, lazy expiry). Materialized lazily — see
        # _get_human_gate(); across restart the checkpoint +
        # resume(human_inputs=...) path still takes over.
        self._human_gate: Any = None
        # #770 destructive-call HiTL: fusion_harness.ApprovalGate over the
        # HumanGate queue (classify -> host question -> single-winner
        # resolve -> single-redemption token). Materialized lazily on the
        # first destructive classify so non-destructive runs never create
        # the queue state dir (no-eager-mkdir, #591). Kill switch:
        # FUSION_DESTRUCTIVE_GATE=0 disables the stage entirely.
        self._approval_gate: Any = None
        # N6/#343 ToolSearch: lazy tool schema loading. ON by default (#488):
        # schemas beyond TOOLSEARCH_INLINE_LIMIT are deferred out of the
        # prompt; the LLM finds them via the tool_search tool at need.
        # Opt-out: FUSION_TOOLSEARCH=0/false/no restores full inline schemas.
        self._memory_tools_registered = False
        self._toolsearch_enabled = os.environ.get("FUSION_TOOLSEARCH", "1").strip().lower() not in (
            "0",
            "false",
            "no",
        )
        # P1-5 project context: deterministic always-on instruction loading
        # (CONTEXT.md / CLAUDE.md compat). ON by default; a missing context
        # file costs nothing (zero-output path). Opt-out:
        # FUSION_PROJECT_CONTEXT=0.
        self._project_context_enabled = os.environ.get(
            "FUSION_PROJECT_CONTEXT", "1"
        ).strip().lower() not in (
            "0",
            "false",
            "no",
        )
        # P2-9: prompt-cache hint — LLM calls carry prompt_cache_key=
        # session:<id> (OpenAI-compatible extension field). Off by default:
        # usefulness depends on fusion-gateway honoring it for KV/prefix
        # routing; upstreams that don't know the field ignore it.
        self._prompt_cache_enabled = os.environ.get("FUSION_PROMPT_CACHE", "0").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        # #498: LLM-facing SKILL.md surface — see _register_skill_tools().
        # NOT wired here: subagent/orchestrator pass caller-owned filtered
        # registries whose exact tool sets are asserted (allowlist/denylist
        # isolation); only the top-level LLM surfaces (daemon/api) register.
        self._skills_store = None
        # #284: pluggable post-action assertion fn for tool nodes. Signature:
        #   (ctx, node, tool_result, frame_b64, frame_w, frame_h) -> str
        # Returns "" on pass, an error message on fail. Set via SDK; None = off.
        self.post_action_assertion_fn: Any = None
        # Audit E-16/P0-4: sub-graph recursion depth counter. Uncapped -> a sub-graph
        # cycle (A points to B, B points to A, even if built unintentionally) triggers
        # unbounded recursion and a RecursionError stack overflow crashes the whole
        # runtime process. Top-level execution depth=0, +1 per sub-graph level; over
        # _MAX_SUB_GRAPH_DEPTH (default 8, FUSION_SUB_GRAPH_MAX_DEPTH) blocks with error.
        self._sub_graph_depth: int = 0
        # Read-only tools allowed during plan_mode. Write tools are blocked.
        self._plan_readonly_tools: set[str] = {
            "file_read",
            "file_list",
            "file_grep",
            "file_glob",
            "text_search",
            "text_process",
            "exit_plan_mode",
        }
        # Audit D-5: register_tool/unregister_tool are write operations (registering
        # tools + tool.register_python RPC can exec source), not read-only exploration.
        # Moved out of _plan_readonly_tools; blocked during the plan_mode read-only
        # phase, consistent with other write tools.
        # Issue #149: optional per-node model unload to lower peak memory on
        # multi-model workflow chains. Default OFF to preserve model reuse
        # across consecutive same-model nodes. Env:
        # FUSION_AGENT_UNLOAD_MODEL_AFTER_NODE=1/true/yes enables it.
        self.unload_model_after_node = _env_flag(
            "FUSION_AGENT_UNLOAD_MODEL_AFTER_NODE", default=False
        )
        # Audit P0-3: token_budget dead-wire fix. No execute_graph call site passed
        # token_budget -> the budget never took effect. Instead of sprinkling getattr
        # across 11 call sites, store _default_token_budget on the runtime instance and
        # fall back to it when execute_graph is not given one explicitly.
        # daemon budget.set writes this attribute; sub-runtimes copy the parent value
        # in _execute_sub_graph.
        self._default_token_budget: TokenBudget | None = None

        if llm_gateway:
            self.llm_gateway = llm_gateway
        elif mlx_client:
            gw = LLMGateway()
            gw.set_default_client(mlx_client)
            self.llm_gateway = gw
        else:
            self.llm_gateway = LLMGateway()

        # #478: wire the gateway so compaction-triggered summarize calls run
        # on the gateway LLM (default :11432) instead of degrading to the
        # deterministic extractor. Constructed after lifecycle_bus (below) so
        # the kernel can emit compaction_validated (#131) onto the bus.
        # N0 harness funnels (PRD 1016): single tool/LLM admission paths +
        # append-only lifecycle event source. Built after llm_gateway so the
        # LLMFunnel can carry the compactor; hooks wire late via the
        # AgentRuntime.hooks property (daemon attaches HookEngine post-init).
        from .funnels import LifecycleBus, LLMFunnel
        from .permissions import PermissionEngine

        # Registry may be a mock in tests — tolerate missing annotation API.
        def _ro_names() -> set:
            if self.tools is None:
                return set()
            fn = getattr(self.tools, "readonly_tool_names", None)
            return set(fn()) if callable(fn) else set()

        self.lifecycle_bus = LifecycleBus(
            jsonl_dir=(os.environ.get("FUSION_LIFECYCLE_JSONL_DIR") or None)
            if record_session
            else None
        )
        # #478 + #775: compactor carries the lifecycle bus so kernel-side
        # events (compaction_validated, #131) reach observers; set_compactor
        # routes compaction summarize calls through the gateway LLM.
        # Issue #831: the evolution-kept summary prompt arrives via
        # build_compaction_config() in kernel_wiring (single config source);
        # wire_kernel_surfaces swaps it in after construction.
        self.compactor = Compactor(
            memory_engine=self.memory_engine,
            llm_gateway=self.llm_gateway,
            lifecycle_bus=self.lifecycle_bus,
        )
        if hasattr(self.llm_gateway, "set_compactor"):
            self.llm_gateway.set_compactor(self.compactor)
        self.permission_engine = PermissionEngine(
            readonly_tools=_ro_names(),
            plan_readonly_tools=set(self._plan_readonly_tools),
        )
        # readonly set may grow (dynamic/plugin tools) — funnel re-reads via
        # callable so late registrations are honored.
        _ro = _ro_names()
        # #482: wrap with PersonaScopedFunnel — when ctx.persona_declarations has
        # content, pass through the persona gate first (structured rules deny /
        # memory_scope rewrite / skills); otherwise behaves like the bare ToolFunnel.
        # Single choke point covering all 6 admit call sites.
        # #5 AC4 (fusion-harness): PipelineScopedFunnel — every admit runs the
        # kernel ToolPipeline (five-stage segmented admission); the funnel
        # chain (hooks -> permission -> safety -> budget) is the pipeline's
        # policy stage, interactive approval resolves inside stage 3.
        self.tool_funnel = PipelineScopedFunnel(
            runtime=self,
            hooks=self._hooks_engine,
            permissions=self.permission_engine,
            lifecycle_bus=self.lifecycle_bus,
            readonly_tools=lambda: _ro_names() | set(_ro),
            safety_gateway=self.safety_gateway,
        )
        self.llm_funnel = LLMFunnel(
            hooks=self._hooks_engine,
            lifecycle_bus=self.lifecycle_bus,
            compactor=self.compactor,
            telemetry_engine=self.telemetry_engine,
        )
        # #799: tool-usage telemetry ledger (evidence layer for pruning
        # proposals). Fails soft — a broken ledger never affects admission.
        self.tool_usage_ledger = None
        try:
            from .paths import studio_home
            from .tool_pruner import ToolUsageLedger

            self.tool_usage_ledger = ToolUsageLedger(str(studio_home() / "tool_usage_ledger.json"))
            logger.info("tool usage ledger wired: %s", self.tool_usage_ledger.path)
        except Exception as e:
            logger.warning("tool usage ledger unavailable: %s", e)
        # P1-6 step 2: turn the pruner's telemetry into action — tools unused
        # for N consecutive sessions (pruner proposals, same thresholds) are
        # deferred out of the inline prompt (recoverable via tool_search).
        # Default OFF (the ledger needs a few sessions of data before
        # proposals mean anything): FUSION_TOOL_AUTO_DEFER=1 to enable.
        self._tool_auto_defer = os.environ.get("FUSION_TOOL_AUTO_DEFER", "0").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        self._auto_defer_cache: tuple[float, frozenset] | None = None
        # PRD N4: subagent protocol. #487: subagent_spawn is ON by default
        # (opt-out FUSION_SUBAGENT_TOOLS=0/false/no) — delegation must be
        # visible to the model without an undocumented env var. Registration
        # happens on the top-level LLM surfaces only (see
        # _register_subagent_tools); runner/registry stay lazy so bare
        # runtimes and subagent registries keep exact tool-set isolation.
        self.subagent_runner = None
        self.subagent_registry = None
        # #707: kernel TeamRuntime instances keyed by team name (teams.*
        # dispatcher + lead tools share this registry).
        self.teams_registry = {}
        self._subagent_tools_enabled = os.environ.get(
            "FUSION_SUBAGENT_TOOLS", "1"
        ).strip().lower() not in ("0", "false", "no")
        logger.info(
            "harness funnels wired: tool_funnel=%s llm_funnel=%s permissions=%d rules",
            "on",
            "on",
            self.permission_engine.rules_count(),
        )

        # #675: fuse the harness kernel surfaces (token counter, sandbox
        # policy, skill registry + derived permissions, checkpoint mirror,
        # orchestrator) — each env-gated, fail-open, logged on wire.
        from .kernel_wiring import wire_kernel_surfaces

        self.kernel = wire_kernel_surfaces(self)

        logger.info(
            "AgentRuntime init, mlx_client=%s, llm_gateway=%s",
            "provided" if mlx_client else "none",
            "provided" if llm_gateway else ("auto-from-mlx" if mlx_client else "empty"),
        )

    # #454: `tool_registry` alias over the `tools` backing attr — dispatchers
    # (mcp.py/plugin.py) historically read/wrote runtime.tool_registry while
    # __init__ stores the kwarg as self.tools; the mismatch made the first
    # mcp.register_server/plugin RPC raise AttributeError.
    @property
    def tool_registry(self):
        return self.tools

    @tool_registry.setter
    def tool_registry(self, value):
        self.tools = value

    # N1: late hook-engine wiring — daemon sets rt.hooks = HookEngine() after
    # construction; the property keeps both funnels pointing at the same
    # engine so funnel admission and hooks.* RPCs share one registry.
    @property
    def hooks(self):
        return self._hooks_engine

    @hooks.setter
    def hooks(self, value):
        self._hooks_engine = value
        tool_funnel = getattr(self, "tool_funnel", None)
        if tool_funnel is not None:
            tool_funnel.hooks = value
        llm_funnel = getattr(self, "llm_funnel", None)
        if llm_funnel is not None:
            llm_funnel.hooks = value

    def set_audit_logger(self, audit_logger) -> None:
        # #479: wire the funnel deny path onto AuditLogger. Every funnel
        # deny (permission/safety/hook/budget gate) becomes an audit row.
        adapter = _FunnelAuditAdapter(audit_logger)
        self.tool_funnel.audit_logger = adapter
        logger.info("funnel audit logger wired")

    def set_tool_configs(self, definition: Any) -> None:
        # Declarative tool config injection (#125): build a tool_name -> config dict map
        # from AgentDefinition.tools[].config, merged as default args at execution time.
        self.tool_configs = self.build_tool_configs(definition)
        logger.info("set_tool_configs: %d tools with config", len(self.tool_configs))

    @staticmethod
    def build_tool_configs(definition: Any) -> dict[str, dict[str, Any]]:
        # Audit P0-1/P1-1: extract config building into a static method so daemon per-exec
        # injection targets ctx instead of writing the singleton rt.tool_configs
        # (concurrent agent X config would overwrite Y).
        configs: dict[str, dict[str, Any]] = {}
        tools = getattr(definition, "tools", None) or []
        for tc in tools:
            name = getattr(tc, "name", "") or ""
            cfg = getattr(tc, "config", None) or {}
            if name and isinstance(cfg, dict) and cfg:
                configs[name] = cfg
        return configs

    def _merge_tool_config_defaults(
        self, tool_name: str, args: dict, ctx: AgentContext | None = None
    ) -> dict:
        # Merge tool.config declared in the manifest as default args; explicit caller
        # args win.
        # Audit P0-1/P1-1: prefer per-exec ctx.tool_configs (isolated), fall back to
        # the singleton when absent.
        cfg = None
        if ctx is not None:
            per_exec = getattr(ctx, "tool_configs", None)
            if per_exec:
                cfg = per_exec.get(tool_name)
        if cfg is None:
            cfg = self.tool_configs.get(tool_name)
        if not cfg:
            return args
        merged = dict(cfg)
        if isinstance(args, dict):
            merged.update(args)
        logger.debug(
            "tool %s config defaults merged: %d keys, overrides=%d",
            tool_name,
            len(cfg),
            len(args) if isinstance(args, dict) else 0,
        )
        return merged

    async def execute_graph(
        self,
        graph: AgentGraph,
        initial_input: str = "",
        context: AgentContext | None = None,
        token_budget: TokenBudget | None = None,
        max_iterations: int | None = None,
        run_budget: "RunBudget | dict | None" = None,
    ) -> AsyncIterator[AgentEvent]:
        # Audit P1-18: max_iterations call-site override (per-agent). None = runtime default.
        async for event in self._run_with_trajectory(
            graph,
            initial_input,
            context,
            token_budget,
            stream=False,
            max_iterations=max_iterations,
            run_budget=run_budget,
        ):
            yield event

    def _make_session_event_log(self, ctx: AgentContext, graph: AgentGraph):
        # #4 AC4 (fusion-harness): durable append-only session event log.
        # One JSONL per session under ~/.fusion-agent-studio/session-events
        # (override: FUSION_SESSION_EVENT_LOG_DIR; disable:
        # FUSION_SESSION_EVENT_LOG=off). Never breaks the run on failure.
        from fusion_harness import SessionEventLog

        if os.environ.get("FUSION_SESSION_EVENT_LOG", "").strip().lower() in (
            "0",
            "off",
            "false",
            "no",
        ):
            return None
        from .paths import studio_home

        log_dir = os.environ.get("FUSION_SESSION_EVENT_LOG_DIR") or str(
            studio_home() / "session-events"
        )
        try:
            log = SessionEventLog(ctx.session_id, log_dir=log_dir)
            log.append(
                "session_start",
                {
                    "graph": getattr(graph, "name", ""),
                    "graph_id": getattr(ctx, "graph_id", ""),
                    "agent_id": getattr(ctx, "agent_id", ""),
                },
            )
            logger.info("session event log started session=%s dir=%s", ctx.session_id, log_dir)
            return log
        except Exception as e:
            logger.warning("session event log init failed session=%s err=%s", ctx.session_id, e)
            return None

    def _session_log(self, ctx, event_type: str, payload: dict | None = None) -> None:
        # #4: single append helper for node/tool paths; failures are logged
        # and never break the graph run.
        log = getattr(ctx, "session_event_log", None)
        if log is None:
            return
        try:
            log.append(event_type, payload or {})
        except Exception as e:
            logger.warning("session event log append failed type=%s err=%s", event_type, e)

    async def execute_graph_stream(
        self,
        graph: AgentGraph,
        initial_input: str = "",
        context: AgentContext | None = None,
        token_budget: TokenBudget | None = None,
        max_iterations: int | None = None,
        show_thinking: bool | None = None,
        run_budget: "RunBudget | dict | None" = None,
    ) -> AsyncIterator[AgentEvent]:
        async for event in self._run_with_trajectory(
            graph,
            initial_input,
            context,
            token_budget,
            stream=True,
            max_iterations=max_iterations,
            show_thinking=show_thinking,
            run_budget=run_budget,
        ):
            yield event

    async def _fire_observability_hook(self, event: str, payload: dict, ctx=None) -> None:
        # Flywheel signal capture (flywheel step 1): TOOL_DENY counts feed the
        # per-session provenance block the trace emitter reads at teardown.
        if ctx is not None and event == "TOOL_DENY":
            try:
                md = ctx.metadata
                md["flywheel_denied_count"] = int(md.get("flywheel_denied_count", 0)) + 1
            except Exception as e:
                logger.warning("flywheel deny-count failed: %s", e)
        if self.hooks is None:
            return
        try:
            await self.hooks.fire(event, payload)
        except Exception as e:
            logger.warning("observability hook error event=%s err=%s", event, e)

    def _resolve_persona_declarations(self, ctx: AgentContext) -> None:
        # #482: resolve persona declarations per-exec. Fail open on error (the
        # declaration layer can only tighten, never widen the attack surface; a parse
        # error must not break execution).
        try:
            agent_id = getattr(ctx, "agent_id", "") or ctx.metadata.get("agent_id", "")
            if not agent_id:
                return
            from .persona import resolve_persona

            result = resolve_persona(
                agent_id=agent_id,
                tenant_id=ctx.metadata.get("tenant_id", ""),
                team_id=ctx.metadata.get("team_id", ""),
            )
            declarations = result.get("declarations") or {}
            if any(declarations.get(k) for k in ("rules", "memory_scope", "skills")):
                ctx.persona_declarations = declarations
                logger.info(
                    "persona declarations resolved agent=%s layers=%s",
                    agent_id,
                    result.get("layers_applied", []),
                )
        except Exception as e:
            logger.warning("persona declaration resolve failed: %s", e)

    async def _run_with_trajectory(
        self,
        graph: AgentGraph,
        initial_input: str = "",
        context: AgentContext | None = None,
        token_budget: TokenBudget | None = None,
        stream: bool = False,
        max_iterations: int | None = None,
        show_thinking: bool | None = None,
        run_budget: "RunBudget | dict | None" = None,
    ) -> AsyncIterator[AgentEvent]:
        # Audit P0-3: fall back to the runtime instance default budget when the call site
        # does not pass token_budget. Single-point dead-wire fix covering all call sites
        # (daemon/api/orchestrator/sub-graph).
        if token_budget is None:
            token_budget = self._default_token_budget
        # N8: funnels share the effective budget (tool + LLM admission gates).
        if token_budget is not None:
            self.tool_funnel.set_budget_ref(token_budget)
            self.llm_funnel.set_budget_ref(token_budget)
        # E1: session-level run budget (tokens/cost/wall) — first-class run
        # object. Tracker anchors wall-clock at run start; enforcement point
        # is the post-llm-node check below (mirrors TokenBudget stop path).
        _rb = (
            run_budget
            if isinstance(run_budget, RunBudget)
            else RunBudget.from_dict(run_budget if isinstance(run_budget, dict) else None)
        )
        run_tracker = RunBudgetTracker(_rb) if _rb.active() else None
        ctx = context or AgentContext()
        # E1: tracker rides the ctx (not a signature kwarg on
        # _execute_graph_inner) so internal monkeypatch seams in tests and
        # sub-graph callers keep their signatures.
        ctx.run_tracker = run_tracker
        if run_tracker is not None:
            logger.info(
                "run budget armed graph=%s %s",
                graph.name,
                _rb.to_dict(),
            )
        # N8 #391: expose graph identity so funnel metering can charge the
        # graph-level budget cap. Explicit caller graph_id wins.
        if not getattr(ctx, "graph_id", ""):
            ctx.graph_id = getattr(graph, "id", "") or ""
        # #482: resolve persona declarations centrally (per-ctx, audit A-1 pattern) —
        # execute_graph / execute_graph_stream / daemon / api all route here. Single point.
        self._resolve_persona_declarations(ctx)
        # #4 AC4 (fusion-harness): durable append-only session event log —
        # one JSONL per session, replayable after crash/restart. Lives on
        # ctx so every node/tool path appends through the same instance.
        ctx.session_event_log = self._make_session_event_log(ctx, graph) if self._record_session else None
        # N9 #348: thinking channel visibility — run-level override seeds
        # ctx vars; nodes may still opt out via tool_params.thinking=false.
        if show_thinking is not None:
            self._seed_ctx_variables(ctx)
            ctx.variables.set("show_thinking", bool(show_thinking))
        self._ensure_memory_tools()
        writer = get_trajectory_writer() if self._record_session else None
        trace_id = ""
        if writer is not None:
            trace_id = writer.start(
                session_id=ctx.session_id,
                graph_id=getattr(graph, "graph_id", ""),
                graph_name=graph.name,
                agent_id=getattr(ctx, "agent_id", ""),
                max_iterations=self.max_iterations,
            )
        logger.debug(
            "trajectory trace=%s session=%s graph=%s stream=%s",
            trace_id,
            ctx.session_id,
            graph.name,
            stream,
        )
        # C13: structured telemetry — graph.execute span. trace_id reused
        # for trajectory correlation.
        tele_span = None
        if self.telemetry_engine is not None:
            try:
                tele_span = self.telemetry_engine.start_span(
                    "graph.execute",
                    trace_id=trace_id,
                    attributes={"graph_name": graph.name, "stream": stream},
                )
            except Exception as e:
                logger.warning("telemetry start_span graph.execute failed: %s", e)
        status = "completed"
        # #479: GRAPH_BEFORE — organic fire point at graph execution entry.
        await self._fire_observability_hook(
            "GRAPH_BEFORE",
            {
                "graph_id": getattr(graph, "id", ""),
                "graph_name": graph.name,
                "session_id": ctx.session_id,
            },
        )
        # N14 #353: resident reviewer — verify node with resident:true upgrades
        # to a standing reviewer on the event stream (deterministic checks).
        resident = None
        runtime_review = None
        try:
            from .resident_reviewer import (
                build_resident_reviewer,
                build_runtime_reviewer,
                graph_has_resident_verify,
                runtime_review_enabled,
            )

            if graph_has_resident_verify(graph):
                resident = build_resident_reviewer(graph)
                logger.info("resident reviewer attached graph=%s", graph.name)
            # N10 #349: runtime-level standing review when no resident verify
            # node exists (resident mode is the stronger node-level variant).
            if resident is None and runtime_review_enabled():
                runtime_review = build_runtime_reviewer(graph)
                logger.info("runtime reviewer attached graph=%s", graph.name)
        except ImportError as e:
            logger.warning("resident reviewer unavailable: %s", e)
        try:
            last_event_id = ""
            async for event in self._execute_graph_inner(
                graph,
                initial_input,
                ctx,
                token_budget,
                stream=stream,
                max_iterations=max_iterations,
            ):
                # #497: event tree — stamp event_id/parent_id chain so every
                # run carries a linked event history (fork lands on it). Flat
                # consumers ignore the extra fields.
                if not event.event_id:
                    event.event_id = f"evt-{uuid.uuid4().hex[:12]}"
                if not event.parent_id:
                    event.parent_id = last_event_id
                last_event_id = event.event_id
                if writer is not None:
                    writer.record_event(ctx.session_id, event.to_dict())
                if resident is not None:
                    for finding in resident.observe(event):
                        yield AgentEvent(
                            type=AgentEventType.VERIFY,
                            content=f"[resident] {finding.kind}: {finding.detail}",
                            name="resident_reviewer",
                            node_id=finding.node_id,
                            metadata={"resident": True, **finding.to_dict()},
                        )
                if runtime_review is not None:
                    for finding in runtime_review.observe(event):
                        yield AgentEvent(
                            type=AgentEventType.VERIFY,
                            content=f"[runtime] {finding.kind}: {finding.detail}",
                            name="runtime_reviewer",
                            node_id=finding.node_id,
                            metadata={"level": "runtime", **finding.to_dict()},
                        )
                if event.type == AgentEventType.ERROR:
                    status = "error"
                    await self._fire_observability_hook(
                        "ERROR",
                        {"node": event.node_id, "content": event.content},
                    )
                elif event.type == AgentEventType.CHECKPOINT:
                    await self._fire_observability_hook(
                        "CHECKPOINT",
                        {"node": event.node_id, "content": event.content},
                    )
                if writer is not None and event.type == AgentEventType.START:
                    writer.record_iteration(ctx.session_id, getattr(ctx, "iteration_count", 0))
                yield event
        except asyncio.CancelledError:
            # #477: hard cancel (graph.cancel bg_task.cancel / supervisor stop).
            # Mark the context so evidence/checkpoint serialization carries the
            # reason; daemon cancel path surfaces it in run_end + task writeback.
            ctx.stop_reason = "cancelled"
            ctx.finished_at = time.time()
            logger.info("graph cancelled: %s session=%s", graph.name, ctx.session_id)
            raise
        except Exception:
            status = "error"
            raise
        finally:
            # #479: GRAPH_AFTER — organic fire point covering success, error
            # and exception paths (finally). status carries the outcome.
            await self._fire_observability_hook(
                "GRAPH_AFTER",
                {
                    "graph_id": getattr(graph, "id", ""),
                    "graph_name": graph.name,
                    "session_id": ctx.session_id,
                    "status": status,
                },
            )
            # N11 #350: session duration feeds SLO baselines.
            if self.telemetry_engine is not None and getattr(ctx, "started_at", 0):
                try:
                    self.telemetry_engine.record_slo("session", time.time() - ctx.started_at)
                except Exception as e:
                    logger.warning("session SLO record failed: %s", e)
            if resident is not None:
                try:
                    summary = resident.summary()
                    if ctx.variables is not None:
                        ctx.variables.set("review_findings", summary["findings"])
                        ctx.variables.set("review_counts", summary["counts"])
                    logger.info(
                        "resident review complete graph=%s findings=%s",
                        graph.name,
                        summary["counts"],
                    )
                except Exception as e:
                    logger.warning("resident review summary failed: %s", e)
            if runtime_review is not None:
                try:
                    summary = runtime_review.summary()
                    if ctx.variables is not None:
                        ctx.variables.set("runtime_review_findings", summary["findings"])
                        ctx.variables.set("runtime_review_counts", summary["counts"])
                    logger.info(
                        "runtime review complete graph=%s findings=%s",
                        graph.name,
                        summary["counts"],
                    )
                except Exception as e:
                    logger.warning("runtime review summary failed: %s", e)
            try:
                # Audit P1-9/P0-1: use ctx uniformly (context or AgentContext()),
                # no longer context or ctx. Passing context to inner made the
                # trajectory-ctx and execution-ctx two separate objects (both created
                # when context=None); reaper/telemetry used one while execution used
                # the other, splitting state. Now unified.
                ctx_ref = ctx
                # Audit A-1 Tier1: clear this exec's leftover futures (exception-path safety net).
                try:
                    self._reap_exec_futures(ctx_ref.session_id)
                except Exception as e:
                    logger.warning("A-1 reap_exec_futures failed: %s", e)
                if writer is not None:
                    writer.record_messages(
                        ctx_ref.session_id,
                        [m if isinstance(m, dict) else dict(m) for m in ctx_ref.messages],
                    )
                    usage = ctx_ref.token_usage() if hasattr(ctx_ref, "token_usage") else {}
                    if usage:
                        writer.record_token_usage(ctx_ref.session_id, usage)
                    # #697: persist hit provenance so eval replay reproduces attribution.
                    if hp := getattr(ctx_ref, "hit_provenance", None):
                        writer.record_hit_provenance(ctx_ref.session_id, hp)
                # Flywheel trace export (flywheel step 1): one JSONL record per
                # session, routed by provenance taint. Taint is coarse for now:
                # any exfil-capable tool ran in the session quarantines the
                # trace (fail-closed — better over-isolate than train on
                # tainted data). Opt-out: FUSION_FLYWHEEL_TRACE=off.
                if writer is not None and os.environ.get("FUSION_FLYWHEEL_TRACE", "1").strip().lower() not in (
                    "0",
                    "off",
                    "false",
                ):
                    try:
                        from fusion_harness.provenance import EXFIL_CAPABLE

                        if self._trace_emitter is None:
                            # Kernel API is version-gated: the pin is
                            # >=0.35,<0.42 and TraceEmitter landed later, so a
                            # missing symbol degrades to no-op (logged once).
                            from fusion_harness import TraceEmitter

                            self._trace_emitter = TraceEmitter(
                                root_dir=os.environ.get(
                                    "FUSION_FLYWHEEL_DIR",
                                    "~/.fusion/flywheel/agent-studio",
                                )
                            )
                        snap = writer.snapshot(ctx_ref.session_id)
                        if snap is not None:
                            # Tool names from both the LLM tool-call loop
                            # (record.tool_calls) and direct tool nodes
                            # (tool_result / tool_call events).
                            tool_names = {tc.get("name", "") for tc in snap.tool_calls}
                            tool_names |= {
                                ev.get("name", "")
                                for ev in snap.events
                                if ev.get("type") in ("tool_result", "tool_call", "tool_call_start")
                            }
                            self._trace_emitter.emit(
                                {
                                    "session_id": ctx_ref.session_id,
                                    "trace_id": snap.trace_id,
                                    "graph_name": graph.name,
                                    "status": status,
                                    "stop_reason": getattr(ctx_ref, "stop_reason", ""),
                                    "started_at": snap.started_at,
                                    "iterations": snap.iteration_count,
                                    "tool_calls": snap.tool_calls,
                                    "tool_names": sorted(n for n in tool_names if n),
                                    "node_transitions": snap.node_transitions,
                                    "token_usage": snap.token_usage,
                                    "error": snap.error,
                                    "provenance": {
                                        "has_tainted_input": bool(tool_names & set(EXFIL_CAPABLE)),
                                        "permission_denied_count": int(
                                            ctx_ref.metadata.get("flywheel_denied_count", 0)
                                        ),
                                    },
                                }
                            )
                    except Exception as e:
                        logger.warning("flywheel trace emit failed: %s", e)
                if writer is not None:
                    writer.flush(ctx_ref.session_id, status=status)
            except (OSError, ValueError, TypeError) as e:
                logger.warning("trajectory flush failed: %s", e)
            # #4: durable session log — session boundary + fsync-close.
            # Outside the trajectory try so a flush failure still closes it.
            _session_log = getattr(ctx_ref, "session_event_log", None)
            if _session_log is not None:
                try:
                    _session_log.append("session_end", {"status": status})
                    _session_log.close()
                except Exception as e:
                    logger.warning("session event log close failed: %s", e)
            if tele_span is not None and self.telemetry_engine is not None:
                try:
                    self.telemetry_engine.end_span(tele_span.span_id, status=status)
                except Exception as e:
                    logger.warning("telemetry end_span graph.execute failed: %s", e)

    async def _execute_graph_inner(
        self,
        graph: AgentGraph,
        initial_input: str = "",
        context: AgentContext | None = None,
        token_budget: TokenBudget | None = None,
        stream: bool = False,
        max_iterations: int | None = None,
    ) -> AsyncIterator[AgentEvent]:
        ctx = context or AgentContext()
        ctx.started_at = time.time()
        # Audit P1-18: per-agent max_iterations override. None/0 uses the runtime default.
        ctx.max_iterations = max_iterations if max_iterations else self.max_iterations
        # Audit A-1: per-exec state moved to ctx, no reset on the singleton instance.
        # _tool_call_chain_count per-exec -> ctx (see Tier 2).
        ctx.tool_call_chain_count = 0
        # Audit A-1 Tier1: cross-RPC future registry keyed by globally-unique
        # action_id/plan_id, inherently concurrency-safe. The original .clear() would
        # wipe exec A's in-flight approval futures (exec B's start killed A's pending
        # ones). Removed clear; futures pop themselves (resolve/timeout/complete). An
        # exec-level reaper guards leftovers from the exception path
        # (see _register_exec_future/_reap_exec_futures).
        exec_id = ctx.session_id
        self._exec_future_keys.setdefault(exec_id, set())
        # C6: honor graph-level plan_mode flag at dispatch entry.
        # Audit A-1 Tier2: plan_mode per-exec -> ctx, not written to the singleton.
        # graph.plan_mode True -> force read-only (sub-graphs cannot escape it). False
        # and context provided by the caller (sub-runtime/parallel branch) -> inherit
        # the caller's ctx.plan_mode (child branches read-only while the parent is).
        # False and no context (top-level exec) -> default False.
        if getattr(graph, "plan_mode", False):
            ctx.plan_mode = True
            logger.info("Graph %s entered plan_mode (read-only explore)", graph.id)
        elif context is None:
            ctx.plan_mode = False
        # #499: graph-level confirmation policy per-exec -> ctx.metadata,
        # mirroring plan_mode (A-1 Tier2: never on the singleton). The policy
        # layer in _await_safety_approval reads it via policy_from_ctx().
        _cp = getattr(graph, "confirmation_policy", None)
        if _cp:
            ctx.metadata["confirmation_policy"] = _cp
            logger.info("Graph %s confirmation policy active: %s", graph.id, _cp)
        # Audit A-1/A-2 Tier3: variables per-exec. When ctx.variables is empty,
        # snapshot-copy from the runtime seed (self.variables) — isolated, not shared;
        # concurrent/sub runs never pollute each other. The sub runtime passes sub_vars
        # into its ctor (self.variables=sub_vars), sub dispatch copies into sub_ctx;
        # parent self.variables is never written.
        self._seed_ctx_variables(ctx)

        # #240: thread trigger_id from variables into run logs (cross-process via fusion-event).
        _trig_id = ctx.variables.get("trigger_id") if ctx.variables else ""
        if _trig_id:
            logger.info("execute_graph %s trigger_id=%s", graph.id, _trig_id)

        errors = graph.validate()
        if errors:
            ctx.error = "; ".join(errors)
            yield AgentEvent(type=AgentEventType.ERROR, content=ctx.error)
            return

        yield AgentEvent(type=AgentEventType.START, content=f"Starting: {graph.name}")

        # Issue #175: lifecycle hook — session start.
        await self._fire_tool_hooks(
            "SESSION_START",
            "",
            {"graph_id": graph.id, "graph_name": graph.name},
        )

        initial_input = ctx.variables.interpolate(initial_input)

        # Issue #175: lifecycle hook — user prompt submitted.
        await self._fire_tool_hooks(
            "USER_PROMPT_SUBMIT",
            "",
            {"input": initial_input, "graph_id": graph.id},
        )

        # P1-5 project context: deterministic always-on instructions
        # (CONTEXT.md / .claude/CLAUDE.md compat). Injected BEFORE the
        # similarity-based memory recall so fixed conventions precede
        # recalled fragments. Opt-out: FUSION_PROJECT_CONTEXT=0.
        if self._project_context_enabled:
            try:
                from .project_context import load_project_context

                proj_ctx = load_project_context()
            except Exception as e:
                logger.warning("project context load failed: %s", e)
                proj_ctx = ""
            if proj_ctx:
                ctx.add_message("system", f"[Project context]:\n{proj_ctx}")
                hp = ctx.hit_provenance.setdefault("context_hits", [])
                hp.append({"chars": len(proj_ctx), "at": round(time.time(), 3)})
                logger.info("project context injected (%d chars)", len(proj_ctx))

        if self.memory_engine and initial_input:
            # N15/#354: recall injection token budget hard cap — memory must
            # not crowd out working context.
            inject_cap = self._memory_inject_tokens()
            mem_ctx = await asyncio.to_thread(self.memory_engine.recall_relevant, initial_input, 5)
            if mem_ctx:
                if len(mem_ctx) > inject_cap:
                    mem_ctx = mem_ctx[:inject_cap]
                    logger.info("memory injection truncated to %d chars (budget)", inject_cap)
                ctx.add_message("system", f"[Relevant memory]: {mem_ctx}")
                # #697: hit provenance — memory asset fired for this input.
                hp = ctx.hit_provenance.setdefault("memory_hits", [])
                hp.append(
                    {
                        "query": initial_input[:120],
                        "chars": len(mem_ctx),
                        "at": round(time.time(), 3),
                    }
                )
                logger.info("Auto-loaded memory for input")

        # System instructions precede the triggering user message in both the
        # conversation snapshot and every LLM request. This preserves fork
        # history and keeps the stable project head ahead of volatile memory.
        ctx.add_message("user", initial_input)

        start_node = graph.get_node(graph.start_node_id)
        system_prompt = ""
        if start_node:
            system_prompt = start_node.system_prompt
            if system_prompt:
                system_prompt = ctx.variables.interpolate(system_prompt)

        has_llm_nodes = any(n.type == "llm" for n in graph.nodes.values())
        model = graph.find_llm_model()
        if has_llm_nodes and not model:
            ctx.error = "No LLM model configured in graph"
            yield AgentEvent(type=AgentEventType.ERROR, content=ctx.error)
            return

        tools_schema = self.tools.to_openai_schemas(role=getattr(ctx, "role", "all"))
        if any(n.allow_dynamic_tools for n in graph.nodes.values()):
            tools_schema.extend(self._dynamic_tool_schemas())
        # N6/#343: defer schemas past the inline limit — tool stays callable
        # by name (registry resolves), schema discoverable via tool_search.
        # P1-6: category-based deferral first — high-count low-frequency
        # categories (MCP inbound, per-agent capability tools `bt_*`) are a
        # pure per-request schema tax (tool_pruner's own motivation note);
        # they defer by default instead of by list position. Work-surface
        # tools (PROTECTED_TOOL_PREFIXES, same list tool_pruner protects from
        # pruning) are the last to defer. Opt-out of the whole mechanism:
        # FUSION_TOOLSEARCH=0.
        if self._toolsearch_enabled and tools_schema:
            inline_cap = int(os.environ.get("TOOLSEARCH_INLINE_LIMIT", "25"))
            # MCP inbound tools register under the remote server's raw name —
            # identify them by instance marker, not just the mcp_ prefix.
            deferred_names = self.tools.deferred_category_tool_names()
            if self._tool_auto_defer:
                deferred_names = deferred_names | self._auto_deferred_names()

            def _is_deferred(name: str) -> bool:
                return name in deferred_names or name.startswith(_DEFAULT_DEFERRED_PREFIXES)

            always_deferred = [s for s in tools_schema if _is_deferred(s["function"]["name"])]
            keep = [s for s in tools_schema if not _is_deferred(s["function"]["name"])]
            overflow = max(0, len(keep) - inline_cap)
            if overflow:
                protected_last = sorted(
                    keep,
                    key=lambda s: s.get("function", {}).get("name", "").startswith(
                        _PROTECTED_INLINE_PREFIXES
                    ),
                    # stable sort: protected tools sink to the tail
                )
                deferred_batch = protected_last[:overflow]
                keep = protected_last[overflow:]
                always_deferred = deferred_batch + always_deferred
            if always_deferred:
                deferred_names = [s["function"]["name"] for s in always_deferred]
                tools_schema = keep
                logger.info(
                    "ToolSearch deferral: %d schemas deferred (inline %d, cap %d): %s",
                    len(deferred_names),
                    len(tools_schema),
                    inline_cap,
                    ",".join(deferred_names[:8]) + ("…" if len(deferred_names) > 8 else ""),
                )

        current_node_id = graph.start_node_id
        if ctx.metadata.pop("resume_from_checkpoint", False):
            current_node_id = ctx.current_node_id or graph.start_node_id
            logger.info("graph execution resumes at saved node=%s", current_node_id)
        ctx.current_node_id = current_node_id

        while current_node_id and not ctx.is_max_iterations_reached():
            node = graph.get_node(current_node_id)
            if not node:
                ctx.error = f"Node '{current_node_id}' not found"
                yield AgentEvent(type=AgentEventType.ERROR, content=ctx.error)
                return

            ctx.iteration_count += 1
            ctx.current_node_id = current_node_id
            if node.type in {"tool", "llm"}:
                visits = ctx.metadata.setdefault("tool_node_visits", {})
                previous_visit = ctx.metadata.get("resume_tool_visit", {}).get(node.label)
                visits[node.label] = (
                    previous_visit
                    if previous_visit is not None
                    else ctx.iteration_count
                )
                ctx.metadata.pop("resume_tool_visit", None)
                logger.info("tool visit bound node=%s visit=%s", node.label, visits[node.label])

            if self.debugger:
                await self.debugger.check_pause(current_node_id, ctx.variables.to_dict())

            # #479: NODE_BEFORE — organic fire point per node visit.
            await self._fire_observability_hook(
                "NODE_BEFORE",
                {
                    "node_id": current_node_id,
                    "node_type": node.type,
                    "iteration": ctx.iteration_count,
                },
            )
            try:
                if node.type == "start":
                    # #556: FlowState declared at the start node
                    # (tool_params.flow_state) — seed declared keys from a
                    # JSON-object input so downstream nodes can read them.
                    _flow_keys = (node.tool_params or {}).get("flow_state") or []
                    if _flow_keys and initial_input:
                        try:
                            _seed = (
                                json.loads(initial_input)
                                if isinstance(initial_input, str)
                                else initial_input
                            )
                            if isinstance(_seed, dict):
                                for _k in _flow_keys:
                                    if _k in _seed:
                                        ctx.variables.set(_k, _seed[_k])
                                logger.info(
                                    "flow_state seeded keys=%s graph=%s",
                                    _flow_keys,
                                    graph.id,
                                )
                        except (ValueError, TypeError):
                            pass
                    next_id = graph.get_next_node(current_node_id)
                    current_node_id = next_id or ""
                    continue

                elif node.type == "llm":
                    async for event in self._execute_llm_node(
                        ctx, node, graph, model, tools_schema, system_prompt, stream=stream
                    ):
                        yield event
                        if event.type == AgentEventType.ERROR:
                            return

                    if self.auto_checkpoint:
                        await self._save_checkpoint(ctx, graph)

                    # E1: run-level budget check after each llm node — stop
                    # reason budget_reached, parkable via usage_limit frame
                    # in the managed-run pump.
                    if getattr(ctx, "run_tracker", None) is not None:
                        rb_status = ctx.run_tracker.check(ctx.token_usage(), model=model)
                        if rb_status.exceeded:
                            logger.warning(
                                "Run budget exceeded graph=%s dims=%s %s",
                                graph.name,
                                ",".join(rb_status.dims),
                                rb_status.to_dict(),
                            )
                            yield AgentEvent(
                                type=AgentEventType.BUDGET_REACHED,
                                content=("Run budget exceeded: " + ", ".join(rb_status.dims)),
                                metadata=rb_status.to_dict(),
                            )
                            ctx.stop_reason = "budget_reached"
                            ctx.finished_at = time.time()
                            return

                    if token_budget:
                        # Issue #878: recording stays in LLMFunnel.post_llm
                        # only (per-call, compaction-immune). The cumulative
                        # delta here recorded every call a SECOND time —
                        # metered spend was 2x real billable spend on every
                        # budgeted run. This gate keeps prune + stop checks.
                        # Proactive context pruning at 70% budget
                        if (
                            token_budget.max_tokens > 0
                            and token_budget.spent_tokens >= int(token_budget.max_tokens * 0.7)
                            and self.compactor
                        ):
                            if not getattr(ctx, "_pruning_done", False):
                                ctx._pruning_done = True
                                artifact_tokens = 0
                                if self.artifact_manager:
                                    try:
                                        budget_info = self.artifact_manager.get_context_budget(
                                            agent_id=getattr(ctx, "agent_id", "")
                                        )
                                        artifact_tokens = budget_info.get("total_tokens", 0)
                                    except (ValueError, TypeError, RuntimeError, OSError):
                                        pass
                                logger.info(
                                    "Proactive context pruning at %d/%d tokens (70%% threshold), artifact_tokens=%d",
                                    token_budget.spent_tokens,
                                    token_budget.max_tokens,
                                    artifact_tokens,
                                )
                                await self._fire_tool_hooks(
                                    "PRE_COMPACT",
                                    "",
                                    {
                                        "graph_id": graph.id,
                                        "node_id": node.label or "",
                                        "reason": "token_budget_pruning",
                                    },
                                )
                                # Audit fix: compact() returns list[dict] synchronously
                                # (compactor.py:74); do not await it (TypeError 'list' object
                                # can't be awaited), and it must be assigned back to
                                # ctx.messages (dropping the result silently skipped
                                # compaction). Aligned with the L742 usage.
                                ctx.messages = self.compactor.compact(ctx.messages)
                                yield AgentEvent(
                                    type=AgentEventType.THINK,
                                    content="Context proactively pruned at 70% budget",
                                    metadata={
                                        "pruning_threshold": 0.7,
                                        "artifact_tokens": artifact_tokens,
                                    },
                                )
                        # Issue #878: raw-token stop — cost caps meter the
                        # uncached remainder (#863), so a high cache-hit run
                        # (measured 88.8%) can burn ~9x its cap in raw tokens
                        # without tripping the metered cap. raw_max_tokens
                        # (0=off) is the workload guardrail: raw cumulative
                        # prompt+completion, cache ignored.
                        _raw_cap = getattr(token_budget, "raw_max_tokens", 0) or 0
                        _raw_spent = (
                            int(ctx.token_usage_cumulative().get("total", 0) or 0)
                            if _raw_cap > 0
                            else 0
                        )
                        if _raw_spent >= _raw_cap or token_budget.is_exceeded():
                            mode = "stream" if stream else "batch"
                            logger.warning(
                                "Token budget exceeded (%s): metered=%d/%d raw=%d%s",
                                mode,
                                token_budget.spent_tokens,
                                token_budget.max_tokens,
                                _raw_spent,
                                "" if _raw_cap <= 0 else "/%d" % _raw_cap,
                            )
                            yield AgentEvent(
                                type=AgentEventType.TOKEN_BUDGET_EXCEEDED,
                                content=f"Token budget exceeded: {token_budget.spent_tokens}/{token_budget.max_tokens}",
                                metadata=token_budget.status(),
                            )
                            ctx.stop_reason = "budget_exceeded"
                            ctx.finished_at = time.time()
                            return

                    # Agent Loop: native multi-turn tool feedback (loop_mode=="agent");
                    # last message is a tool result => stop_reason=tool_use, feed the
                    # tool result back to the LLM to keep reasoning
                    if node.loop_mode == "agent":
                        max_iter = node.max_loop_iterations or 25
                        for loop_i in range(max_iter):
                            last_msg = ctx.messages[-1] if ctx.messages else {}
                            if last_msg.get("role") != "tool":
                                break
                            # Audit P1-10/R-5: the native agent loop uses its own counter loop_i,
                            # not ctx.iteration_count -> is_max_iterations_reached blind spot, no
                            # upper-bound protection. Accumulate the session-level counter each
                            # turn; stop when max is reached.
                            ctx.iteration_count += 1
                            if ctx.is_max_iterations_reached():
                                logger.warning(
                                    "agent loop session max iterations reached: %d node=%s",
                                    ctx.iteration_count,
                                    current_node_id,
                                )
                                if not ctx.stop_reason:
                                    ctx.stop_reason = "max_iterations"
                                break
                            # Issue #878: the outer node-loop budget gate never
                            # runs inside a single agent-loop node — a member
                            # looping tools here made LLM call after LLM call
                            # with the cap checked only at node boundaries,
                            # effectively never (measured: 400k spec budget,
                            # 1.43M actual). Stop BEFORE the next LLM call.
                            # Recording stays in LLMFunnel.post_llm (per-call,
                            # compaction-immune); this gate only checks.
                            if token_budget is not None:
                                raw_cap = getattr(token_budget, "raw_max_tokens", 0) or 0
                                raw_spent = 0
                                if raw_cap > 0:
                                    raw_spent = int(
                                        ctx.token_usage_cumulative().get("total", 0) or 0
                                    )
                                if raw_spent >= raw_cap or token_budget.is_exceeded():
                                    logger.warning(
                                        "Token budget exceeded (agent loop): metered=%d/%d raw=%d%s",
                                        token_budget.spent_tokens,
                                        token_budget.max_tokens,
                                        raw_spent,
                                        "" if raw_cap <= 0 else "/%d" % raw_cap,
                                    )
                                    yield AgentEvent(
                                        type=AgentEventType.TOKEN_BUDGET_EXCEEDED,
                                        content=(
                                            "Token budget exceeded: "
                                            f"{token_budget.spent_tokens}/{token_budget.max_tokens}"
                                        ),
                                        metadata=token_budget.status(),
                                    )
                                    ctx.stop_reason = "budget_exceeded"
                                    ctx.finished_at = time.time()
                                    return
                            # Compaction hook point (M2): compact above threshold before feedback
                            if self.compactor is not None:
                                level = self.compactor.should_compact(ctx.messages)
                                if level != "none":
                                    before = len(ctx.messages)
                                    # Issue #175: lifecycle hook — pre-compact.
                                    await self._fire_tool_hooks(
                                        "PRE_COMPACT",
                                        "",
                                        {
                                            "graph_id": graph.id,
                                            "node_id": current_node_id,
                                            "before": before,
                                            "level": level,
                                        },
                                    )
                                    ctx.messages = self.compactor.compact(ctx.messages, level)
                                    logger.info(
                                        "compaction applied level=%s before=%d after=%d node=%s",
                                        level,
                                        before,
                                        len(ctx.messages),
                                        current_node_id,
                                    )
                                    # N11 #350: compaction count feeds SLO baselines.
                                    if self.telemetry_engine is not None:
                                        self.telemetry_engine.record_slo("compaction")
                            # Hooks integration point (M3)
                            ctx.tool_call_chain_count = 0
                            logger.info(
                                "agent loop iter=%d/%d node=%s msgs=%d",
                                loop_i + 1,
                                max_iter,
                                current_node_id,
                                len(ctx.messages),
                            )
                            async for event in self._execute_llm_node(
                                ctx,
                                node,
                                graph,
                                model,
                                tools_schema,
                                system_prompt,
                                stream=stream,
                            ):
                                yield event
                                if event.type == AgentEventType.ERROR:
                                    return
                            if self.auto_checkpoint:
                                await self._save_checkpoint(ctx, graph)
                        else:
                            logger.warning(
                                "agent loop max iterations reached: %d node=%s",
                                max_iter,
                                current_node_id,
                            )
                            # Issue #175: lifecycle hook — stop (agent-loop cap).
                            await self._fire_tool_hooks(
                                "STOP",
                                "",
                                {
                                    "graph_id": graph.id,
                                    "node_id": current_node_id,
                                    "reason": "agent_loop_max",
                                },
                            )

                    last_msg = ctx.messages[-1] if ctx.messages else {}
                    if last_msg.get("tool_calls"):
                        pass
                    else:
                        ctx.tool_call_chain_count = 0
                        # Issue #149: optional per-node model unload. Only fire
                        # when the node is fully done (advancing to the next
                        # node), never during tool-call re-entry on the same
                        # node. Non-fatal: a failed/already-evicted unload is a
                        # warning, not a workflow error.
                        if self.unload_model_after_node:
                            served_model = node.model or model
                            if served_model:
                                await self.llm_gateway.unload_model(served_model)
                        next_id = graph.get_next_node(current_node_id)
                        current_node_id = next_id or ""

                elif node.type == "tool":
                    async for event in self._execute_tool_node(ctx, node, graph):
                        yield event
                        if event.type == AgentEventType.ERROR:
                            return

                    if self.auto_checkpoint:
                        await self._save_checkpoint(ctx, graph)

                    next_id = graph.get_next_node(current_node_id)
                    current_node_id = next_id or ""

                elif node.type == "condition":
                    event = self._execute_condition_node(ctx, node)
                    yield event
                    current_node_id = (
                        graph.get_next_node(current_node_id, condition_result=event.content) or ""
                    )

                elif node.type == "loop":
                    event = self._execute_loop_node(ctx, node, graph)
                    yield event
                    if event.content == "loop_continue":
                        loop_start = node.tool_params.get("loop_start_node", "")
                        if loop_start and graph.get_node(loop_start):
                            current_node_id = loop_start
                        else:
                            next_id = graph.get_next_node(current_node_id)
                            current_node_id = next_id or ""
                    else:
                        next_id = graph.get_next_node(current_node_id)
                        current_node_id = next_id or ""

                elif node.type == "iteration":
                    # #556: per-item sub-graph execution with a visible cap
                    async for event in self._execute_iteration_node(ctx, node, graph):
                        yield event
                        if event.type == AgentEventType.ERROR:
                            return
                    next_id = graph.get_next_node(current_node_id)
                    current_node_id = next_id or ""

                elif node.type == "variable_aggregator":
                    # #556: merge variables into one output — gather step
                    async for event in self._execute_variable_aggregator_node(ctx, node, graph):
                        yield event
                        if event.type == AgentEventType.ERROR:
                            return
                    next_id = graph.get_next_node(current_node_id)
                    current_node_id = next_id or ""

                elif node.type == "human_input":
                    # #557: HiTL pause — SAFETY_APPROVAL request, then either
                    # resolved in-process, or paused (CHECKPOINT paused:true)
                    # ending the stream; resume via checkpoint + human_inputs.
                    async for event in self._execute_human_input_node(ctx, node, graph):
                        yield event
                        if event.type == AgentEventType.ERROR:
                            return
                        if event.type == AgentEventType.CHECKPOINT and (event.metadata or {}).get(
                            "paused"
                        ):
                            ctx.stop_reason = "paused_human_input"
                            logger.info(
                                "human_input paused node=%s session=%s",
                                node.label,
                                ctx.session_id,
                            )
                            return
                    next_id = graph.get_next_node(current_node_id)
                    current_node_id = next_id or ""

                elif node.type == "sub_flow":
                    # #557: flow-as-tool — saved graph invoked as a node
                    async for event in self._execute_sub_flow_node(ctx, node, graph):
                        yield event
                        if event.type == AgentEventType.ERROR:
                            return
                    next_id = graph.get_next_node(current_node_id)
                    current_node_id = next_id or ""

                elif node.type == "error_handler":
                    async for event in self._execute_error_handler_node(ctx, node, graph):
                        yield event
                    next_id = graph.get_next_node(current_node_id)
                    current_node_id = next_id or ""

                elif node.type == "rag":
                    async for event in self._execute_rag_node(
                        ctx, node, graph, model, tools_schema, system_prompt, stream=stream
                    ):
                        yield event
                        if event.type == AgentEventType.ERROR:
                            return
                    next_id = graph.get_next_node(current_node_id)
                    current_node_id = next_id or ""

                elif node.type == "planner":
                    async for event in self._execute_planner_node(ctx, node, graph):
                        yield event
                        if event.type == AgentEventType.ERROR:
                            return
                    next_id = graph.get_next_node(current_node_id)
                    current_node_id = next_id or ""

                elif node.type == "verify":
                    async for event in self._execute_verify_node(ctx, node, graph):
                        yield event
                        if event.type == AgentEventType.ERROR:
                            return
                    next_id = graph.get_next_node(current_node_id)
                    current_node_id = next_id or ""

                elif node.type == "acp":
                    # #496: external agent CLI via ACP — events stream onto
                    # the SSE surface like any other node.
                    async for event in self._execute_acp_node(ctx, node, graph):
                        yield event
                        if event.type == AgentEventType.ERROR:
                            return
                    next_id = graph.get_next_node(current_node_id)
                    current_node_id = next_id or ""

                elif node.type == "parallel":
                    async for ev in self._execute_parallel_node(
                        ctx, node, graph, current_node_id, stream=stream
                    ):
                        yield ev
                        if ev.type == AgentEventType.ERROR:
                            return
                    next_id = ev.metadata.get("next_id", "") if ev.metadata else ""
                    current_node_id = next_id

                elif node.type == "end":
                    if not ctx.stop_reason:
                        ctx.stop_reason = "end_turn"
                    yield AgentEvent(
                        type=AgentEventType.END,
                        content="Graph execution complete",
                        metadata={"stop_reason": ctx.stop_reason},
                    )
                    ctx.finished_at = time.time()
                    await self._auto_store_memory(ctx, graph)
                    # Issue #175: lifecycle hook — session end (clean completion).
                    await self._fire_tool_hooks(
                        "SESSION_END",
                        "",
                        {"graph_id": graph.id, "status": "completed"},
                    )
                    return

                else:
                    # Audit L-1: unknown node.type previously had no else branch — when it
                    # matched no elif it was silently skipped, current_node_id never updated,
                    # and the while loop spun until max_iterations before erroring — wasteful
                    # and misleading (reporting "max iterations" instead of "unknown node
                    # type"). Now fails explicitly and terminates.
                    ctx.error = (
                        f"Unknown node type '{node.type}' on node '{node.label}' "
                        f"(id={current_node_id})"
                    )
                    logger.error(
                        "unknown node type=%s node=%s id=%s", node.type, node.label, current_node_id
                    )
                    yield AgentEvent(
                        type=AgentEventType.ERROR, content=ctx.error, node_id=node.label
                    )
                    return
            finally:
                # #479: NODE_AFTER — fires on advance, continue and
                # early return alike (finally on the node dispatch).
                await self._fire_observability_hook(
                    "NODE_AFTER",
                    {
                        "node_id": current_node_id,
                        "node_type": node.type,
                        "iteration": ctx.iteration_count,
                    },
                )

        if ctx.is_max_iterations_reached():
            if not ctx.stop_reason:
                ctx.stop_reason = "max_iterations"
            ctx.error = "Max iterations exceeded"
            yield AgentEvent(type=AgentEventType.ERROR, content=ctx.error)
            # Issue #175: lifecycle hook — stop (iteration cap reached).
            await self._fire_tool_hooks(
                "STOP",
                "",
                {"graph_id": graph.id, "reason": "max_iterations"},
            )

        ctx.finished_at = time.time()
        await self._auto_store_memory(ctx, graph)

    def _memory_inject_tokens(self) -> int:
        # N15: recall injection budget (chars ~ 4x tokens hard cap).
        try:
            return int(os.environ.get("FUSION_MEMORY_INJECT_TOKENS", "2000")) * 4
        except ValueError:
            return 8000

    def _ensure_memory_tools(self) -> None:
        # N15/#354: memory tool group registered once when engine wired.
        if self._memory_tools_registered or self.memory_engine is None or self.tools is None:
            return
        try:
            from tools.memory_tools import create_memory_tools

            for t in create_memory_tools(lambda: self.memory_engine):
                self.tools.register(t)
            self._memory_tools_registered = True
            logger.info("memory tool group registered (4 tools)")
        except Exception as e:
            logger.warning("memory tools registration failed: %s", e)

    def _get_skills_store(self):
        # #498: lazy SkillsStore for the skill tool providers — same dirs as
        # the daemon's skills RPC surface (user + project + plugins).
        if self._skills_store is None:
            from .skills_store import SkillsStore

            self._skills_store = SkillsStore.with_project_dirs()
        return self._skills_store

    def _get_human_gate(self):
        # #756: lazy HumanGate for human_input node queue mechanics. Never
        # materialized eagerly — constructing it creates the state dir under
        # studio home (no-eager-mkdir rule, #591) and restores prior queue
        # entries, so it must only happen when a human_input node asks or a
        # consumer resolves/lists.
        if self._human_gate is None:
            from fusion_harness.human_gate import HumanGate

            from .paths import studio_home

            state_dir = str(studio_home() / "human_gate")
            self._human_gate = HumanGate(state_dir)
            logger.info("human gate ready state_dir=%s", state_dir)
        return self._human_gate

    def _get_approval_gate(self):
        # #770: lazy ApprovalGate over the HumanGate queue. Returns None
        # when FUSION_DESTRUCTIVE_GATE=0 (kill switch) so the funnel stage
        # degrades to a plain pass-through for deployments that accept the
        # risk; questions raised here are resolvable through the same
        # human_input resolve surface (#557) because they share the queue.
        if os.environ.get("FUSION_DESTRUCTIVE_GATE", "1").strip().lower() in (
            "0",
            "false",
            "no",
        ):
            return None
        if self._approval_gate is None:
            from fusion_harness.destructive_gate import ApprovalGate

            ttl = 600.0
            raw_ttl = os.environ.get("FUSION_DESTRUCTIVE_TTL", "")
            try:
                ttl = float(raw_ttl) if raw_ttl else 600.0
            except ValueError:
                logger.warning("FUSION_DESTRUCTIVE_TTL invalid %r, default 600s", raw_ttl)
            self._approval_gate = ApprovalGate(self._get_human_gate(), ttl_s=ttl)
            logger.info("approval gate ready ttl_s=%.1f", ttl)
        return self._approval_gate

    def _register_toolsearch(self) -> None:
        # N6/#343/#488: lazy tool-schema loading — tool_search registered on
        # the top-level LLM surfaces (daemon / api_server) only, never by
        # subagent runtimes whose registries are caller-filtered (allowlist /
        # denylist isolation asserts exact tool sets).
        if not self._toolsearch_enabled or self.tools is None:
            return
        try:
            from tools.tool_search import ToolSearchTool

            self.tools.register(ToolSearchTool(lambda: self.tools))
            logger.info("ToolSearch enabled: tool_search registered")
        except Exception as e:
            logger.warning("ToolSearch init failed: %s", e)
            self._toolsearch_enabled = False

    def _register_subagent_tools(self) -> None:
        # #487: LLM-facing subagent_spawn tool — ON by default (opt-out via
        # FUSION_SUBAGENT_TOOLS=0/false/no). Same rule as toolsearch/skill
        # tools: registered on the top-level LLM surfaces (daemon/api_server)
        # only, never by subagent runtimes whose registries are
        # caller-filtered (allowlist/denylist isolation asserts exact sets).
        if not self._subagent_tools_enabled or self.tools is None:
            return
        if self.tools.has("subagent_spawn"):
            return
        try:
            from tools.subagent_tool import SubAgentTool

            from .subagent import SubAgentRegistry, SubAgentRunner
            from .subagent_defs import get_definition_registry

            if self.subagent_runner is None:
                self.subagent_runner = SubAgentRunner(self)
            if self.subagent_registry is None:
                self.subagent_registry = SubAgentRegistry()
            self.tools.register(
                SubAgentTool(
                    runner_provider=lambda: self.subagent_runner,
                    definition_provider=get_definition_registry().get,
                )
            )
            logger.info("subagent tools registered (#487 default-on)")
        except Exception as e:
            logger.warning("subagent tools init failed: %s", e)

    @staticmethod
    def _reward_log_recorder(path: str):
        # as-reward-night-loop-wiring-1228: append per-role reward records
        # (agent-studio #973 format) to a JSONL file for the night loop
        # (fusion-eval role_rewards adapter). Best-effort: a logging failure
        # must never break role execution.
        def _record(record: dict) -> None:
            try:
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError:
                logger.warning("reward log write failed; dropping reward record")

        return _record

    @classmethod
    def _env_reward_recorder(cls):
        # as-reward-night-loop-wiring-1228: FUSION_AS_REWARD_LOG opts in.
        path = os.environ.get("FUSION_AS_REWARD_LOG", "").strip()
        if not path:
            return None
        logger.info("role reward logging enabled: %s", path)
        return cls._reward_log_recorder(path)

    def create_role_orchestrator(self, role_graphs: dict, trajectory=None, gate_provider=None):
        # #905: production role execution goes through this AgentRuntime and
        # its existing funnels, permissions, checkpoints and trajectory writer.
        from .role_orchestrator import RoleOrchestrator

        if gate_provider is None:
            raise ValueError("production handoffs require an authoritative gate_provider")
        orchestrator = RoleOrchestrator(
            runtime=self,
            role_graphs=role_graphs,
            trajectory=trajectory or get_trajectory_writer(),
            gate_provider=gate_provider,
            reward_recorder=self._env_reward_recorder(),
        )
        orchestrator._store = self.store
        self.role_orchestrator = orchestrator
        logger.info("production role orchestrator attached roles=%d", len(role_graphs))
        return orchestrator

    def restore_role_orchestrator(
        self,
        role_graphs: dict,
        execution_id: str,
        trajectory=None,
        gate_provider=None,
    ):
        from .role_orchestrator import RoleOrchestrator

        orchestrator = RoleOrchestrator.restore(
            self.store,
            session_id=execution_id,
            runtime=self,
            role_graphs=role_graphs,
            trajectory=trajectory or get_trajectory_writer(),
            gate_provider=gate_provider,
            reward_recorder=self._env_reward_recorder(),
        )
        orchestrator._store = self.store
        self.role_orchestrator = orchestrator
        logger.info("production role orchestrator restored roles=%d", len(role_graphs))
        return orchestrator

    def _register_team_lead_tools(self) -> None:
        # #707: consumer-side lead judgment loop — team_board / team_assign /
        # team_dispatch / team_message against kernel TeamRuntimes held in
        # self.teams_registry. Same registration rule as subagent tools:
        # top-level LLM surfaces only. Opt-out: FUSION_TEAM_TOOLS=0/false/no.
        if os.environ.get("FUSION_TEAM_TOOLS", "1").strip().lower() in ("0", "false", "no"):
            return
        if self.tools is None or self.tools.has("team_board"):
            return
        try:
            from tools.team_lead_tools import (
                TeamAssignTool,
                TeamBoardTool,
                TeamDispatchTool,
                TeamMessageTool,
            )

            reg_provider = lambda: getattr(self, "teams_registry", None)  # noqa: E731
            self.tools.register(TeamBoardTool(reg_provider))
            self.tools.register(TeamAssignTool(reg_provider))
            self.tools.register(TeamDispatchTool(reg_provider, self._team_agent_fn))
            self.tools.register(TeamMessageTool(reg_provider))
            logger.info("team lead tools registered (#707 default-on)")
        except Exception as e:
            logger.warning("team lead tools init failed: %s", e)

    def _team_agent_fn(self):
        # Kernel agent bridge for team member runs (shared with #701 wiring).
        from .kernel_wiring import make_studio_agent_fn

        return make_studio_agent_fn(self)

    def _register_skill_tools(self) -> None:
        # #498: LLM-facing SKILL.md surface — skill_search (trigger match +
        # rule registration) and skill_invoke (rendered prompt). Providers keep
        # the store/engine lazy so wiring stays cheap. Called by the top-level
        # LLM surfaces (daemon / api_server), never by subagent runtimes whose
        # registries are caller-filtered.
        if self.tools is None:
            return
        try:
            from tools.skill_tools import SkillInvokeTool, SkillSearchTool

            self.tools.register(
                SkillSearchTool(self._get_skills_store, lambda: self.permission_engine)
            )
            self.tools.register(
                SkillInvokeTool(self._get_skills_store, lambda: self.permission_engine)
            )
            logger.info("skill tools registered (issue #498)")
        except Exception as e:
            logger.warning("skill tools init failed: %s", e)

    def _register_exec_future(self, exec_id: str, key: str) -> None:
        # Audit A-1 Tier1: record the owning exec_id at future creation for reap indexing.
        self._exec_future_keys.setdefault(exec_id, set()).add(key)

    def _reap_exec_futures(self, exec_id: str) -> None:
        # Audit A-1 Tier1: clear this exec's leftover futures when the exec ends/raises
        # (safety net for timeout paths that skip pop). Only clears keys registered by
        # this exec; never touches other concurrent execs.
        keys = self._exec_future_keys.pop(exec_id, None)
        if not keys:
            return
        reaped = 0
        for key in keys:
            for registry in (self._safety_futures, self._plan_futures, self._plan_exit_futures):
                fut = registry.pop(key, None)
                if fut is not None and not fut.done():
                    fut.cancel()
                    reaped += 1
        if reaped:
            logger.warning("A-1 reaped %d stranded futures for exec_id=%s", reaped, exec_id)

    def _auto_deferred_names(self) -> frozenset:
        # P1-6 step 2: ledger-driven deferral. Reads the pruner's proposals
        # (work-surface/control-plane tools are already excluded there) and
        # caches by ledger mtime — the ledger only changes when a session
        # records usage, so per-run reads are cheap. Newly deferred tools are
        # logged once so operators can see what left the inline prompt.
        ledger = getattr(self, "tool_usage_ledger", None)
        if ledger is None:
            return frozenset()
        try:
            mtime = Path(ledger.path).stat().st_mtime
        except OSError:
            return frozenset()
        cached = self._auto_defer_cache
        if cached is not None and cached[0] == mtime:
            return cached[1]
        try:
            loaded = [t["name"] for t in self.tools.list_tools()]
            proposals = ledger.proposals(loaded_tools=loaded)
        except Exception as e:
            logger.warning("tool auto-defer proposals failed: %s", e)
            return cached[1] if cached is not None else frozenset()
        names = frozenset(p["tool"] for p in proposals)
        newly = names - (cached[1] if cached is not None else frozenset())
        if newly:
            logger.info(
                "tool auto-defer: %d tool(s) newly deferred after inactivity: %s",
                len(names),
                ",".join(sorted(names)[:12]),
            )
        self._auto_defer_cache = (mtime, names)
        return names

    def _seed_ctx_variables(self, ctx: AgentContext) -> None:
        # Audit A-1/A-2 Tier3: ctx.variables seeding. Shared by the dispatch entry and
        # direct node handler calls (tests/parallel branches). When None, snapshot-copy
        # from the runtime seed (self.variables) — isolated, not shared. Skip when
        # already seeded (None check).
        if ctx.variables is None:
            ctx.variables = VariableManager()
            ctx.variables.load_from(self.variables.to_dict())

    def set_knowledge_engine(self, engine: Any) -> None:
        if hasattr(engine, "embedding_fn") and engine.embedding_fn is None and self.llm_gateway:
            import asyncio
            import concurrent.futures

            def _sync_embed(text: str) -> list[float]:
                try:
                    asyncio.get_running_loop()
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                        return pool.submit(asyncio.run, self.llm_gateway.aembed(text)).result()
                except RuntimeError:
                    return asyncio.run(self.llm_gateway.aembed(text))

            try:
                test_emb = _sync_embed("test")
                if test_emb and len(test_emb) > 0:
                    engine.embedding_fn = _sync_embed
                    logger.info("Wired real embedding_fn to KnowledgeEngine")
            except Exception as e:
                logger.warning("Could not wire embedding_fn: %s", e)

        self._knowledge_engine = engine
        logger.info("Knowledge engine set on runtime")
