"""Prompt-cache hint (P2-9) — LLM calls carry prompt_cache_key=session:<id>.

The #541 convention makes messages[0] byte-stable, but nothing told the
gateway/serving layer which session a request belongs to, so KV/prefix-cache
routing was blind. When FUSION_PROMPT_CACHE=1, every LLM call in
_execute_llm_node adds prompt_cache_key (OpenAI-compatible extension field;
upstreams that don't know it ignore it). Off by default.
"""

from __future__ import annotations

import pytest

from agent_runtime.graph import AgentGraph, NodeConfig
from agent_runtime.llm_gateway import LLMGateway, ModelConfig
from agent_runtime.runtime import AgentRuntime
from server.fusion_mlx_client import LLMResponse, StreamChunk
from tools.registry import ToolRegistry


def _llm_response(content="done"):
    return LLMResponse(
        content=content,
        tool_calls=[],
        usage={"prompt_tokens": 5, "completion_tokens": 5},
        finish_reason="stop",
    )


class _RecordingClient:
    def __init__(self):
        self.chat_kwargs: list[dict] = []
        self.stream_kwargs: list[dict] = []

    async def chat(self, model, messages, tools=None, **kwargs):
        self.chat_kwargs.append(kwargs)
        return _llm_response()

    async def chat_stream(self, messages, model="", **kwargs):
        self.stream_kwargs.append(kwargs)
        yield StreamChunk(delta_content="done", delta_tool_calls=[], finish_reason="stop")

    async def embeddings(self, model, input, **kwargs):
        if isinstance(input, str):
            return [[0.1] * 8]
        return [[0.1] * 8 for _ in input]


def _runtime(monkeypatch, env_value):
    if env_value is None:
        monkeypatch.delenv("FUSION_PROMPT_CACHE", raising=False)
    else:
        monkeypatch.setenv("FUSION_PROMPT_CACHE", env_value)
    client = _RecordingClient()
    gw = LLMGateway()
    gw.set_default_client(client)
    gw.register_model(ModelConfig(name="test-model", provider="local", context_length=4096))
    rt = AgentRuntime(llm_gateway=gw, tool_registry=ToolRegistry())
    return rt, client


def _graph():
    g = AgentGraph(name="cache_hint_test", start_node_id="start")
    g.add_node("start", NodeConfig(type="start", label="start"))
    g.add_node("llm1", NodeConfig(type="llm", label="llm1", model="test-model"))
    g.add_node("end", NodeConfig(type="end", label="end"))
    g.add_edge("start", "llm1")
    g.add_edge("llm1", "end")
    return g


async def _run(rt, stream=False):
    events = []
    if stream:
        # execute_graph_stream is the streaming run path (stream=True →
        # gateway.chat_stream); execute_graph is non-streaming (→ chat).
        async for e in rt.execute_graph_stream(_graph(), "hello"):
            events.append(e)
    else:
        async for e in rt.execute_graph(_graph(), "hello"):
            events.append(e)
    return events


class TestPromptCacheHint:
    @pytest.mark.asyncio
    async def test_enabled_non_streaming_carries_key(self, monkeypatch):
        rt, client = _runtime(monkeypatch, "1")
        await _run(rt)
        assert client.chat_kwargs, "LLM was never called"
        key = client.chat_kwargs[0].get("prompt_cache_key")
        assert isinstance(key, str) and key.startswith("session:"), key

    @pytest.mark.asyncio
    async def test_enabled_streaming_carries_key(self, monkeypatch):
        rt, client = _runtime(monkeypatch, "1")
        await _run(rt, stream=True)
        assert client.stream_kwargs, "streaming path was never used"
        key = client.stream_kwargs[0].get("prompt_cache_key")
        assert isinstance(key, str) and key.startswith("session:"), key

    @pytest.mark.asyncio
    async def test_disabled_by_default(self, monkeypatch):
        rt, client = _runtime(monkeypatch, None)
        await _run(rt)
        assert all("prompt_cache_key" not in kw for kw in client.chat_kwargs)
        assert all("prompt_cache_key" not in kw for kw in client.stream_kwargs)

    @pytest.mark.asyncio
    async def test_explicit_off(self, monkeypatch):
        rt, client = _runtime(monkeypatch, "0")
        await _run(rt)
        assert all("prompt_cache_key" not in kw for kw in client.chat_kwargs)

    @pytest.mark.asyncio
    async def test_session_scoped_key_is_stable_within_run(self, monkeypatch):
        # Two LLM nodes in one run -> same key (same session), which is the
        # whole point: the gateway can pin both calls to one warm cache.
        rt, client = _runtime(monkeypatch, "1")
        g = _graph()
        g.add_node("llm2", NodeConfig(type="llm", label="llm2", model="test-model"))
        g.add_edge("llm1", "llm2")
        g.add_edge("llm2", "end")
        async for _ in rt.execute_graph(g, "hello"):
            pass
        keys = {kw.get("prompt_cache_key") for kw in client.chat_kwargs}
        assert len(keys) == 1 and next(iter(keys)).startswith("session:")
