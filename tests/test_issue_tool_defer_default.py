"""Category-based deferred tool loading (P1-6).

Previously schemas deferred only past TOOLSEARCH_INLINE_LIMIT, by list
position — MCP inbound tools and per-agent capability tools (`bt_*`) rode
inline on every request as a pure per-request schema tax. They now defer by
category (schema recoverable via tool_search, tool still callable by name);
work-surface tools (file_/shell/git_/...) defer last when over the cap.
"""

from __future__ import annotations

import pytest

from agent_runtime import runtime as rt_mod
from agent_runtime.graph import AgentGraph, NodeConfig
from agent_runtime.llm_gateway import LLMGateway, ModelConfig
from agent_runtime.runtime import AgentRuntime
from server.fusion_mlx_client import LLMResponse, StreamChunk
from tools.base import BaseTool
from tools.registry import ToolRegistry


class _FakeTool(BaseTool):
    def __init__(self, name):
        self.name = name
        self.description = f"fake {name}"
        self.parameters = {"x": {"type": "string"}}

    async def execute(self, **kwargs):
        return "ok"


def _schema_names(rt):
    return [s["function"]["name"] for s in rt.tools.to_openai_schemas()]


class _RecordingClient:
    def __init__(self):
        self.last_tools = None

    async def chat(self, model, messages, tools=None, **kwargs):
        self.last_tools = tools or []
        return LLMResponse(
            content="done",
            tool_calls=[],
            usage={"prompt_tokens": 5, "completion_tokens": 5},
            finish_reason="stop",
        )

    async def chat_stream(self, messages, model="", **kwargs):
        yield StreamChunk(delta_content="done", delta_tool_calls=[], finish_reason="stop")

    async def embeddings(self, model, input, **kwargs):
        if isinstance(input, str):
            return [[0.1] * 8]
        return [[0.1] * 8 for _ in input]


def _runtime_with_tools(names):
    registry = ToolRegistry()
    for n in names:
        registry.register(_FakeTool(n))
    client = _RecordingClient()
    gw = LLMGateway()
    gw.set_default_client(client)
    gw.register_model(ModelConfig(name="test-model", provider="local", context_length=4096))
    rt = AgentRuntime(llm_gateway=gw, tool_registry=registry)
    return rt, client


def _llm_graph():
    g = AgentGraph(name="defer_test", start_node_id="start")
    g.add_node("start", NodeConfig(type="start", label="start"))
    g.add_node("llm1", NodeConfig(type="llm", label="llm1", model="test-model"))
    g.add_node("end", NodeConfig(type="end", label="end"))
    g.add_edge("start", "llm1")
    g.add_edge("llm1", "end")
    return g


async def _run(rt):
    async for _ in rt.execute_graph(_llm_graph(), "go"):
        pass


class TestCategoryDeferral:
    @pytest.mark.asyncio
    async def test_mcp_and_capability_tools_defer_by_default(self):
        names = (
            ["file_read", "terminal"]
            + [f"mcp_srv{i}_tool" for i in range(10)]
            + [f"bt_ab12cd34_cap{i}" for i in range(10)]
        )
        rt, client = await self._run_with(names)
        inline = {t["function"]["name"] for t in client.last_tools}
        assert "file_read" in inline and "terminal" in inline
        assert not any(n.startswith("mcp_") for n in inline), sorted(inline)
        assert not any(n.startswith("bt_") for n in inline), sorted(inline)
        # Deferred tools remain registered and callable by name.
        assert rt.tools.get("mcp_srv0_tool") is not None

    @pytest.mark.asyncio
    async def test_mcp_instance_marker_defers_unprefixed_names(self):
        # MCP tools register under the remote server's RAW tool name (no
        # enforced mcp_ prefix) — the registry's instance-marker scan must
        # catch them for category deferral.
        from tools.mcp_tool import MCPTool

        registry = ToolRegistry()
        registry.register(_FakeTool("file_read"))
        registry.register(
            MCPTool(
                tool_name="remote_raw_name",
                tool_description="raw-named MCP tool",
                mcp_server="srv",
            )
        )
        client = _RecordingClient()
        gw = LLMGateway()
        gw.set_default_client(client)
        gw.register_model(ModelConfig(name="test-model", provider="local", context_length=4096))
        rt = AgentRuntime(llm_gateway=gw, tool_registry=registry)
        await _run(rt)
        inline = {t["function"]["name"] for t in client.last_tools}
        assert "file_read" in inline
        assert "remote_raw_name" not in inline
        assert rt.tools.deferred_category_tool_names() == {"remote_raw_name"}

    async def _run_with(self, names):
        rt, client = _runtime_with_tools(names)
        await _run(rt)
        assert client.last_tools is not None, "LLM was never called"
        return rt, client

    @pytest.mark.asyncio
    async def test_small_registry_no_defer(self):
        rt, client = await self._run_with(["file_read", "terminal", "mcp_one_tool"])
        inline = {t["function"]["name"] for t in client.last_tools}
        # Hmm: mcp_* defers by category even in a small registry — that IS
        # the intended default. Assert the work-surface tools are inline and
        # exactly the mcp one deferred.
        assert "file_read" in inline and "terminal" in inline
        assert "mcp_one_tool" not in inline

    @pytest.mark.asyncio
    async def test_toolsearch_disabled_restores_full_inline(self, monkeypatch):
        monkeypatch.setenv("FUSION_TOOLSEARCH", "0")
        names = ["file_read", "terminal"] + [f"mcp_srv{i}_tool" for i in range(10)]
        rt, client = await self._run_with(names)
        inline = {t["function"]["name"] for t in client.last_tools}
        assert len(inline) == len(names)

    @pytest.mark.asyncio
    async def test_protected_tools_defer_last(self):
        # 25 work-surface tools (protected) + 5 misc — protected sink to the
        # inline tail, misc defer first when over the cap of 25.
        protected = [f"file_tool{i}" for i in range(20)] + [
            f"shell_cmd{i}" for i in range(5)
        ]
        misc = [f"misc_tool{i}" for i in range(5)]
        rt, client = await self._run_with(protected + misc)
        inline = {t["function"]["name"] for t in client.last_tools}
        assert len(inline) == 25
        assert inline == set(protected), "protected tools must be the last to defer"

    @pytest.mark.asyncio
    async def test_inline_cap_still_applies(self):
        names = [f"plain_tool{i}" for i in range(40)]
        rt, client = await self._run_with(names)
        inline = {t["function"]["name"] for t in client.last_tools}
        assert len(inline) == 25

    def test_constants_exist(self):
        assert "mcp_" in rt_mod._DEFAULT_DEFERRED_PREFIXES
        assert "bt_" in rt_mod._DEFAULT_DEFERRED_PREFIXES
        assert "file_" in rt_mod._PROTECTED_INLINE_PREFIXES
