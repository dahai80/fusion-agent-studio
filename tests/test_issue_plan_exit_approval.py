"""Plan-exit HiTL — exit_plan_mode can no longer self-approve the plan->execution flip.

Previously the sentinel handler trusted the tool result verbatim
(_runtime_nodes.py): the LLM called exit_plan_mode and plan_mode flipped off
with a hardcoded "Plan approved" — no human ever approved anything, and write
tools unlocked. Now the sentinel parks on a future resolved only by
planner.approve_plan_exit / planner.reject_plan_exit; rejection/timeout keeps
the run in read-only plan mode with the rejection fed back as the tool result.
Legacy self-approve: FUSION_PLAN_EXIT_APPROVAL=0.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from agent_runtime.context import AgentEventType
from agent_runtime.graph import AgentGraph, NodeConfig
from agent_runtime.llm_gateway import LLMGateway, ModelConfig
from agent_runtime.runtime import AgentRuntime
from server.fusion_mlx_client import LLMResponse, StreamChunk
from tools.base import BaseTool
from tools.plan_tools import ExitPlanModeTool
from tools.registry import ToolRegistry


class WriteTool(BaseTool):
    name = "file_write"
    description = "Write file (blocked in plan mode)"
    parameters = {"path": {"type": "string"}, "content": {"type": "string"}}

    async def execute(self, path: str = "", content: str = "", **kwargs) -> str:
        return f"Wrote {path}"


class ReadTool(BaseTool):
    name = "file_read"
    description = "Read file (allowed in plan mode)"
    parameters = {"path": {"type": "string"}}

    async def execute(self, path: str = "", **kwargs) -> str:
        return f"Content of {path}"


def _llm_response(content="", tool_calls=None):
    return LLMResponse(
        content=content,
        tool_calls=tool_calls or [],
        usage={"prompt_tokens": 5, "completion_tokens": 5},
        finish_reason="stop",
    )


class ToolCallClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self._idx = 0

    async def chat(self, model, messages, tools=None, **kwargs):
        if self._idx < len(self._responses):
            resp = self._responses[self._idx]
            self._idx += 1
            return resp
        return _llm_response(content="done")

    async def chat_stream(self, messages, model="", **kwargs):
        content = ""
        if self._idx < len(self._responses):
            resp = self._responses[self._idx]
            self._idx += 1
            content = resp.content or ""
        yield StreamChunk(delta_content=content, delta_tool_calls=[], finish_reason="stop")

    async def embeddings(self, model, input, **kwargs):
        if isinstance(input, str):
            return [[0.1] * 8]
        return [[0.1] * 8 for _ in input]


def _make_registry():
    r = ToolRegistry()
    r.register(WriteTool())
    r.register(ReadTool())
    r.register(ExitPlanModeTool())
    return r


def _make_runtime(responses):
    client = ToolCallClient(responses)
    gw = LLMGateway()
    gw.set_default_client(client)
    gw.register_model(ModelConfig(name="test-model", provider="local", context_length=4096))
    return AgentRuntime(llm_gateway=gw, tool_registry=_make_registry())


def _tc(name, args):
    return {
        "id": f"call_{name}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _plan_graph():
    g = AgentGraph(name="plan_exit_test", start_node_id="start", plan_mode=True)
    g.add_node("start", NodeConfig(type="start", label="start"))
    g.add_node(
        "llm1",
        NodeConfig(
            type="llm",
            label="llm1",
            model="test-model",
            loop_mode="agent",
            max_loop_iterations=10,
        ),
    )
    g.add_node("end", NodeConfig(type="end", label="end"))
    g.add_edge("start", "llm1")
    g.add_edge("llm1", "end")
    return g


async def _wait_for_exit_future(rt, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if rt._plan_exit_futures:
            (exit_id,) = rt._plan_exit_futures.keys()
            return exit_id
        await asyncio.sleep(0.02)
    raise AssertionError("plan-exit future was never registered")


class TestPlanExitApproval:
    @pytest.mark.asyncio
    async def test_approved_flip(self):
        # Operator approves -> plan_mode flips, write tool runs afterwards.
        responses = [
            _llm_response(
                content="",
                tool_calls=[_tc("exit_plan_mode", {"plan": "Step 1: write file"})],
            ),
            _llm_response(
                content="",
                tool_calls=[_tc("file_write", {"path": "b.txt", "content": "y"})],
            ),
            _llm_response(content="done"),
        ]
        rt = _make_runtime(responses)
        g = _plan_graph()

        async def run_graph():
            events = []
            async for e in rt.execute_graph(g, "plan then write"):
                events.append(e)
            return events

        task = asyncio.create_task(run_graph())
        exit_id = await _wait_for_exit_future(rt)
        assert rt.approve_plan_exit(exit_id)
        events = await task
        exits = [e for e in events if e.type == AgentEventType.PLAN_MODE_EXIT]
        actions = [e.metadata.get("action") for e in exits]
        assert actions == ["pending_approval", "approved"], actions
        assert exits[0].metadata.get("plan_mode") is True
        assert exits[1].metadata.get("plan_mode") is False
        writes = [
            e for e in events if e.type == AgentEventType.TOOL_RESULT and "Wrote b.txt" in e.content
        ]
        assert writes, "write tool did not execute after approved exit"

    @pytest.mark.asyncio
    async def test_rejected_stays_in_plan_mode(self):
        # Operator rejects -> run stays in plan_mode, LLM sees the rejection
        # as the tool result, a subsequent write attempt stays blocked.
        responses = [
            _llm_response(
                content="",
                tool_calls=[_tc("exit_plan_mode", {"plan": "Step 1: write file"})],
            ),
            _llm_response(
                content="",
                tool_calls=[_tc("file_write", {"path": "c.txt", "content": "z"})],
            ),
            _llm_response(content="ok, refining plan"),
        ]
        rt = _make_runtime(responses)
        g = _plan_graph()

        async def run_graph():
            events = []
            async for e in rt.execute_graph(g, "plan then write"):
                events.append(e)
            return events

        task = asyncio.create_task(run_graph())
        exit_id = await _wait_for_exit_future(rt)
        assert rt.reject_plan_exit(exit_id)
        events = await task
        exits = [e for e in events if e.type == AgentEventType.PLAN_MODE_EXIT]
        actions = [e.metadata.get("action") for e in exits]
        assert "rejected" in actions, actions
        rejected = [e for e in exits if e.metadata.get("action") == "rejected"][0]
        assert rejected.metadata.get("plan_mode") is True
        # The rejection is fed back to the LLM as the tool result.
        assert "rejected" in rejected.content.lower()
        # Still in plan mode (read-only continues) — the write attempt must
        # be plan-mode blocked, never executed.
        blocked = [
            e
            for e in events
            if e.type == AgentEventType.TOOL_RESULT and e.metadata.get("plan_mode_blocked")
        ]
        assert blocked, "write tool was not blocked after rejected exit"

    @pytest.mark.asyncio
    async def test_timeout_stays_in_plan_mode(self, monkeypatch):
        # Timeout behaves like rejection: run stays read-only, no unlock.
        monkeypatch.setenv("FUSION_PLAN_EXIT_TIMEOUT", "0.2")
        responses = [
            _llm_response(
                content="",
                tool_calls=[_tc("exit_plan_mode", {"plan": "Step 1: write file"})],
            ),
            _llm_response(content="ok, waiting"),
        ]
        rt = _make_runtime(responses)
        assert rt._plan_exit_timeout == 0.2
        g = _plan_graph()
        events = []
        async for e in rt.execute_graph(g, "plan then wait"):
            events.append(e)
        exits = [e for e in events if e.type == AgentEventType.PLAN_MODE_EXIT]
        actions = [e.metadata.get("action") for e in exits]
        assert "timeout" in actions, actions
        timed_out = [e for e in exits if e.metadata.get("action") == "timeout"][0]
        assert timed_out.metadata.get("plan_mode") is True

    @pytest.mark.asyncio
    async def test_env_disable_restores_legacy_auto_approve(self, monkeypatch):
        # FUSION_PLAN_EXIT_APPROVAL=0 -> sentinel flips immediately (legacy).
        monkeypatch.setenv("FUSION_PLAN_EXIT_APPROVAL", "0")
        responses = [
            _llm_response(
                content="",
                tool_calls=[_tc("exit_plan_mode", {"plan": "Step 1: write file"})],
            ),
            _llm_response(
                content="",
                tool_calls=[_tc("file_write", {"path": "b.txt", "content": "y"})],
            ),
            _llm_response(content="done"),
        ]
        rt = _make_runtime(responses)
        g = _plan_graph()
        events = []
        async for e in rt.execute_graph(g, "plan then write"):
            events.append(e)
        exits = [e for e in events if e.type == AgentEventType.PLAN_MODE_EXIT]
        assert exits and exits[0].metadata.get("plan_mode") is False
        assert not rt._plan_exit_futures, "no future should be registered in legacy mode"
        writes = [
            e for e in events if e.type == AgentEventType.TOOL_RESULT and "Wrote b.txt" in e.content
        ]
        assert writes

    @pytest.mark.asyncio
    async def test_approve_unknown_id_is_false(self):
        rt = _make_runtime([])
        assert rt.approve_plan_exit("no-such-id") is False
        assert rt.reject_plan_exit("no-such-id") is False


class TestPlanExitRpcSurface:
    def test_bridge_allowlist_contains_plan_exit_methods(self):
        # The operator approve/reject must be reachable over the JSON-RPC
        # bridge (deny-by-default allowlist) and audited as mutating verbs.
        from agent_runtime import rpc_bridge

        assert "planner.approve_plan_exit" in rpc_bridge.WEB_RPC_ALLOWLIST
        assert "planner.reject_plan_exit" in rpc_bridge.WEB_RPC_ALLOWLIST

    def test_mutating_verbs_cover_plan_exit(self):
        from agent_runtime import rpc_bridge

        assert "approve_plan_exit" in rpc_bridge._MUTATING_VERBS
        assert "reject_plan_exit" in rpc_bridge._MUTATING_VERBS

    def test_dispatcher_registers_handlers(self):
        from agent_runtime.dispatchers.planner import PlannerDispatcher

        handlers = PlannerDispatcher({}).get_handlers()
        assert "planner.approve_plan_exit" in handlers
        assert "planner.reject_plan_exit" in handlers
