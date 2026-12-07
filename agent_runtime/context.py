"""Agent context — manages conversation history, state, and events during execution."""

from __future__ import annotations

import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)


def _context_max_messages() -> int:
    # Audit P1-11/A-8: soft cap on context messages. Default 0 = unlimited
    # (backwards compatible for short local sessions).
    # Setting FUSION_CONTEXT_MAX_MESSAGES to a positive number trims the
    # oldest non-system messages to prevent OOM.
    try:
        return max(0, int(os.environ.get("FUSION_CONTEXT_MAX_MESSAGES", "0")))
    except ValueError:
        return 0


def _context_max_events() -> int:
    # Audit P1-11/A-8: soft cap on the event buffer. Default 0 = unlimited.
    try:
        return max(0, int(os.environ.get("FUSION_CONTEXT_MAX_EVENTS", "0")))
    except ValueError:
        return 0


class AgentEventType(str, Enum):
    """Types of events emitted during agent execution."""

    THINK = "think"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    RESULT = "result"
    ERROR = "error"
    START = "start"
    END = "end"
    TOKEN = "token"
    THINKING_TOKEN = "thinking_token"
    TOOL_CALL_START = "tool_call_start"
    TOOL_CALL_END = "tool_call_end"
    SAFETY_APPROVAL = "safety_approval"
    SAFETY_TIMEOUT = "safety_timeout"
    CHECKPOINT = "checkpoint"
    VERIFY = "verify"
    TOKEN_BUDGET_EXCEEDED = "token_budget_exceeded"
    # E1: session-level run budget (tokens/cost/wall) exceeded — parkable
    # usage_limit-class stop, fires run.budget_reached webhook.
    BUDGET_REACHED = "budget_reached"
    RETRY = "retry"
    RETRY_SUCCESS = "retry_success"
    # C6 plan-as-mode: emitted when exit_plan_mode transitions read-only
    # explore -> execution (plan_mode flipped off).
    PLAN_MODE_EXIT = "plan_mode_exit"
    # C6 plan-as-mode: emitted when planner node blocks awaiting approval.
    PLAN_APPROVAL = "plan_approval"


@dataclass
class AgentEvent:
    """A single event emitted during agent execution."""

    type: AgentEventType
    content: str = ""
    name: str = ""
    args: dict = field(default_factory=dict)
    node_id: str = ""
    timestamp: float = 0.0
    metadata: dict = field(default_factory=dict)
    # #497: event tree linkage. Empty = unlinked (flat-stream consumers
    # ignore both fields; the runtime stamps them on every yielded event).
    event_id: str = ""
    parent_id: str = ""

    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = time.time()

    def to_dict(self) -> dict:
        return {
            "type": self.type.value,
            "content": self.content,
            "name": self.name,
            "args": self.args,
            "node_id": self.node_id,
            "timestamp": self.timestamp,
            "metadata": self.metadata,
            "event_id": self.event_id,
            "parent_id": self.parent_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> AgentEvent:
        return cls(
            type=AgentEventType(data["type"]),
            content=data.get("content", ""),
            name=data.get("name", ""),
            args=data.get("args", {}),
            node_id=data.get("node_id", ""),
            timestamp=data.get("timestamp", 0.0),
            metadata=data.get("metadata", {}),
            event_id=data.get("event_id", ""),
            parent_id=data.get("parent_id", ""),
        )


@dataclass
class AgentContext:
    """Conversation context and state for an agent execution session."""

    agent_id: str = ""
    session_id: str = ""
    # N8 #391: graph identity for graph-level token budget accounting.
    graph_id: str = ""
    # M3-1 issue#322: role-based tool filtering. "all" = see every tool (default).
    role: str = "all"
    messages: list[dict] = field(default_factory=list)
    events: list[AgentEvent] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    current_node_id: str = ""
    iteration_count: int = 0
    max_iterations: int = 25
    artifact_turn_count: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0
    error: str = ""
    # N7 (#344): terminal stop reason — end_turn | budget_exceeded |
    # max_iterations | error | cancelled. Aligned across runtime, END
    # event metadata, background execution payloads, and task writeback.
    stop_reason: str = ""
    # Audit A-1 Tier2: per-exec state moved out of the singleton so
    # concurrent executions never clobber each other.
    # C6 plan-as-mode: read-only explore gate, per-exec.
    plan_mode: bool = False
    # Consecutive tool_call chain depth counter (guards against LLM infinite
    # tool self-calls), per-exec.
    tool_call_chain_count: int = 0
    # Audit A-2/A-1 Tier3: per-exec variable space. Top-level exec copies the
    # runtime seed snapshot (isolated, not shared); child runtimes copy again
    # (existing sub_vars pattern). Holds a VariableManager instance (not a
    # bare dict), preserving interpolate/nested/coerce.
    variables: Any = None
    # Audit P0-1/P1-1: per-exec tool config. The daemon builds it into ctx
    # instead of writing singleton rt.tool_configs (concurrent agent X config
    # overwriting Y). runtime._merge_tool_config_defaults prefers
    # ctx.tool_configs, falling back to the singleton when absent.
    tool_configs: dict = field(default_factory=dict)
    # Audit P3-1: per-exec consecutive checkpoint failure counter (was the
    # rt._checkpoint_fail_count singleton, where concurrent executions
    # clobbered each other and misjudged the threshold). _save_checkpoint
    # reads/writes the ctx version.
    checkpoint_fail_count: int = 0
    # #482: per-exec persona declarations (rules/memory_scope/skills),
    # populated by runtime._resolve_persona_declarations from the persona
    # layer stack, consumed by PersonaScopedFunnel. per-ctx Audit A-1
    # pattern; never lands on the singleton.
    persona_declarations: dict = field(default_factory=dict)
    # #697 P9: hit provenance per run — which memory/skill assets fired
    # during execution, so eval can attribute quality deltas to the asset
    # that fired. Shape: {"memory_hits": [..], "skill_hits": [..]}.
    hit_provenance: dict = field(default_factory=dict)
    # Issue #866: cumulative per-run spend, updated in add_message from each
    # message's usage payload. token_usage() recomputes from surviving
    # messages and collapses after compaction drops history — the cumulative
    # counter never shrinks, so budgets and run reports reflect real spend.
    cumulative_usage: dict = field(default_factory=dict)

    def __post_init__(self):
        if not self.session_id:
            self.session_id = uuid.uuid4().hex[:16]

    def add_message(
        self,
        role: str,
        content: str,
        tool_calls: list | None = None,
        tool_call_id: str = "",
        usage: dict | None = None,
        is_error: bool | None = None,
    ) -> None:
        msg = {"role": role, "content": content}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        if tool_call_id:
            msg["tool_call_id"] = tool_call_id
        # R-10: pass usage through to the message; token_usage() aggregation
        # uses it to fill token_budget. Previously streaming chunk.get("usage")
        # was always falsy (gateway does not forward it) and add_message did
        # not accept usage, so streaming/non-streaming
        # token_budget.record_usage always read empty. Both paths now pass usage.
        if usage:
            # Issue #866: cumulative spend never shrinks (token_usage()
            # recomputes from surviving messages and collapses after
            # compaction dropped history). A malformed payload is dropped
            # entirely — token_usage() sums msg["usage"] with plain + and a
            # string value would crash every later aggregation.
            try:
                cu = self.cumulative_usage
                cu["prompt_tokens"] = int(cu.get("prompt_tokens", 0)) + int(
                    usage.get("prompt_tokens", 0) or 0
                )
                cu["completion_tokens"] = int(cu.get("completion_tokens", 0)) + int(
                    usage.get("completion_tokens", 0) or 0
                )
                # Issue #863 item 2: track cached prompt tokens so budgets
                # meter the uncached remainder (provider prefix cache).
                det = usage.get("prompt_tokens_details")
                cached = (
                    int(det.get("cached_tokens", 0) or 0)
                    if isinstance(det, dict)
                    else int(usage.get("cached_tokens", 0) or 0)
                )
                cu["cached_tokens"] = int(cu.get("cached_tokens", 0)) + cached
                cu["calls"] = int(cu.get("calls", 0)) + 1
                msg["usage"] = usage
            except (TypeError, ValueError):
                logger.warning("dropping malformed usage payload: %r", usage)
        # Issue #866: bounded tool-result ingress. A single terminal tool
        # result (benchmark stdout, log dump) can be tens of KB and re-sent
        # on every subsequent LLM call — measured 21k avg prompt/call on an
        # 80-turn member run (1.7M tokens total). Contexts may opt in via
        # the tool_result_cap attribute (chars); 0/absent = unchanged.
        cap = int(getattr(self, "tool_result_cap", 0) or 0)
        if role == "tool" and cap > 0 and len(content) > cap:
            head = int(cap * 0.7)
            tail = cap - head
            dropped = len(content) - cap
            content = (
                content[:head]
                + "\n...[tool result truncated: %d chars dropped; re-read narrowly if needed]...\n" % dropped
                + (content[-tail:] if tail > 0 else "")
            )
        msg["content"] = content
        self.messages.append(msg)
        # #4 (fusion-harness): durable session event log — message and
        # tool_result/tool_error events ride the single add_message
        # chokepoint; failures never break the run.
        _selog = getattr(self, "session_event_log", None)
        if _selog is not None:
            try:
                if role == "tool":
                    if is_error is None:
                        _ok = not str(content).startswith(
                            ("Error:", "Blocked by", "SafetyGateway blocked")
                        )
                    else:
                        _ok = not is_error
                    _selog.append(
                        "tool_result" if _ok else "tool_error",
                        {
                            "call_id": tool_call_id,
                            "ok": _ok,
                            "preview": str(content)[:500],
                        },
                    )
                else:
                    _selog.append(
                        "message",
                        {"role": role, "content": str(content)[:2000]},
                    )
            except Exception as _e:
                logger.warning("session event log append failed: %s", _e)
        # Audit P1-11/A-8: message soft cap. Over the cap, trim the oldest
        # non-system messages (system context is kept) to prevent unbounded
        # OOM growth in long sessions. Default 0 = unlimited.
        cap = _context_max_messages()
        if cap > 0 and len(self.messages) > cap:
            kept = [m for m in self.messages if isinstance(m, dict) and m.get("role") == "system"]
            non_sys = [
                m for m in self.messages if not (isinstance(m, dict) and m.get("role") == "system")
            ]
            overflow = len(non_sys) - max(0, cap - len(kept))
            if overflow > 0:
                trimmed = non_sys[overflow:]
                self.messages = kept + trimmed
                logger.info("context messages trimmed: dropped %d oldest (cap=%d)", overflow, cap)

    def add_event(self, event: AgentEvent) -> None:
        self.events.append(event)
        # Audit P1-11/A-8: event buffer soft cap. Drop oldest over the cap to
        # prevent unbounded telemetry/event accumulation.
        cap = _context_max_events()
        if cap > 0 and len(self.events) > cap:
            overflow = len(self.events) - cap
            self.events = self.events[overflow:]
            logger.debug("context events trimmed: dropped %d oldest (cap=%d)", overflow, cap)

    def is_complete(self) -> bool:
        return bool(self.finished_at) or bool(self.error)

    def is_max_iterations_reached(self) -> bool:
        return self.iteration_count >= self.max_iterations

    def elapsed_seconds(self) -> float:
        if not self.started_at:
            return 0.0
        end = self.finished_at or time.time()
        return end - self.started_at

    def token_usage_cumulative(self) -> dict:
        """Issue #866: real per-run spend — never shrinks on compaction.
        Falls back to token_usage() when no usage payload was ever seen."""
        cu = self.cumulative_usage or {}
        if not cu.get("calls"):
            return self.token_usage()
        prompt = int(cu.get("prompt_tokens", 0))
        completion = int(cu.get("completion_tokens", 0))
        return {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "reasoning_tokens": 0,
            "cached_tokens": int(cu.get("cached_tokens", 0)),
            "total": prompt + completion,
        }

    def token_usage(self) -> dict:
        """Aggregate token usage from all messages."""
        prompt = 0
        completion = 0
        reasoning = 0
        for msg in self.messages:
            usage = msg.get("usage", {}) if isinstance(msg, dict) else {}
            prompt += usage.get("prompt_tokens", 0)
            completion += usage.get("completion_tokens", 0)
            # #483: reasoning split — flat `reasoning_tokens` (mlx-lm/gateway)
            # or OpenAI `completion_tokens_details.reasoning_tokens`.
            details = usage.get("completion_tokens_details")
            reasoning += usage.get("reasoning_tokens", 0) or (
                details.get("reasoning_tokens", 0) if isinstance(details, dict) else 0
            )
        return {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "reasoning_tokens": reasoning,
            "total": prompt + completion,
        }

    def to_dict(self) -> dict:
        # Audit A-1 Tier3: variables serialize via the to_dict snapshot
        # (VariableManager).
        var_snapshot = {}
        vm = self.variables
        if vm is not None and hasattr(vm, "to_dict"):
            try:
                var_snapshot = vm.to_dict()
            except Exception:
                var_snapshot = {}
        return {
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "graph_id": self.graph_id,
            "messages": self.messages,
            "events": [e.to_dict() for e in self.events],
            "metadata": self.metadata,
            "current_node_id": self.current_node_id,
            "iteration_count": self.iteration_count,
            "max_iterations": self.max_iterations,
            "artifact_turn_count": self.artifact_turn_count,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "stop_reason": self.stop_reason,
            "plan_mode": self.plan_mode,
            "tool_call_chain_count": self.tool_call_chain_count,
            "variables": var_snapshot,
        }

    @classmethod
    def from_dict(cls, data: dict) -> AgentContext:
        events = [AgentEvent.from_dict(e) for e in data.get("events", [])]
        ctx = cls(
            agent_id=data.get("agent_id", ""),
            session_id=data.get("session_id", ""),
            graph_id=data.get("graph_id", ""),
            messages=data.get("messages", []),
            events=events,
            metadata=data.get("metadata", {}),
            current_node_id=data.get("current_node_id", ""),
            iteration_count=data.get("iteration_count", 0),
            max_iterations=data.get("max_iterations", 25),
            artifact_turn_count=data.get("artifact_turn_count", 0),
            started_at=data.get("started_at", 0.0),
            finished_at=data.get("finished_at", 0.0),
            error=data.get("error", ""),
            stop_reason=data.get("stop_reason", ""),
            plan_mode=data.get("plan_mode", False),
            tool_call_chain_count=data.get("tool_call_chain_count", 0),
        )
        # Audit A-1 Tier3: deserialization rebuilds VariableManager from the
        # loaded snapshot.
        var_snapshot = data.get("variables", {})
        if var_snapshot:
            try:
                from .variable_manager import VariableManager

                vm = VariableManager()
                vm.load_from(var_snapshot if isinstance(var_snapshot, dict) else {})
                ctx.variables = vm
            except Exception:
                pass
        return ctx
