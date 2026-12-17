# Issue #913: query-decomposition ablation harness for the researcher
# citation pool. Decomposition, per-subquestion retrieval, pool merge with
# dedup, and citation metrics are pure deterministic units (LLM/search are
# injectable) so the ablation runner can run offline and live.
from __future__ import annotations

import pytest
from fusion_contracts import RawSearchHit

from agent_runtime.research_ablation import (
    MetricsResult,
    build_decomposed_pool,
    citation_metrics,
    decompose_query,
)


class _StubLLM:
    def __init__(self, subquestions=None, fail=False):
        self._subquestions = subquestions or []
        self._fail = fail
        self.calls = 0

    async def generate_json(self, *, system_prompt, user_prompt, json_schema, temperature=0.15):
        self.calls += 1
        if self._fail:
            raise RuntimeError("llm down")
        return {"subquestions": self._subquestions}, 10


class _StubSearch:
    def __init__(self, per_query):
        self._per_query = per_query
        self.queries = []

    async def search_academic(self, query, max_results=5):
        self.queries.append(query)
        return list(self._per_query.get(query, []))[:max_results]

    async def search_web(self, query, max_results=5):
        self.queries.append(query)
        return list(self._per_query.get(query, []))[:max_results]


def _hit(idx, url, title=None):
    return RawSearchHit(
        title=title or f"Paper {idx}",
        authors="",
        year=2025,
        url=url,
        snippet=f"snippet {idx}",
        arxiv_id=f"2601.{idx:05d}",
    )


@pytest.mark.asyncio
async def test_decompose_query_returns_atomic_subquestions():
    llm = _StubLLM(subquestions=["What is X?", "How does X affect Y?", "What benchmarks measure Y?"])

    subs = await decompose_query(llm, "Research X and its impact on Y", max_subquestions=5)

    assert subs == ["What is X?", "How does X affect Y?", "What benchmarks measure Y?"]


@pytest.mark.asyncio
async def test_decompose_query_falls_back_to_original_on_failure():
    llm = _StubLLM(fail=True)

    subs = await decompose_query(llm, "original question", max_subquestions=5)

    assert subs == ["original question"]


@pytest.mark.asyncio
async def test_decompose_query_caps_and_dedups_subquestions():
    llm = _StubLLM(subquestions=["q1", "q1 ", "q2", "q3", "q4", "q5", "q6"])

    subs = await decompose_query(llm, "base", max_subquestions=4)

    assert subs == ["q1", "q2", "q3", "q4"]


@pytest.mark.asyncio
async def test_build_decomposed_pool_merges_and_dedups_by_url():
    search = _StubSearch(
        {
            "q1": [_hit(1, "https://arxiv.org/abs/2601.00001"), _hit(2, "https://arxiv.org/abs/2601.00002")],
            "q2": [_hit(3, "https://arxiv.org/abs/2601.00002"), _hit(4, "https://arxiv.org/abs/2601.00004")],
        }
    )
    llm = _StubLLM(subquestions=["q1", "q2"])

    pool = await build_decomposed_pool(search, llm, "multi-hop question", per_subq_max=5)

    urls = sorted(h.url for h in pool)
    assert urls == [
        "https://arxiv.org/abs/2601.00001",
        "https://arxiv.org/abs/2601.00002",
        "https://arxiv.org/abs/2601.00004",
    ]
    assert search.queries == ["q1", "q2"]


@pytest.mark.asyncio
async def test_build_decomposed_pool_respects_per_subq_cap():
    search = _StubSearch({"q1": [_hit(i, f"https://arxiv.org/abs/2601.{i:05d}") for i in range(1, 7)]})
    llm = _StubLLM(subquestions=["q1"])

    pool = await build_decomposed_pool(search, llm, "question", per_subq_max=3)

    assert len(pool) == 3


def test_citation_metrics_precision_recall_and_over_citation():
    result = citation_metrics(
        cited_ids={"R1", "R2", "R5"},
        evidence_ids={"R1", "R2", "R3"},
    )

    assert isinstance(result, MetricsResult)
    assert result.citation_precision == pytest.approx(2 / 3)
    assert result.citation_recall == pytest.approx(2 / 3)
    assert result.over_citation_rate == pytest.approx(1 / 3)
