"""N4 subagent protocol (issue #341) — isolated sub-run execution engine.

SubAgentRunner builds a fresh AgentRuntime per run (own ToolRegistry limited
to the spec allowlist, own AgentContext/session) sharing only the parent
LLM gateway. The isolation contract is report-only: the parent receives the
final assistant text of the sub run, never tool outputs or intermediate
messages. Depth-1 hard isolation: the sub runtime pins _sub_graph_depth
above the recursion gate so any __sub_graph__ call inside the subagent is
denied by the existing E-16 depth gate.
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .context import AgentContext, AgentEvent, AgentEventType
from .graph import AgentGraph, NodeConfig
from .token_budget import TokenBudget

logger = logging.getLogger(__name__)

# #643: a max_turns-exhausted run whose report is at least this long is
# judged a report-only completion (ok=True + warning), not a failure.
_REPORT_ONLY_MIN_CHARS = 500

_FORK_MESSAGE_WINDOW = 20
_CONTROL_FLOW_TOOL_NAMES = ("register_tool", "unregister_tool")

# #389: explicit nesting limit. A subagent may not spawn another subagent.
MAX_SUBAGENT_DEPTH = 1

# Privacy routing constraint (carried from kernel spec metadata via
# kernel_wiring). "local-only" = model traffic pinned to the local endpoint.
PRIVACY_LOCAL_ONLY = "local-only"


@dataclass
class SubAgentSpec:
    name: str
    task: str
    model: str = ""
    # Privacy routing constraint (biz pipeline): "local-only" pins the member's
    # model traffic to the local fusion-gateway/MLX endpoint. Carried from the
    # kernel spec metadata; enforced in _resolve_model (fail-closed).
    privacy: str = ""
    tools: list[str] = field(default_factory=list)
    system_prompt: str = ""
    max_turns: int = 8
    budget_tokens: int = 0
    fork: bool = False
    team: str = ""
    # #421/#422: declarative subagent definition facets.
    disallowed_tools: list[str] = field(default_factory=list)
    mcp_servers: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    permission_mode: str = ""
    # #428: per-subagent compaction window + reasoning effort.
    # Issue #862: default window ON — non-team spawns (UI defs, API, kernel
    # orchestrator) previously ran with no compactor and re-sent their full
    # history every turn (measured 98.7% of a 1M-token member burn). 0 opts out.
    effort: str = ""
    auto_compact_window: int = 24000
    # #434: user / project / local memory scope.
    memory_scope: str = ""
    # #424: async-first spawn; background=True stays non-blocking.
    background: bool = False

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "task": self.task,
            "model": self.model,
            "privacy": self.privacy,
            "tools": list(self.tools),
            "system_prompt": self.system_prompt,
            "max_turns": self.max_turns,
            "budget_tokens": self.budget_tokens,
            "fork": self.fork,
            "team": self.team,
            "disallowed_tools": list(self.disallowed_tools),
            "mcp_servers": list(self.mcp_servers),
            "skills": list(self.skills),
            "permission_mode": self.permission_mode,
            "effort": self.effort,
            "auto_compact_window": self.auto_compact_window,
            "memory_scope": self.memory_scope,
            "background": self.background,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SubAgentSpec":
        return cls(
            name=data.get("name", ""),
            task=data.get("task", ""),
            model=data.get("model", ""),
            tools=list(data.get("tools", []) or []),
            system_prompt=data.get("system_prompt", ""),
            max_turns=int(data.get("max_turns", 8)),
            budget_tokens=int(data.get("budget_tokens", 0)),
            fork=bool(data.get("fork", False)),
            team=data.get("team", ""),
            disallowed_tools=list(
                data.get("disallowed_tools", data.get("disallowedTools", [])) or []
            ),
            mcp_servers=list(data.get("mcp_servers", data.get("mcpServers", [])) or []),
            skills=list(data.get("skills", []) or []),
            permission_mode=str(data.get("permission_mode", data.get("permissionMode", "")) or ""),
            effort=str(data.get("effort", "") or ""),
            auto_compact_window=int(
                data.get("auto_compact_window", data.get("autoCompactWindow", 24000)) or 0
            ),
            memory_scope=str(data.get("memory_scope", data.get("memory", "")) or ""),
            background=bool(data.get("background", False)),
        )


def _worker_artifacts_enabled() -> bool:
    import os

    return os.environ.get("FUSION_WORKER_ARTIFACTS", "1") != "0"


def _endpoint_is_loopback(base_url: str) -> bool:
    # issue #827: decide "local endpoint" by parsed host, not string
    # equality — localhost / 127.0.0.1 / ::1 spellings all denote the same
    # loopback, and stored model configs carry either form.
    import ipaddress
    from urllib.parse import urlsplit

    try:
        host = (urlsplit(str(base_url or "").strip()).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in ("localhost", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass
class SubAgentReport:
    name: str
    ok: bool
    report: str
    turns: int = 0
    tokens_used: int = 0
    # issue #826: usage breakdown surfaced alongside the aggregate so cost
    # rows can attribute prompt vs completion spend.
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error: str = ""
    team: str = ""
    duration_ms: int = 0
    agent_id: str = ""
    partial: bool = False
    # #643: set on report-only completion (max_turns exhausted but a
    # substantive report was produced) so operators can distinguish
    # graceful completion from true failure.
    warning: str = ""
    # #702: artifact ref when the full report was persisted via the worker
    # delivery channel (artifact_channel.ArtifactStore).
    artifact_ref: str = ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "ok": self.ok,
            "report": self.report,
            "turns": self.turns,
            "tokens_used": self.tokens_used,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "error": self.error,
            "team": self.team,
            "duration_ms": self.duration_ms,
            "agent_id": self.agent_id,
            "partial": self.partial,
            "warning": self.warning,
            "artifact_ref": self.artifact_ref,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SubAgentReport":
        return cls(
            name=data.get("name", ""),
            ok=bool(data.get("ok", False)),
            report=data.get("report", ""),
            turns=int(data.get("turns", 0)),
            tokens_used=int(data.get("tokens_used", 0)),
            prompt_tokens=int(data.get("prompt_tokens", 0)),
            completion_tokens=int(data.get("completion_tokens", 0)),
            error=data.get("error", ""),
            team=data.get("team", ""),
            duration_ms=int(data.get("duration_ms", 0)),
            agent_id=str(data.get("agent_id", "") or ""),
            partial=bool(data.get("partial", False)),
            warning=str(data.get("warning", "") or ""),
            artifact_ref=str(data.get("artifact_ref", "") or ""),
        )


class SubAgentRegistry:
    """Thread-safe store of named SubAgentSpec templates for reuse."""

    def __init__(self):
        self._lock = threading.Lock()
        self._specs: dict[str, SubAgentSpec] = {}

    def register(self, spec: SubAgentSpec) -> None:
        if not spec.name:
            raise ValueError("SubAgentSpec.name is required")
        with self._lock:
            self._specs[spec.name] = spec
        logger.info("subagent template registered name=%s", spec.name)

    def get(self, name: str) -> SubAgentSpec | None:
        with self._lock:
            return self._specs.get(name)

    def list(self) -> list[str]:
        with self._lock:
            return sorted(self._specs.keys())


class SubAgentRunner:
    """Runs isolated sub-agent executions against a parent runtime's LLM gateway."""

    def __init__(self, parent_runtime: Any):
        self.parent_runtime = parent_runtime
        self.last_events: list[AgentEvent] = []
        self.last_ctx: AgentContext | None = None
        self.last_runtime: Any = None
        self.last_seeded_count = 0
        self._transcripts = None
        self._task_manager = None

    def transcripts(self):
        if self._transcripts is None:
            from .subagent_sessions import SubAgentTranscriptStore

            self._transcripts = SubAgentTranscriptStore()
        return self._transcripts

    def task_manager(self):
        if self._task_manager is None:
            from .subagent_sessions import SubAgentTaskManager

            self._task_manager = SubAgentTaskManager(self, self.transcripts())
        return self._task_manager

    def spawn(self, spec: SubAgentSpec, parent_ctx: AgentContext | None = None) -> dict:
        return self.task_manager().spawn(spec, parent_ctx)

    def _resolve_model(self, spec: SubAgentSpec) -> str:
        resolved = ""
        if spec.model:
            resolved = spec.model
        else:
            gw = getattr(self.parent_runtime, "llm_gateway", None)
            if gw is not None:
                for attr in ("default_model", "_default_model"):
                    v = getattr(gw, attr, "")
                    if v:
                        resolved = str(v)
                        break
                if not resolved:
                    try:
                        cfg = gw.route()
                        if cfg is not None and cfg.name:
                            resolved = str(cfg.name)
                    except Exception as e:
                        logger.warning("subagent model route fallback failed: %s", e)
            if not resolved:
                resolved = "default"
        return self._enforce_privacy(spec, resolved)

    def _enforce_privacy(self, spec: SubAgentSpec, model: str) -> str:
        # Privacy routing (biz pipeline): privacy="local-only" pins model
        # traffic to a loopback endpoint. A resolved model on a non-local
        # endpoint falls back to the gateway default (single local endpoint
        # since #470); if even that is not local -> fail closed (dispatch
        # error), never silently egress. Loopback is decided by parsed host
        # (localhost / 127.0.0.1 / ::1 all count) so host-spelling drift in
        # stored configs cannot defeat the check (issue #827).
        if (spec.privacy or "") != PRIVACY_LOCAL_ONLY:
            return model
        gw = getattr(self.parent_runtime, "llm_gateway", None)
        cfg = None
        if gw is not None:
            if model and model != "default":
                cfg = gw.get_model(model)
            if cfg is None:
                try:
                    cfg = gw.route()
                except Exception as e:
                    logger.warning("privacy route probe failed: %s", e)
                    cfg = None
        base = str(cfg.base_url or "") if cfg is not None else ""
        if not base:
            dc = getattr(gw, "_default_client", None) if gw is not None else None
            base = str(getattr(dc, "base_url", "") or "")
        if _endpoint_is_loopback(base):
            return model
        logger.warning(
            "privacy local-only: model=%s base=%s is not the local endpoint, falling back",
            model,
            base or "unknown",
        )
        if gw is not None:
            fallback = str(
                getattr(gw, "default_model", "") or getattr(gw, "_default_model", "") or ""
            )
            dc = getattr(gw, "_default_client", None)
            fbase = str(getattr(dc, "base_url", "") or "") if dc is not None else ""
            if fallback and _endpoint_is_loopback(fbase):
                logger.info(
                    "privacy local-only: pinned subagent %s to local default %s",
                    spec.name,
                    fallback,
                )
                return fallback
        raise ValueError(
            "privacy local-only: no local model available for subagent %s (resolved model=%s base=%s)"
            % (spec.name, model, base or "unknown")
        )

    def _build_registry(self, spec: SubAgentSpec) -> tuple[Any, list[str]]:
        from tools.registry import ToolRegistry

        reg = ToolRegistry()
        parent_tools = getattr(self.parent_runtime, "tools", None)
        missing: list[str] = []
        denied: list[str] = []
        for name in spec.tools:
            if name in _CONTROL_FLOW_TOOL_NAMES:
                logger.warning(
                    "subagent allowlist filtered control-flow tool=%s spec=%s",
                    name,
                    spec.name,
                )
                continue
            if parent_tools is None or not parent_tools.has(name):
                missing.append(name)
                continue
            tool = parent_tools.get(name)
            if self._denied_by_patterns(name, tool, spec.disallowed_tools):
                denied.append(name)
                continue
            if spec.mcp_servers and not self._server_allowed(tool, spec.mcp_servers):
                denied.append(name)
                continue
            reg.register(tool)
        if denied:
            logger.info("subagent registry denied tools=%s name=%s", denied, spec.name)
        return reg, missing

    @staticmethod
    def _denied_by_patterns(name: str, tool: Any, patterns: list[str]) -> bool:
        for pattern in patterns or []:
            if not pattern:
                continue
            if pattern == name or fnmatch.fnmatch(name, pattern):
                return True
            if pattern.startswith("mcp__"):
                server = pattern[len("mcp__") :].split("__", 1)[0]
                tool_server = str(getattr(tool, "mcp_server", "") or "")
                if tool_server and tool_server == server:
                    return True
                if name.startswith(f"mcp__{server}__"):
                    return True
                if name.startswith(f"{server}:"):
                    return True
        return False

    @staticmethod
    def _server_allowed(tool: Any, servers: list[str]) -> bool:
        tool_server = str(getattr(tool, "mcp_server", "") or "")
        if not tool_server:
            return True
        return tool_server in servers

    def _load_skill_prompts(self, names: list[str]) -> str:
        if not names:
            return ""
        try:
            from .skills_store import SkillsStore

            store = SkillsStore()
        except Exception as e:
            logger.warning("subagent skill store unavailable: %s", e)
            return ""
        parts: list[str] = []
        for name in names:
            skill = store.load_skill(name)
            if skill is None:
                logger.warning("subagent skill not found name=%s", name)
                continue
            parts.append(f"## Skill: {name}\n{skill['body']}")
        if parts:
            logger.info("subagent skills preloaded count=%d", len(parts))
        return "\n\n".join(parts)

    @staticmethod
    def _memory_scope_key(scope: str, project_dir: str = "") -> str:
        if scope == "user":
            return "user"
        if scope == "local":
            return f"local:{socket.gethostname()}"
        if scope == "project":
            return f"project:{os.path.abspath(project_dir or os.getcwd())}"
        return ""

    def _memory_engine(self):
        return getattr(self.parent_runtime, "memory_engine", None)

    def _inject_scoped_memory(self, spec: SubAgentSpec, ctx: AgentContext) -> None:
        engine = self._memory_engine()
        scope = self._memory_scope_key(spec.memory_scope, spec.team or os.getcwd())
        if engine is None or not scope:
            if spec.memory_scope:
                logger.warning(
                    "subagent memory scope=%s requested but no memory engine, skipped",
                    spec.memory_scope,
                )
            return
        try:
            context = engine.recall_relevant(query=spec.task, limit=5, scope=scope)
        except Exception as e:
            logger.warning("subagent memory recall failed scope=%s: %s", scope, e)
            return
        if not context:
            logger.info("subagent memory recall empty scope=%s name=%s", scope, spec.name)
            return
        ctx.messages.insert(0, {"role": "system", "content": f"[Scoped memory {scope}]\n{context}"})
        logger.info(
            "subagent memory injected scope=%s name=%s chars=%d",
            scope,
            spec.name,
            len(context),
        )

    def _commit_scoped_memory(self, spec: SubAgentSpec, report: SubAgentReport) -> None:
        engine = self._memory_engine()
        scope = self._memory_scope_key(spec.memory_scope, spec.team or os.getcwd())
        if engine is None or not scope or not report.ok or not report.report:
            return
        try:
            engine.store(
                content=f"[{spec.name}] task={spec.task[:200]}\noutcome={report.report[:800]}",
                scope=scope,
                tags="subagent",
                importance=6,
                memory_type="episodic",
            )
        except Exception as e:
            logger.warning("subagent memory commit failed scope=%s: %s", scope, e)
            return
        logger.info("subagent memory committed scope=%s name=%s", scope, spec.name)

    def _build_graph(self, spec: SubAgentSpec, model: str) -> AgentGraph:
        framing = (
            f"You are subagent '{spec.name}'. Complete the assigned task and reply "
            f"with your final report as plain text."
        )
        # #616: without a workspace hint, seat agents hallucinated container
        # paths (/app/...) and every file_write failed read-only. Point them
        # at the writable workspace root; the dir is created on first write
        # (no eager mkdir here — the #591 suite guard forbids touching the
        # real data home from tests).
        try:
            from tools.file_tools import workspace_root

            framing += (
                f"\n\nWorkspace: when writing files, use absolute paths under "
                f"{workspace_root()} (writable workspace). System paths like "
                f"/app are read-only and will fail."
            )
        except Exception as e:
            logger.warning("subagent workspace hint skipped: %s", e)
        system_prompt = spec.system_prompt
        skill_prompt = self._load_skill_prompts(spec.skills)
        if skill_prompt:
            system_prompt = f"{system_prompt}\n\n{skill_prompt}" if system_prompt else skill_prompt
        if system_prompt:
            system_prompt = f"{system_prompt}\n\n{framing}"
        else:
            system_prompt = framing
        graph = AgentGraph(name=f"subagent:{spec.name}")
        graph.add_node("start", NodeConfig(type="start", label="start"))
        if spec.effort:
            logger.info(
                "subagent effort forwarded name=%s effort=%s model=%s",
                spec.name,
                spec.effort,
                model,
            )
        llm = NodeConfig(
            type="llm",
            label=f"sub_llm:{spec.name}",
            model=model,
            system_prompt=system_prompt,
            loop_mode="agent",
            max_loop_iterations=max(1, spec.max_turns),
            effort=spec.effort,
        )
        if not spec.tools:
            llm.disable_tools = True
        graph.add_node("llm1", llm)
        graph.add_node("end", NodeConfig(type="end", label="end"))
        graph.add_edge("start", "llm1")
        graph.add_edge("llm1", "end")
        return graph

    def _build_sub_context(
        self, spec: SubAgentSpec, parent_ctx: AgentContext | None, execution_id: str = ""
    ) -> AgentContext:
        if execution_id:
            session_id = execution_id
        elif parent_ctx is not None:
            session_id = f"{parent_ctx.session_id}:sub:{spec.name}"
        else:
            session_id = f"sub:{spec.name}"
        ctx = AgentContext(
            session_id=session_id,
            metadata={"subagent": spec.name, "team": spec.team, "fork": spec.fork},
        )
        if spec.fork and parent_ctx is not None:
            seeded = [dict(m) for m in parent_ctx.messages if isinstance(m, dict)]
            ctx.messages = seeded[-_FORK_MESSAGE_WINDOW:]
        return ctx

    def _extract_report_text(self, ctx: AgentContext, seeded_count: int) -> str:
        for msg in reversed(ctx.messages[seeded_count:]):
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                return str(msg.get("content", "") or "")
        return ""

    def _emit_lifecycle(self, event: str, payload: dict, session_id: str) -> None:
        bus = getattr(self.parent_runtime, "lifecycle_bus", None)
        if bus is None:
            return
        try:
            bus.emit("agent", event, payload, session_id=session_id)
        except Exception as e:
            logger.warning("subagent lifecycle emit failed event=%s err=%s", event, e)

    async def _fire_hook(self, event: str, payload: dict) -> None:
        hooks = getattr(self.parent_runtime, "hooks", None)
        if hooks is None:
            return
        try:
            await hooks.fire(event, payload)
        except Exception as e:
            logger.warning("subagent hook fire failed event=%s err=%s", event, e)

    async def run(
        self,
        spec: SubAgentSpec,
        parent_ctx: AgentContext | None = None,
        agent_id: str = "",
        seed_messages: list[dict] | None = None,
    ) -> SubAgentReport:
        started = time.monotonic()
        model = self._resolve_model(spec)
        session_id = (
            f"{parent_ctx.session_id}:sub:{spec.name}"
            if parent_ctx is not None
            else f"sub:{spec.name}"
        )
        transcripts = self.transcripts()
        if not agent_id:
            agent_id = transcripts.create(
                parent_session=getattr(parent_ctx, "session_id", "") if parent_ctx else "",
                name=spec.name,
                team=spec.team,
                model=model,
                task=spec.task,
                spec=spec.to_dict(),
            )
        # #487: spawned subagents auto-register into the DurableRoster so
        # team queries see live subagents immediately. Best-effort — roster
        # failures never break the run.
        try:
            from .durable_roster import DurableRoster

            DurableRoster().register(
                agent_id,
                name=spec.name,
                team=spec.team,
                capabilities=spec.tools,
                status="running",
            )
        except Exception as e:
            logger.warning(
                "roster register failed agent=%s name=%s err=%s",
                agent_id,
                spec.name,
                e,
            )
        self._emit_lifecycle(
            "subagent_start",
            {
                "name": spec.name,
                "agent_id": agent_id,
                "task_preview": spec.task[:120],
                "model": model,
                "fork": spec.fork,
                "team": spec.team,
            },
            session_id,
        )
        await self._fire_hook(
            "SUBAGENT_START", {"name": spec.name, "task": spec.task, "team": spec.team}
        )
        report: SubAgentReport | None = None
        try:
            report = await self._run_inner(spec, parent_ctx, model, seed_messages=seed_messages)
        except Exception as e:
            logger.error("subagent run failed name=%s err=%s", spec.name, e)
            report = SubAgentReport(
                name=spec.name, ok=False, report="", error=str(e), team=spec.team
            )
        report.agent_id = agent_id
        report.duration_ms = int((time.monotonic() - started) * 1000)
        if self.last_ctx is not None:
            transcripts.append(agent_id, self.last_ctx.messages[self.last_seeded_count :])
        transcripts.finish(
            agent_id,
            ok=report.ok,
            partial=report.partial,
            turns=report.turns,
            tokens_used=report.tokens_used,
            report=report.report,
            error=report.error,
        )
        self._commit_scoped_memory(spec, report)
        # #487: final roster status — done/failed, best-effort.
        try:
            from .durable_roster import DurableRoster

            DurableRoster().set_status(agent_id, "done" if report.ok else "failed")
        except Exception as e:
            logger.warning("roster status update failed agent=%s err=%s", agent_id, e)
        self._emit_lifecycle(
            "subagent_stop",
            {
                "name": report.name,
                "ok": report.ok,
                "turns": report.turns,
                "tokens_used": report.tokens_used,
                "duration_ms": report.duration_ms,
            },
            session_id,
        )
        await self._fire_hook(
            "SUBAGENT_STOP",
            {
                "name": report.name,
                "ok": report.ok,
                "turns": report.turns,
                "tokens_used": report.tokens_used,
            },
        )
        # #702: worker delivery discipline — full report lands on disk via
        # ArtifactStore; the parent context only receives a summary + artifact
        # ref, injected front-of-context (idempotent). Fail-open.
        if report.ok and str(report.report or "").strip() and _worker_artifacts_enabled():
            try:
                from .delivery_channel import WorkerDeliveryChannel

                channel = WorkerDeliveryChannel()
                run_id = getattr(parent_ctx, "session_id", "") or agent_id
                delivery = channel.deliver(run_id, spec.name, str(report.report))
                if parent_ctx is not None:
                    # inject_front returns a new list — write it back.
                    parent_ctx.messages = channel.inject_front(parent_ctx.messages, [delivery])
                report.artifact_ref = delivery.artifact_ref
                logger.info(
                    "worker report delivered name=%s artifact=%s", spec.name, delivery.artifact_ref
                )
            except Exception as e:
                logger.warning("worker delivery channel failed name=%s: %s", spec.name, e)
        return report

    async def run_managed(self, spec: SubAgentSpec, execution_id: str) -> SubAgentReport:
        if not execution_id:
            raise ValueError("Managed subagent requires a Studio execution ID")
        # The managed receipt owns the result. Do not register a resumable
        # transcript, roster entry, generic hooks, or worker delivery artifact.
        started = time.monotonic()
        report = await self._run_inner(
            spec, None, self._resolve_model(spec), execution_id=execution_id
        )
        report.agent_id = execution_id
        report.duration_ms = int((time.monotonic() - started) * 1000)
        logger.info("managed subagent returned id=%s ok=%s", execution_id, report.ok)
        return report

    async def _run_inner(
        self,
        spec: SubAgentSpec,
        parent_ctx: AgentContext | None,
        model: str,
        seed_messages: list[dict] | None = None,
        *,
        execution_id: str = "",
    ) -> SubAgentReport:
        from .runtime import AgentRuntime

        reg, missing = self._build_registry(spec)
        if missing:
            logger.warning("subagent allowlist missing tools=%s name=%s", missing, spec.name)
            return SubAgentReport(
                name=spec.name,
                ok=False,
                report="",
                error=f"missing tools not in parent registry: {', '.join(missing)}",
                team=spec.team,
            )

        parent_depth = int(getattr(self.parent_runtime, "_sub_graph_depth", 0) or 0)
        if parent_depth >= MAX_SUBAGENT_DEPTH:
            logger.warning(
                "subagent depth limit hit name=%s depth=%d max=%d",
                spec.name,
                parent_depth,
                MAX_SUBAGENT_DEPTH,
            )
            return SubAgentReport(
                name=spec.name,
                ok=False,
                report="",
                error=(
                    f"subagent nesting depth {parent_depth} >= "
                    f"MAX_SUBAGENT_DEPTH={MAX_SUBAGENT_DEPTH}"
                ),
                team=spec.team,
            )
        sub_ctx = self._build_sub_context(spec, parent_ctx, execution_id)
        # Issue #866: bounded tool-result ingress for member runs — one huge
        # terminal result re-sent every turn was the dominant token burn
        # (21k avg prompt/call over an 80-turn benchmark run).
        sub_ctx.tool_result_cap = 8000
        if seed_messages:
            base_len = len(sub_ctx.messages)
            sub_ctx.messages = list(seed_messages) + sub_ctx.messages[base_len:]
            logger.info("subagent resume seeded name=%s messages=%d", spec.name, len(seed_messages))
        self._inject_scoped_memory(spec, sub_ctx)
        seeded_count = len(sub_ctx.messages)
        self.last_seeded_count = seeded_count

        sub_runtime = AgentRuntime(
            llm_gateway=getattr(self.parent_runtime, "llm_gateway", None),
            tool_registry=reg,
            # #460 fix: max_turns caps LLM turns (node max_loop_iterations +
            # agent-loop counter). The graph-level iteration cap counts NODE
            # VISITS (start + llm + end + re-entries) — without headroom a
            # complete single-answer run exhausted the cap before the end
            # node ran and reported "Max iterations exceeded" as a failure.
            max_iterations=max(1, spec.max_turns) + 2,
            safety_gateway=getattr(self.parent_runtime, "safety_gateway", None),
            record_session=not execution_id,
        )
        # #389: explicit depth semantics — one subagent level only. Nested
        # SubAgentRunner calls hit the MAX_SUBAGENT_DEPTH guard above; the
        # sub-graph gate is additionally pinned past its own limit so a
        # subagent can never recurse through __sub_graph__ either.
        from ._runtime_helpers import _max_sub_graph_depth

        sub_runtime._sub_graph_depth = max(parent_depth + 1, _max_sub_graph_depth())
        if spec.auto_compact_window > 0:
            from .compactor import CompactionConfig, Compactor

            # Issue #866: thin retention for member runs. keep_recent_rounds=1
            # (kernel default 3 kept 3 huge benchmark rounds verbatim — a
            # compaction at 28.7k only reached 23.4k) and trigger_ratio=0.85
            # compacts before the heuristic warning threshold.
            sub_runtime.compactor = Compactor(
                config=CompactionConfig(
                    context_window=spec.auto_compact_window,
                    keep_recent_rounds=1,
                    trigger_ratio=0.85,
                ),
                llm_gateway=getattr(self.parent_runtime, "llm_gateway", None),
                memory_engine=getattr(self.parent_runtime, "memory_engine", None),
            )
            logger.info(
                "subagent compaction window name=%s window=%d keep_recent=1 trigger=0.85",
                spec.name,
                spec.auto_compact_window,
            )
        budget: TokenBudget | None = None
        if spec.budget_tokens > 0:
            budget = TokenBudget(max_tokens=spec.budget_tokens)
            # Issue #878: member budget_tokens is a workload guardrail —
            # meter it in RAW tokens (cache ignored). The cost metering
            # stays uncached-only (#863); without the raw cap an 88%-cache
            # run burned 1.43M raw tokens against a 400k budget.
            budget.raw_max_tokens = spec.budget_tokens
            sub_runtime._default_token_budget = budget

        graph = self._build_graph(spec, model)
        events: list[AgentEvent] = []
        async for event in sub_runtime.execute_graph(
            graph,
            spec.task,
            context=sub_ctx,
            token_budget=budget,
            max_iterations=max(1, spec.max_turns) + 2,
        ):
            events.append(event)
        self.last_events = events
        self.last_ctx = sub_ctx
        self.last_runtime = sub_runtime

        turns = sum(
            1
            for m in sub_ctx.messages[seeded_count:]
            if isinstance(m, dict) and m.get("role") == "assistant"
        )
        # Issue #866: report real spend — token_usage() collapses after
        # compaction dropped history (an 80-turn run reported 23k tokens).
        usage = sub_ctx.token_usage_cumulative()
        tokens_used = int(usage.get("total", 0))
        report_text = self._extract_report_text(sub_ctx, seeded_count)
        error_text = sub_ctx.error
        ok = not error_text
        # #887: a budget stop used to return ok=True with report_len=0 —
        # the harness classified the dispatch as "capped", the lead learned
        # only "it failed", and partial work stayed invisible. A budget stop
        # is a partial completion: recover a checkpoint report from the
        # in-memory transcript before returning.
        budget_capped = budget is not None and any(
            e.type == AgentEventType.TOKEN_BUDGET_EXCEEDED for e in events
        )
        if budget_capped:
            ok = True
            logger.info(
                "subagent stopped by token budget name=%s spent=%d cap=%d",
                spec.name,
                budget.spent_tokens,
                budget.max_tokens,
            )
        partial = (
            str(getattr(sub_ctx, "stop_reason", "") or "") == "max_iterations" or budget_capped
        )
        if partial and not report_text:
            # #640: a run that exhausted its budget after writing
            # deliverables to disk still loses its report — reserve one
            # tool-free turn to emit it from workspace state.
            recovered = await self._reserve_report_turn(spec, sub_ctx)
            if recovered:
                report_text = recovered
        if partial:
            logger.warning(
                "subagent hit max_turns name=%s turns=%d max=%d, output marked partial",
                spec.name,
                turns,
                spec.max_turns,
            )
            # #636: make "budget exhausted mid-work" distinguishable from a
            # content failure at the consumer — bare "Max iterations
            # exceeded" hid turns/tokens/report emptiness.
            if error_text == "Max iterations exceeded":
                error_text = (
                    f"Max iterations exceeded after {turns}/{spec.max_turns} turns "
                    f"({tokens_used} tokens, report_len={len(report_text)}) — "
                    "budget exhausted mid-work, not a content failure; "
                    "raise the agent's max_iterations or fix a turn-burning loop"
                )
        warning = ""
        if partial and len(report_text) >= _REPORT_ONLY_MIN_CHARS:
            # #643: turn-exhaustion with a substantive report is a
            # report-only completion — the deliverable exists and is
            # described in the transcript; judging it failed discards
            # finished work. Keep partial=True and attach a visible
            # warning so operators can tell this from a clean finish.
            ok = True
            error_text = ""
            warning = (
                "report-only completion after token budget stop"
                if budget_capped
                else "max turns reached, report-only completion"
            )
            logger.info(
                "subagent report-only completion name=%s turns=%d report_len=%d",
                spec.name,
                turns,
                len(report_text),
            )
        elif budget_capped:
            # #887: budget stop with a short/absent report still needs a
            # visible marker — the lead's verdict reads only the summary.
            warning = (
                f"stopped by token budget at turn {turns}/{spec.max_turns} "
                f"({tokens_used} tokens, report_len={len(report_text)})"
            )
        if budget_capped and not report_text:
            # #887: last-resort checkpoint skeleton — never return a bare
            # empty report on a budget stop; the cap numbers themselves are
            # actionable ("next step: raise budget_tokens or resume").
            report_text = (
                f"[checkpoint] stopped by token budget: spent {tokens_used}/"
                f"{spec.budget_tokens} tokens over {turns} turns; no final "
                "report was produced. Partial progress is in the run "
                "transcript; raise budget_tokens or resume the run to continue."
            )
            logger.info(
                "subagent budget checkpoint report name=%s report_len=%d",
                spec.name,
                len(report_text),
            )
        logger.info(
            "subagent run done name=%s ok=%s turns=%d tokens=%d report_len=%d partial=%s",
            spec.name,
            ok,
            turns,
            tokens_used,
            len(report_text),
            partial,
        )
        return SubAgentReport(
            name=spec.name,
            ok=ok,
            report=report_text,
            turns=turns,
            tokens_used=tokens_used,
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            error=error_text,
            team=spec.team,
            partial=partial,
            warning=warning,
        )

    async def _reserve_report_turn(self, spec: SubAgentSpec, sub_ctx: AgentContext) -> str:
        # #640: on max_iterations with an empty report, spend one final
        # tool-free LLM turn so disk deliverables are not lost to the
        # consumer. Best-effort: any failure returns "" and the run stays
        # partial-with-empty-report as before.
        gateway = getattr(self.parent_runtime, "llm_gateway", None)
        if gateway is None:
            logger.warning("subagent reserve report turn skipped name=%s: no gateway", spec.name)
            return ""
        instruction = (
            "Your turn budget is exhausted. Do NOT use any tools. From the "
            "conversation above and the files you already wrote, produce the "
            "final report now: what was delivered, the file paths, and any "
            "remaining gaps. Plain text only — this is the only report the "
            "consumer will receive."
        )
        messages = list(sub_ctx.messages) + [{"role": "user", "content": instruction}]
        try:
            from ._runtime_nodes import _llm_call_timeout

            resp = await asyncio.wait_for(
                gateway.chat(messages=messages, model=spec.model, max_tokens=2048, temperature=0.2),
                timeout=_llm_call_timeout(),
            )
        except Exception as e:
            logger.warning("subagent reserve report turn failed name=%s: %s", spec.name, e)
            return ""
        content = str(getattr(resp, "content", "") or "").strip()
        if content:
            sub_ctx.messages.append({"role": "assistant", "content": content})
            logger.info(
                "subagent reserve report turn name=%s report_len=%d", spec.name, len(content)
            )
        return content

    async def resume(
        self,
        agent_id: str,
        task: str = "",
        parent_ctx: AgentContext | None = None,
        max_turns: int = 0,
    ) -> SubAgentReport | None:
        record = self.transcripts().get(agent_id)
        if record is None:
            logger.warning("subagent resume missing transcript agent_id=%s", agent_id)
            return None
        spec_data = dict(record.get("spec") or {})
        if not spec_data:
            logger.warning("subagent resume has no spec agent_id=%s", agent_id)
            return None
        spec = SubAgentSpec.from_dict(spec_data)
        spec.task = task or str(record.get("task") or "")
        if max_turns > 0:
            spec.max_turns = int(max_turns)
        history = [m for m in record.get("messages") or [] if isinstance(m, dict)]
        if spec.task:
            history.append({"role": "user", "content": spec.task})
        logger.info(
            "subagent resume agent_id=%s name=%s history=%d", agent_id, spec.name, len(history)
        )
        return await self.run(
            spec,
            parent_ctx,
            agent_id=agent_id,
            seed_messages=history,
        )
