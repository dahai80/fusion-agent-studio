"""Issue #1013: gap-mode retrieval must stay topical, never echo harness prose.

Contract:
- gap_queries are dossier-repair instructions for the LLM prompt; they must
  never reach Bing/arXiv as search queries
- gap mode reuses the round-1 topical derivation (queries + topic_en) so the
  cowork topical gate keeps its extra Latin terms (#973 contract)
- a derived topic that is only deliverable-format wording (pptx/pdf/...) is
  rejected and the deterministic fallback takes over
- the deterministic fallback excludes format tokens and uses the longest CJK
  run as the zh base
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from agent_runtime.researcher import ResearcherAgent

PROSE_GAP = (
    "off-topic corpus: retrieved sources do not relate to the requested topic "
    "(帮我洞察华为昇腾，输出一个pptx格式报告). Derive clean topical queries — English for "
    "academic sources, the prompt's own language for web sources."
)

PROMPT = "帮我洞察华为昇腾，输出一个pptx格式报告"


class _FakeLlm:
    def __init__(self, dossier=None, derivation=None):
        self.dossier = dossier or {"topic": "t", "sections": [], "citations": []}
        self.derivation = derivation
        self.calls = []

    async def generate_json(self, *, system_prompt, user_prompt, json_schema, temperature=0.15):
        self.calls.append({"system": system_prompt, "user": user_prompt})
        if json_schema and "queries_en" in json_schema.get("properties", {}):
            if self.derivation is None:
                raise RuntimeError("no derivation available")
            return dict(self.derivation), 5
        return dict(self.dossier), 42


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


def _hit(i):
    from agent_runtime.researcher import RawSearchHit

    return RawSearchHit(
        title=f"Ascend paper {i}",
        authors="Auth, B",
        year=2024,
        venue="NeurIPS",
        url=f"https://arxiv.org/abs/2401.{i:05d}",
        snippet="snippet 2.3x",
    )


def _agent(llm):
    class _Search(_RecordingSearch):
        async def search_academic(self, query, max_results=5):
            self.academic.append(query)
            return [_hit(i) for i in range(1, 4)]

        async def search_web(self, query, max_results=5):
            self.web.append(query)
            return [_hit(i) for i in range(4, 6)]

    return ResearcherAgent(search_tool=_Search(), llm=llm)


@pytest.mark.asyncio
async def test_gap_mode_never_sends_prose_to_retrieval():
    llm = _FakeLlm()
    agent = _agent(llm)
    dossier, _ = await agent.run_researcher("job-1013a", PROMPT, gap_queries=[PROSE_GAP])
    agent_search = agent._search
    all_queries = agent_search.academic + agent_search.web
    assert all_queries, "gap round must still retrieve"
    for q in all_queries:
        assert "off-topic corpus" not in q
        assert "Derive clean topical queries" not in q
    assert "off-topic corpus" in llm.calls[-1]["user"], "gap prose belongs in the dossier prompt"


@pytest.mark.asyncio
async def test_gap_mode_reuses_initial_derivation_and_keeps_topic_en():
    derivation = {
        "topic_en": "Huawei Ascend AI chip",
        "topic_zh": "华为昇腾",
        "queries_en": ["Huawei Ascend AI chip architecture"],
        "queries_zh": ["华为昇腾 架构 分析"],
    }
    llm = _FakeLlm(derivation=derivation)
    agent = _agent(llm)
    await agent.run_researcher("job-1013b", PROMPT)
    derivation_calls = len(llm.calls)
    dossier, _ = await agent.run_researcher("job-1013b", PROMPT, gap_queries=[PROSE_GAP])
    # gap round reuses the round-1 derivation: no new derivation LLM call
    assert len(llm.calls) == derivation_calls + 1
    assert dossier.get("topic_en") == "Huawei Ascend AI chip"
    agent_search = agent._search
    assert "Huawei Ascend AI chip architecture seminal papers survey" in " ".join(
        agent_search.academic
    ), agent_search.academic


@pytest.mark.asyncio
async def test_gap_mode_without_history_derives_topically():
    derivation = {
        "topic_en": "Huawei Ascend AI chip",
        "topic_zh": "华为昇腾",
        "queries_en": ["Huawei Ascend AI chip architecture"],
        "queries_zh": ["华为昇腾 架构 分析"],
    }
    llm = _FakeLlm(derivation=derivation)
    agent = _agent(llm)
    await agent.run_researcher("job-1013c", PROMPT, gap_queries=[PROSE_GAP])
    agent_search = agent._search
    all_queries = agent_search.academic + agent_search.web
    assert all_queries
    for q in all_queries:
        assert "off-topic corpus" not in q


@pytest.mark.asyncio
async def test_format_only_derivation_falls_back():
    llm = _FakeLlm(
        derivation={
            "topic_en": "pptx",
            "topic_zh": "pptx格式报告",
            "queries_en": ["pptx production engineering best practices"],
            "queries_zh": ["pptx 格式 报告"],
        }
    )
    agent = _agent(llm)
    en, zh, topic_en = await agent._build_initial_queries(PROMPT)
    assert "pptx" not in topic_en.lower(), topic_en
    assert "pptx" not in " ".join(en).lower(), en


@pytest.mark.asyncio
async def test_fallback_excludes_format_tokens_and_prefers_longest_cjk_run():
    en, zh, topic_en = ResearcherAgent._fallback_queries(PROMPT)
    assert "pptx" not in topic_en.lower()
    assert "pptx" not in " ".join(en + zh).lower()
    assert "华为昇腾" in topic_en
    assert "华为昇腾" in " ".join(zh)
