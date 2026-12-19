# Issue #913: live adapters for the ablation proof. GatewayLLM turns the
# LLMGateway chat surface into the generate_json contract used by
# decompose_query, and ArxivHTTPSearch performs bounded arXiv API retrieval
# so the proof's live mode uses a real model and real search instead of
# stubs. These tests use fakes for transport; no live model is required.
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import pytest
from fusion_contracts import RawSearchHit

from agent_runtime.research_ablation_live import ArxivHTTPSearch, GatewayLLM


@dataclass
class _FakeResponse:
    content: str = ""
    finish_reason: str = "stop"
    usage: dict = field(default_factory=lambda: {"total_tokens": 12})


class _FakeGateway:
    def __init__(self, response):
        self._response = response
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


def test_gateway_llm_parses_json_object_and_returns_tokens():
    gateway = _FakeGateway(_FakeResponse(content='{"subquestions": ["a", "b"]}'))
    llm = GatewayLLM(gateway, model="test-model")
    result, tokens = asyncio.run(llm.generate_json(
        system_prompt="sys",
        user_prompt="user",
        json_schema={"type": "object"},
        temperature=0.1,
    ))
    assert result == {"subquestions": ["a", "b"]}
    assert tokens == 12
    messages, kwargs = gateway.calls[0]
    assert messages[0]["role"] == "system"
    assert messages[1]["role"] == "user"
    assert kwargs["model"] == "test-model"
    assert "response_format" not in kwargs


def test_gateway_llm_strips_think_blocks_and_fences():
    content = '<think>reasoning</think>\n```json\n{"subquestions": ["x"]}\n```'
    gateway = _FakeGateway(_FakeResponse(content=content))
    llm = GatewayLLM(gateway)
    result, _ = asyncio.run(llm.generate_json(
        system_prompt="s", user_prompt="u", json_schema={}, temperature=0.1,
    ))
    assert result == {"subquestions": ["x"]}


def test_gateway_llm_rejects_non_object_output():
    gateway = _FakeGateway(_FakeResponse(content='["not", "an", "object"]'))
    llm = GatewayLLM(gateway)
    with pytest.raises(ValueError):
        asyncio.run(llm.generate_json(
            system_prompt="s", user_prompt="u", json_schema={}, temperature=0.1,
        ))


def test_gateway_llm_raises_on_error_finish():
    gateway = _FakeGateway(_FakeResponse(finish_reason="error", usage={"error": "boom"}))
    llm = GatewayLLM(gateway)
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(llm.generate_json(
            system_prompt="s", user_prompt="u", json_schema={}, temperature=0.1,
        ))


class _FakeTransport:
    def __init__(self, payload: bytes):
        self._payload = payload
        self.urls = []

    async def fetch(self, url: str) -> bytes:
        self.urls.append(url)
        return self._payload


ATOM_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2401.00001v2</id>
    <title>First Paper</title>
    <summary>First summary</summary>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2401.00002v1</id>
    <title>Second Paper</title>
    <summary>Second summary</summary>
  </entry>
</feed>
"""


def test_arxiv_search_parses_entries_and_bounds_results():
    transport = _FakeTransport(ATOM_FEED)
    search = ArxivHTTPSearch(transport=transport, max_results=2)
    hits = asyncio.run(search.search_academic("mlx kernels", max_results=1))
    assert len(hits) == 1
    assert isinstance(hits[0], RawSearchHit)
    assert hits[0].arxiv_id == "2401.00001v2"
    assert hits[0].url == "http://arxiv.org/abs/2401.00001v2"
    assert hits[0].title == "First Paper"
    assert "search_query=all%3Amlx+kernels" in transport.urls[0]
    assert "max_results=1" in transport.urls[0]


def test_arxiv_search_rejects_oversized_cap():
    transport = _FakeTransport(ATOM_FEED)
    search = ArxivHTTPSearch(transport=transport, max_results=2)
    hits = asyncio.run(search.search_academic("q", max_results=99))
    assert len(hits) == 2
    assert "max_results=2" in transport.urls[0]


class _FlakyTransport:
    def __init__(self, failures: int, payload: bytes):
        self._failures = failures
        self._payload = payload
        self.attempts = 0

    async def fetch(self, url: str) -> bytes:
        self.attempts += 1
        if self.attempts <= self._failures:
            raise TimeoutError("simulated timeout")
        return self._payload


def test_arxiv_search_retries_transient_transport_errors():
    transport = _FlakyTransport(failures=2, payload=ATOM_FEED)
    search = ArxivHTTPSearch(transport=transport, max_results=2)
    hits = asyncio.run(search.search_academic("q", max_results=1))
    assert len(hits) == 1
    assert transport.attempts == 3


def test_arxiv_search_returns_empty_after_retry_budget_exhausted():
    transport = _FlakyTransport(failures=99, payload=ATOM_FEED)
    search = ArxivHTTPSearch(transport=transport, max_results=2)
    hits = asyncio.run(search.search_academic("q", max_results=1))
    assert hits == []
    assert transport.attempts == 3
