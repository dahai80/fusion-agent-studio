import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from agent_runtime.graph import AgentGraph, NodeConfig
from agent_runtime.runtime import AgentRuntime
from server.fusion_mlx_client import LLMResponse
from tools.base import BaseTool
from tools.registry import ToolRegistry

HINT_FRAGMENT = "Do not stop after the first call"


class _EchoTool(BaseTool):
    name = "echo_probe"
    description = "Echo probe tool for hint injection tests"
    parameters = {}

    async def execute(self, **kwargs) -> str:
        return "ok"


class CapturingClient:
    def __init__(self):
        self.calls = []

    async def chat(self, model, messages, tools=None, **kwargs):
        self.calls.append(list(messages))
        return LLMResponse(content="ok", tool_calls=[], usage={})


async def _run(registry: ToolRegistry) -> CapturingClient:
    os.environ["FUSION_PROJECT_CONTEXT"] = "0"
    try:
        client = CapturingClient()
        runtime = AgentRuntime(mlx_client=client, tool_registry=registry)
        graph = AgentGraph(name="hint")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "llm",
            NodeConfig(type="llm", label="LLM", model="m", system_prompt="You plan tool chains."),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "llm")
        graph.add_edge("llm", "end")
        async for _ in runtime.execute_graph(graph, "plan a multi-step task"):
            pass
        return client
    finally:
        os.environ.pop("FUSION_PROJECT_CONTEXT", None)


@pytest.mark.asyncio
async def test_tool_chain_hint_in_system_head_when_tools_present():
    registry = ToolRegistry()
    registry.register(_EchoTool())
    client = await _run(registry)
    assert len(client.calls) == 1
    head = client.calls[0][0]
    assert head["role"] == "system"
    assert HINT_FRAGMENT in head["content"]
    assert "List ALL tool calls" in head["content"]


@pytest.mark.asyncio
async def test_no_tool_chain_hint_without_tools():
    client = await _run(ToolRegistry())
    assert len(client.calls) == 1
    head = client.calls[0][0]
    assert HINT_FRAGMENT not in head["content"]
