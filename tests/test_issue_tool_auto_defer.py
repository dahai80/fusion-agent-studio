"""P1-6 step 2: FUSION_TOOL_AUTO_DEFER — ledger-driven deferral.

tool_pruner was telemetry-only ("ledger only proposes; it never mutates").
With FUSION_TOOL_AUTO_DEFER=1 the pruner's proposals (same thresholds,
same protected-tool exclusions) become action: tools unused for N
consecutive sessions are deferred out of the inline prompt (still callable
by name, schema recoverable via tool_search). The cache keys on ledger
mtime, so new usage invalidates promptly.
"""

from __future__ import annotations

import pytest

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


def _runtime_with(monkeypatch, tmp_path, names, auto_defer=True):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv(
        "FUSION_TOOL_AUTO_DEFER", "1" if auto_defer else "0"
    )
    registry = ToolRegistry()
    for n in names:
        registry.register(_FakeTool(n))
    client = _RecordingClient()
    gw = LLMGateway()
    gw.set_default_client(client)
    gw.register_model(ModelConfig(name="test-model", provider="local", context_length=4096))
    return AgentRuntime(llm_gateway=gw, tool_registry=registry), client


def _seed_unused_sessions(rt, tool_name, sessions=6, used_tool="file_used"):
    # Record `sessions` consecutive sessions using only `used_tool`, leaving
    # tool_name unused for the whole streak.
    for i in range(sessions):
        rt.tool_usage_ledger.record(f"sess-{i}", used_tool)


def _graph():
    g = AgentGraph(name="auto_defer_test", start_node_id="start")
    g.add_node("start", NodeConfig(type="start", label="start"))
    g.add_node("llm1", NodeConfig(type="llm", label="llm1", model="test-model"))
    g.add_node("end", NodeConfig(type="end", label="end"))
    g.add_edge("start", "llm1")
    g.add_edge("llm1", "end")
    return g


async def _run(rt):
    async for _ in rt.execute_graph(_graph(), "go"):
        pass


class TestAutoDefer:
    @pytest.mark.asyncio
    async def test_unused_tool_defers(self, monkeypatch, tmp_path):
        rt, client = _runtime_with(
            monkeypatch,
            tmp_path,
            ["misc_gadget", "plain_util", "mcp_rare_thing", "notebook_tool"],
        )
        # mcp_/notebook are rare-class (threshold x3); the streak is built
        # with a registered plain-name tool so the default threshold (5
        # sessions) applies to misc_gadget.
        _seed_unused_sessions(rt, "misc_gadget", sessions=6, used_tool="plain_util")
        names = await self._run_and_inline(rt, client)
        assert "misc_gadget" not in names, "unused tool must defer after the streak"
        assert "plain_util" in names, "the used tool stays inline"

    async def _run_and_inline(self, rt, client):
        await _run(rt)
        assert client.last_tools is not None
        return {t["function"]["name"] for t in client.last_tools}

    @pytest.mark.asyncio
    async def test_recently_used_tool_stays(self, monkeypatch, tmp_path):
        rt, client = _runtime_with(monkeypatch, tmp_path, ["misc_gadget", "terminal"])
        # file_read used in the most recent session -> streak 0 -> no defer.
        rt.tool_usage_ledger.record("sess-recent", "misc_gadget")
        names = await self._run_and_inline(rt, client)
        assert "misc_gadget" in names

    @pytest.mark.asyncio
    async def test_protected_tools_never_defer(self, monkeypatch, tmp_path):
        # terminal is a protected work-surface prefix — even with a long
        # unused streak the pruner must not propose it.
        rt, client = _runtime_with(monkeypatch, tmp_path, ["terminal", "misc_tool"])
        _seed_unused_sessions(rt, "terminal", sessions=8, used_tool="misc_tool")
        names = await self._run_and_inline(rt, client)
        assert "terminal" in names, "protected work-surface tools never defer"

    @pytest.mark.asyncio
    async def test_disabled_by_default(self, monkeypatch, tmp_path):
        rt, client = _runtime_with(
            monkeypatch, tmp_path, ["misc_gadget", "terminal"], auto_defer=False
        )
        _seed_unused_sessions(rt, "misc_gadget", sessions=8, used_tool="terminal")
        names = await self._run_and_inline(rt, client)
        assert "misc_gadget" in names, "opt-out keeps everything inline"

    @pytest.mark.asyncio
    async def test_deferred_tool_still_callable(self, monkeypatch, tmp_path):
        rt, client = _runtime_with(monkeypatch, tmp_path, ["misc_gadget", "terminal"])
        _seed_unused_sessions(rt, "misc_gadget", sessions=6, used_tool="terminal")
        await _run(rt)
        # Deferred, not removed: registry lookup and search still work.
        assert rt.tools.get("misc_gadget") is not None
        hits = rt.tools.search_tools("misc_gadget")
        assert any(h["name"] == "misc_gadget" for h in hits)

    @pytest.mark.asyncio
    async def test_cache_invalidates_on_new_usage(self, monkeypatch, tmp_path):
        rt, _ = _runtime_with(monkeypatch, tmp_path, ["misc_gadget", "terminal"])
        _seed_unused_sessions(rt, "misc_gadget", sessions=6, used_tool="terminal")
        assert "misc_gadget" in rt._auto_deferred_names()
        # New usage breaks the streak — cache must invalidate via mtime.
        import time as _t

        _t.sleep(0.01)
        rt.tool_usage_ledger.record("sess-new", "misc_gadget")
        assert "misc_gadget" not in rt._auto_deferred_names()
