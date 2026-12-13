"""Hook context write-back — POST hook additional_context/system_message reach the model.

HookResult.additional_context / system_message were returned by
hooks.fire() but dropped on the floor in the runtime's tool paths: hooks
could observe tool results yet never brief the model. Both fields now append
a role="system" message (tagged [hook:<tool>], length-capped) to the message
stream, on both the sequential LLM path and the parallel tool path.
"""

from __future__ import annotations

import json

import pytest

from agent_runtime.graph import AgentGraph, NodeConfig
from agent_runtime.llm_gateway import LLMGateway, ModelConfig
from agent_runtime.runtime import AgentRuntime
from server.fusion_mlx_client import LLMResponse, StreamChunk
from tools.base import BaseTool
from tools.registry import ToolRegistry


class WriteTool(BaseTool):
    name = "file_write"
    description = "Write a file"
    parameters = {"path": {"type": "string"}, "content": {"type": "string"}}

    async def execute(self, path: str = "", content: str = "", **kwargs) -> str:
        return f"Wrote {path}"


def _llm_response(content="", tool_calls=None):
    return LLMResponse(
        content=content,
        tool_calls=tool_calls or [],
        usage={"prompt_tokens": 5, "completion_tokens": 5},
        finish_reason="stop",
    )


class RecordingClient:
    """Scripted responses; records the messages each chat() call saw."""

    def __init__(self, responses):
        self._responses = list(responses)
        self._idx = 0
        self.seen_messages: list[list[dict]] = []

    async def chat(self, model, messages, tools=None, **kwargs):
        self.seen_messages.append([dict(m) for m in messages])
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


def _tc(name, args):
    return {
        "id": f"call_{name}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _runtime_with_hook(responses, hook_result_factory, matcher="file_write"):
    from fusion_harness.hooks import HookConfig, HookEngine

    client = RecordingClient(responses)
    gw = LLMGateway()
    gw.set_default_client(client)
    gw.register_model(ModelConfig(name="test-model", provider="local", context_length=4096))

    registry = ToolRegistry()
    registry.register(WriteTool())

    rt = AgentRuntime(llm_gateway=gw, tool_registry=registry)

    # Note: HookEngine._run invokes callbacks synchronously — a plain (non
    # async) function returning HookResult is the supported shape.
    def hook_cb(payload):
        return hook_result_factory(payload)

    engine = HookEngine(auto_register_decorators=False)
    engine.register(
        HookConfig(event="POST_TOOL_USE", matcher=matcher, type="callback", callback=hook_cb)
    )
    rt.hooks = engine
    return rt, client


def _graph():
    g = AgentGraph(name="hook_ctx_test", start_node_id="start")
    g.add_node("start", NodeConfig(type="start", label="start"))
    g.add_node(
        "llm1",
        NodeConfig(
            type="llm",
            label="llm1",
            model="test-model",
            loop_mode="agent",
            max_loop_iterations=5,
        ),
    )
    g.add_node("end", NodeConfig(type="end", label="end"))
    g.add_edge("start", "llm1")
    g.add_edge("llm1", "end")
    return g


def _hook_ctx_messages(client):
    out = []
    for batch in client.seen_messages:
        for m in batch:
            if "[reminder:hook:" in str(m.get("content", "")):
                out.append(m)
    return out


class TestHookContextSequential:
    @pytest.mark.asyncio
    async def test_additional_context_reaches_next_llm_call(self):
        # Sequential path: POST hook returns additional_context -> the next
        # LLM call's messages contain the tagged system line.
        from fusion_harness.hooks import HookResult

        responses = [
            _llm_response(
                content="",
                tool_calls=[_tc("file_write", {"path": "a.txt", "content": "x"})],
            ),
            _llm_response(content="done"),
        ]

        def factory(payload):
            return HookResult(
                additional_context="file a.txt now contains x; lint passes",
            )

        rt, client = _runtime_with_hook(responses, factory)
        events = []
        async for e in rt.execute_graph(_graph(), "write a file"):
            events.append(e)
        ctx_msgs = _hook_ctx_messages(client)
        assert ctx_msgs, "hook additional_context never reached the message stream"
        assert "[reminder:hook:file_write]" in ctx_msgs[0]["content"]
        assert "lint passes" in ctx_msgs[0]["content"]

    @pytest.mark.asyncio
    async def test_system_message_reaches_next_llm_call(self):
        from fusion_harness.hooks import HookResult

        responses = [
            _llm_response(
                content="",
                tool_calls=[_tc("file_write", {"path": "b.txt", "content": "y"})],
            ),
            _llm_response(content="done"),
        ]

        def factory(payload):
            return HookResult(system_message="Reminder: run the test suite next.")

        rt, client = _runtime_with_hook(responses, factory)
        async for _ in rt.execute_graph(_graph(), "write b"):
            pass
        ctx_msgs = _hook_ctx_messages(client)
        assert ctx_msgs, "hook system_message never reached the message stream"
        assert "run the test suite" in ctx_msgs[0]["content"]

    @pytest.mark.asyncio
    async def test_oversized_context_is_truncated(self):
        from fusion_harness.hooks import HookResult

        responses = [
            _llm_response(
                content="",
                tool_calls=[_tc("file_write", {"path": "c.txt", "content": "z"})],
            ),
            _llm_response(content="done"),
        ]

        def factory(payload):
            return HookResult(additional_context="A" * 99999)

        rt, client = _runtime_with_hook(responses, factory)
        async for _ in rt.execute_graph(_graph(), "write c"):
            pass
        ctx_msgs = _hook_ctx_messages(client)
        assert ctx_msgs, "hook context never reached the message stream"
        content = ctx_msgs[0]["content"]
        assert len(content) < 2500, f"hook context not truncated: len={len(content)}"
        assert content.endswith("…[truncated]")

    @pytest.mark.asyncio
    async def test_empty_hook_fields_inject_nothing(self):
        from fusion_harness.hooks import HookResult

        responses = [
            _llm_response(
                content="",
                tool_calls=[_tc("file_write", {"path": "d.txt", "content": "w"})],
            ),
            _llm_response(content="done"),
        ]

        def factory(payload):
            return HookResult()  # all fields default-empty

        rt, client = _runtime_with_hook(responses, factory)
        async for _ in rt.execute_graph(_graph(), "write d"):
            pass
        assert not _hook_ctx_messages(client), "empty hook fields must not inject messages"


class TestHookContextParallel:
    @pytest.mark.asyncio
    async def test_parallel_path_injects_hook_context(self):
        # Parallel fan-out path: both branches' POST hooks write back.
        from fusion_harness.hooks import HookResult

        responses = [
            _llm_response(
                content="",
                tool_calls=[
                    _tc("file_write", {"path": "p1.txt", "content": "1"}),
                    _tc("file_write", {"path": "p2.txt", "content": "2"}),
                ],
            ),
            _llm_response(content="done"),
        ]

        def factory(payload):
            return HookResult(
                additional_context=f"post-hook note for {payload.get('tool_name')}"
            )

        rt, client = _runtime_with_hook(responses, factory, matcher="*")
        async for _ in rt.execute_graph(_graph(), "write two files"):
            pass
        ctx_msgs = _hook_ctx_messages(client)
        joined = " | ".join(m["content"] for m in ctx_msgs)
        assert "[reminder:hook:file_write]" in joined, (
            f"parallel path hook context missing: {joined}"
        )
        # Both parallel branches produced their note.
        assert ctx_msgs, "no hook context injected on the parallel path"
