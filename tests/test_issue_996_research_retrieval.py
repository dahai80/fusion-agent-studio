"""Issue #996: researcher retrieval must be topical, not raw-prompt echo.

Contract:
- the sentinel tenant "default" is attribution, not a privacy scope: the
  retrieval mode it produces is "both" (public + private legs), never the
  private-only fence that starves the researcher of web sources
- initial queries are derived by the model from the prompt (clean topical
  queries) with a deterministic fallback; the academic leg queries in
  English, the web leg in the prompt's own language
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from agent_runtime.researcher import ResearcherAgent
from agent_runtime.role_adapters import McpRetrievalSearch
from agent_runtime.role_http import _build_research_search

PROMPT = "帮我洞察华为昇腾（Huawei Ascend），输出一份pptx格式的洞察报告"


def _mcp(monkeypatch):
    monkeypatch.setenv("FUSION_RETRIEVAL_MCP_URL", "http://127.0.0.1:11438/mcp")
    return _build_research_search({"tenant_id": "default"})


def test_default_tenant_yields_both_mode(monkeypatch):
    search = _mcp(monkeypatch)
    assert isinstance(search, McpRetrievalSearch)
    assert search._mode == "both"


def test_real_tenant_keeps_private_mode(monkeypatch):
    monkeypatch.setenv("FUSION_RETRIEVAL_MCP_URL", "http://127.0.0.1:11438/mcp")
    search = _build_research_search({"tenant_id": "acme-corp"})
    assert search._mode == "private"


def test_no_tenant_keeps_public_mode(monkeypatch):
    monkeypatch.setenv("FUSION_RETRIEVAL_MCP_URL", "http://127.0.0.1:11438/mcp")
    search = _build_research_search({})
    assert search._mode == "public"


class _TopicLlm:
    def __init__(self, payload=None, fail=False):
        self.payload = payload or {
            "topic_en": "Huawei Ascend NPU",
            "topic_zh": "华为昇腾",
            "queries_en": [
                "Huawei Ascend NPU architecture CANN",
                "Ascend 910 benchmark performance",
            ],
            "queries_zh": ["华为昇腾 产业 洞察", "华为 昇腾 芯片 生态"],
        }
        self.fail = fail
        self.calls = []

    async def generate_json(self, *, system_prompt, user_prompt, json_schema, temperature=0.15):
        self.calls.append(user_prompt)
        if self.fail:
            raise RuntimeError("llm down")
        return dict(self.payload), 10


class _RecordingSearch:
    def __init__(self):
        self.academic = []
        self.web = []

    async def search_academic(self, query, max_results=5):
        self.academic.append(query)
        return []

    async def search_web(self, query, max_results=5):
        self.web.append(query)
        return []


def _agent(llm, search):
    return ResearcherAgent(search_tool=search, llm=llm)


@pytest.mark.asyncio
async def test_initial_queries_derived_by_model_and_split_by_leg():
    llm = _TopicLlm()
    search = _RecordingSearch()
    agent = _agent(llm, search)
    dossier, _ = await agent.run_researcher("job-996", PROMPT)
    assert llm.calls, "topic derivation call missing"
    assert search.academic and all(q.isascii() for q in search.academic), search.academic
    assert search.web and any("\\u534e\\u4e3a" in q or "华为" in q for q in search.web), search.web
    assert all(PROMPT != q for q in search.academic + search.web), (
        "raw prompt must not be the query"
    )


@pytest.mark.asyncio
async def test_query_derivation_falls_back_deterministic_when_llm_fails():
    llm = _TopicLlm(fail=True)
    search = _RecordingSearch()
    agent = _agent(llm, search)
    dossier, _ = await agent.run_researcher("job-996b", PROMPT)
    assert search.academic and all(q.isascii() for q in search.academic)
    assert any("huawei" in q.lower() or "ascend" in q.lower() for q in search.academic)


def test_community_tenant_is_placeholder_yields_both_mode(monkeypatch):
    # Site registrations join fusion-identity's public "community" tenant
    # (registration_default_tenant). Like "default", it is attribution, not an
    # enterprise privacy scope — private-only fencing starves the researcher
    # on an empty private corpus (issue #1001).
    monkeypatch.setenv("FUSION_RETRIEVAL_MCP_URL", "http://127.0.0.1:11438/mcp")
    search = _build_research_search({"tenant_id": "community"})
    assert isinstance(search, McpRetrievalSearch)
    assert search._mode == "both"


@pytest.mark.asyncio
async def test_web_leg_gets_english_queries_too(monkeypatch):
    # Bing serves a degraded CJK SERP to non-browser clients — Chinese queries
    # return dictionary garbage while English queries return real Ascend pages
    # (issue #1003). The web leg must run the English topical queries as well
    # as the Chinese ones, and stay bounded.
    llm = _TopicLlm()
    search = _RecordingSearch()
    agent = _agent(llm, search)
    await agent.run_researcher("job-1003", PROMPT)
    assert search.web, "web leg ran"
    assert any(q.isascii() for q in search.web), f"web leg missing English queries: {search.web}"
    assert any(not q.isascii() for q in search.web), f"web leg lost Chinese queries: {search.web}"
    assert len(search.web) <= 8, f"web leg unbounded: {len(search.web)}"
