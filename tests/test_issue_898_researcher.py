import pytest
from fusion_contracts import (
    LockedSource as CanonicalLockedSource,
)
from fusion_contracts import (
    RawSearchHit as CanonicalRawSearchHit,
)

from agent_runtime.researcher import (
    LockedSource,
    RawSearchHit,
    ResearcherAgent,
)


def test_researcher_wire_models_are_canonical():
    assert RawSearchHit is CanonicalRawSearchHit
    assert LockedSource is CanonicalLockedSource


class _FakeSearch:
    def __init__(self, hits):
        self._hits = list(hits)
        self.calls = []

    async def search_academic(self, query, max_results=5):
        self.calls.append(("academic", query))
        return [h for h in self._hits if h.url.startswith("http")]

    async def search_web(self, query, max_results=5):
        self.calls.append(("web", query))
        return list(self._hits)


class _FakeLlm:
    def __init__(self, response):
        self._response = response
        self.last_kwargs = None

    async def generate_json(self, *, system_prompt, user_prompt, json_schema, temperature=0.15):
        self.last_kwargs = {
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "json_schema": json_schema,
            "temperature": temperature,
        }
        return dict(self._response), 42


def _hit(i, url=None, title="A title", authors="Auth, B", year=2024, venue="NeurIPS"):
    return RawSearchHit(
        title=title,
        authors=authors,
        year=year,
        venue=venue,
        url=url or f"https://arxiv.org/abs/2401.{i:05d}",
        snippet=f"Snippet about item {i} showing 2.3x speedup",
    )


def _agent(response=None):
    hits = [_hit(i) for i in range(1, 6)]
    search = _FakeSearch(hits)
    llm = _FakeLlm(response or {"topic": "t", "sections": [], "citations": []})
    agent = ResearcherAgent(search_tool=search, llm=llm)
    return agent, search, llm


@pytest.mark.asyncio
async def test_initial_queries_cover_four_facets():
    agent, _, _ = _agent()
    qs_en, _, _ = await agent._build_initial_queries("self-improving LLM")
    qs = qs_en
    assert len(qs) == 4
    joined = " ".join(qs)
    assert "papers" in joined and "benchmarks" in joined
    assert "best practices" in joined and "risks" in joined


@pytest.mark.asyncio
async def test_lock_source_pool_dedup_url_case_insensitive():
    agent, _, _ = _agent()
    hits = [
        _hit(1, url="https://arxiv.org/abs/2401.00001/"),
        _hit(1, url="https://arxiv.org/abs/2401.00001"),
        _hit(2, url="https://arxiv.org/abs/2401.00002"),
    ]
    locked = agent._lock_source_pool(hits, {}, start_index=1)
    assert len(locked) == 2
    assert locked[0].ref_id == "R1"
    assert locked[1].ref_id == "R2"


@pytest.mark.asyncio
async def test_lock_source_pool_label_format():
    agent, _, _ = _agent()
    locked = agent._lock_source_pool([_hit(1)], {}, start_index=1)
    assert "Auth, B" in locked[0].label
    assert "A title" in locked[0].label
    assert "NeurIPS" in locked[0].label
    assert "2024" in locked[0].label


@pytest.mark.asyncio
async def test_lock_source_pool_caps_at_12():
    agent, _, _ = _agent()
    hits = [_hit(i, url=f"https://arxiv.org/abs/2401.{i:05d}") for i in range(1, 20)]
    locked = agent._lock_source_pool(hits, {}, start_index=1)
    assert len(locked) == 12
    assert locked[-1].ref_id == "R12"


@pytest.mark.asyncio
async def test_lock_source_pool_skips_existing_urls():
    existing = {
        "R1": LockedSource(
            ref_id="R1", label="prior", url="https://arxiv.org/abs/2401.00001", snippet=""
        )
    }
    agent, _, _ = _agent()
    hits = [_hit(1), _hit(2)]
    locked = agent._lock_source_pool(hits, existing, start_index=2)
    assert len(locked) == 1
    assert locked[0].ref_id == "R2"


@pytest.mark.asyncio
async def test_lock_source_pool_skips_invalid_hint():
    agent, _, _ = _agent()
    bad = RawSearchHit(title="no url hint", url="not a url", snippet="")
    locked = agent._lock_source_pool([bad], {}, start_index=1)
    assert locked == []


def test_reconcile_drops_dangling_ref():
    pool = {
        "R1": LockedSource(ref_id="R1", label="Auth, A (NeurIPS, 2024)", url="https://arxiv.org/abs/2401.00001", snippet=""),
    }
    raw = {
        "topic": "t",
        "sections": [
            {
                "section_id": "sec_papers",
                "facet": "papers",
                "title": "papers",
                "content": "Claim A [R1] and dangling claim [R99] follow.",
                "cited_ref_ids": ["R1"],
                "quant_highlights": [],
            }
        ],
        "citations": [{"ref_id": "R99", "label": "fake", "url": "https://fake.example/x"}],
    }
    out = ResearcherAgent._reconcile_dossier(raw, pool)
    assert "[R99]" not in out["sections"][0]["content"]
    assert "[R1]" in out["sections"][0]["content"]
    assert out["sections"][0]["cited_ref_ids"] == ["R1"]
    assert len(out["citations"]) == 1
    assert out["citations"][0]["ref_id"] == "R1"
    assert out["citations"][0]["url"] == "https://arxiv.org/abs/2401.00001"


def test_reconcile_backfills_citations_verbatim():
    pool = {
        "R1": LockedSource(ref_id="R1", label="Auth, A (NeurIPS, 2024)", url="https://arxiv.org/abs/2401.00001", snippet=""),
        "R2": LockedSource(ref_id="R2", label="Other, B (ICLR, 2024)", url="https://arxiv.org/abs/2401.00002", snippet=""),
    }
    raw = {
        "topic": "t",
        "sections": [
            {
                "section_id": "sec_bench",
                "facet": "benchmarks",
                "title": "bench",
                "content": "Method A [R1] beats baseline B [R2] by 2.3x.",
                "cited_ref_ids": ["R1", "R2"],
                "quant_highlights": [
                    {"metric": "speedup", "value": "2.3x", "context": "c", "ref_id": "R1"},
                    {"metric": "drop", "value": "x", "context": "y", "ref_id": "R99"},
                ],
            }
        ],
        "citations": [],
    }
    out = ResearcherAgent._reconcile_dossier(raw, pool)
    assert len(out["citations"]) == 2
    assert out["citations"][0]["label"] == "Auth, A (NeurIPS, 2024)"
    assert out["citations"][1]["label"] == "Other, B (ICLR, 2024)"
    assert len(out["sections"][0]["quant_highlights"]) == 1


def test_reconcile_first_use_order_preserved():
    pool = {
        "R1": LockedSource(ref_id="R1", label="L1", url="https://arxiv.org/abs/1", snippet=""),
        "R2": LockedSource(ref_id="R2", label="L2", url="https://arxiv.org/abs/2", snippet=""),
    }
    raw = {
        "topic": "t",
        "sections": [
            {
                "section_id": "sec_a",
                "facet": "papers",
                "title": "t",
                "content": "First uses [R2], then [R1], then [R2] again.",
                "cited_ref_ids": ["R1", "R2"],
                "quant_highlights": [],
            }
        ],
        "citations": [],
    }
    out = ResearcherAgent._reconcile_dossier(raw, pool)
    ids = [c["ref_id"] for c in out["citations"]]
    assert ids == ["R2", "R1"]


@pytest.mark.asyncio
async def test_gap_round_uses_next_ref_index():
    existing = {
        "R1": LockedSource(ref_id="R1", label="L1", url="https://arxiv.org/abs/2401.00001", snippet=""),
    }
    agent, search, llm = _agent()
    agent._job_registries["job1"] = dict(existing)
    agent._job_covered_facets["job1"] = {"papers"}
    agent._job_section_ids["job1"] = ["sec_papers"]

    response = {
        "topic": "t",
        "sections": [
            {
                "section_id": "sec_benchmarks_gap",
                "facet": "benchmarks",
                "title": "bench gap",
                "content": "New numbers [R2] here 2.3x speedup.",
                "cited_ref_ids": ["R2"],
                "quant_highlights": [],
            }
        ],
        "citations": [{"ref_id": "R2", "label": "Auth, B, A title (NeurIPS, 2024)", "url": "https://arxiv.org/abs/2401.00002"}],
    }
    llm._response = response

    out, tokens = await agent.run_researcher("job1", "topic", gap_queries=["need benchmarks"])
    assert tokens == 42
    assert "next_ref_index" not in out  # not a field
    new_ids = list(agent._job_registries["job1"].keys())
    assert "R2" in new_ids
    assert agent._job_section_ids["job1"][-1] == "sec_benchmarks_gap"
    # verify prompt references R{next_ref_index}
    prompt_text = llm.last_kwargs["user_prompt"]
    assert "R2" in prompt_text


@pytest.mark.asyncio
async def test_empty_search_returns_degraded():
    agent, _, _ = _agent()
    agent._search = _FakeSearch([])
    out, tokens = await agent.run_researcher("job2", "topic")
    assert out.get("degraded") is True
    assert tokens == 0


@pytest.mark.asyncio
async def test_full_mode_records_facets():
    response = {
        "topic": "t",
        "sections": [
            {
                "section_id": "sec_papers",
                "facet": "papers",
                "title": "papers",
                "content": "x" * 150 + " [R1]",
                "cited_ref_ids": ["R1"],
                "quant_highlights": [],
            }
        ],
        "citations": [{"ref_id": "R1", "label": "x", "url": "https://arxiv.org/abs/1"}],
    }
    agent, _, _ = _agent(response)
    out, _ = await agent.run_researcher("job3", "topic")
    assert "papers" in agent._job_covered_facets["job3"]
    assert agent._job_section_ids["job3"] == ["sec_papers"]


def test_full_prompt_includes_pool():
    agent, _, _ = _agent()
    pool = [LockedSource(ref_id="R1", label="Auth, A (2024)", url="https://arxiv.org/abs/1", snippet="s")]
    text = agent._render_full_user_prompt("topic", "zh-CN", pool)
    assert "VERIFIED SOURCE POOL" in text
    assert "R1" in text
    assert "min_valid_citations" in text
    assert "min_quant_metrics: 4" in text


def test_gap_prompt_includes_next_ref_index():
    agent, _, _ = _agent()
    new_pool = [LockedSource(ref_id="R6", label="L6", url="https://arxiv.org/abs/6", snippet="s")]
    text = agent._render_gap_user_prompt(
        prompt="topic",
        language="en-US",
        gap_queries=["missing benchmarks"],
        existing_registry={},
        covered_facets=["papers"],
        existing_section_ids=["sec_papers"],
        new_pool=new_pool,
        next_ref_index=6,
    )
    assert "R6" in text
    assert "ref_id starts at R6" in text
    assert "missing benchmarks" in text
    assert "papers" in text


class _MultiResponseLlm:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def generate_json(self, *, system_prompt, user_prompt, json_schema, temperature=0.15):
        self.calls.append(
            {
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "temperature": temperature,
            }
        )
        return dict(self._responses.pop(0)), 42


@pytest.mark.asyncio
async def test_zero_citation_repair_regenerates_with_pool_context():
    first = {
        "topic": "t",
        "sections": [
            {
                "section_id": "sec_papers",
                "facet": "papers",
                "title": "papers",
                "content": "Ungrounded claim without any ref markers.",
                "cited_ref_ids": [],
                "quant_highlights": [],
            }
        ],
        "citations": [],
    }
    second = {
        "topic": "t",
        "sections": [
            {
                "section_id": "sec_papers",
                "facet": "papers",
                "title": "papers",
                "content": "Grounded claim [R1] with 2.3x speedup [R2].",
                "cited_ref_ids": ["R1", "R2"],
                "quant_highlights": [],
            }
        ],
        "citations": [{"ref_id": "R1", "label": "x", "url": "https://arxiv.org/abs/1"}],
    }
    llm = _MultiResponseLlm([{"queries_en": ["q en"], "queries_zh": ["q zh"]}, first, second])
    hits = [_hit(i) for i in range(1, 6)]
    agent = ResearcherAgent(search_tool=_FakeSearch(hits), llm=llm)

    out, tokens = await agent.run_researcher("job9", "topic")

    assert len(llm.calls) == 3
    assert tokens == 84
    repair_prompt = llm.calls[2]["user_prompt"]
    assert "PREVIOUS ATTEMPT REJECTED" in repair_prompt
    assert "VERIFIED SOURCE POOL" in repair_prompt
    assert "arxiv.org/abs/2401.00001" in repair_prompt
    assert len(out["citations"]) >= 1
    assert "[R1]" in out["sections"][0]["content"]


@pytest.mark.asyncio
async def test_zero_citation_no_repair_when_pool_empty():
    empty_sections = {
        "topic": "t",
        "sections": [
            {
                "section_id": "sec_papers",
                "facet": "papers",
                "title": "papers",
                "content": "x",
                "cited_ref_ids": [],
                "quant_highlights": [],
            }
        ],
        "citations": [],
    }
    llm = _MultiResponseLlm([{"queries_en": ["q en"], "queries_zh": ["q zh"]}, empty_sections])
    agent = ResearcherAgent(search_tool=_FakeSearch([]), llm=llm)
    out, tokens = await agent.run_researcher("job10", "topic")
    assert out.get("degraded") is True
    assert tokens == 0
    assert len(llm.calls) == 1


def _cited_response(n, start=1):
    refs = [f"R{i}" for i in range(start, start + n)]
    return {
        "topic": "t",
        "sections": [
            {
                "section_id": f"sec_papers_{i}",
                "facet": "papers",
                "title": f"papers {i}",
                "content": "Grounded claim [%s] with 2.3x speedup." % rid,
                "cited_ref_ids": [rid],
                "quant_highlights": [],
            }
            for i, rid in enumerate(refs, 1)
        ],
        "citations": [
            {"ref_id": rid, "label": f"L{rid}", "url": f"https://arxiv.org/abs/2401.{int(rid[1:]):05d}"}
            for rid in refs
        ],
    }


@pytest.mark.asyncio
async def test_under_floor_citations_trigger_repair():
    llm = _MultiResponseLlm([{"queries_en": ["q en"], "queries_zh": ["q zh"]}, _cited_response(4), _cited_response(5)])
    hits = [_hit(i) for i in range(1, 8)]
    agent = ResearcherAgent(search_tool=_FakeSearch(hits), llm=llm)

    out, tokens = await agent.run_researcher("job11", "topic")

    assert len(llm.calls) == 3
    assert tokens == 84
    repair_prompt = llm.calls[2]["user_prompt"]
    assert "only 4 valid citations" in repair_prompt
    assert "at least 5 DISTINCT pool entries" in repair_prompt
    assert len(out["citations"]) == 5


@pytest.mark.asyncio
async def test_repair_cap_required_to_pool_size():
    llm = _MultiResponseLlm([{"queries_en": ["q en"], "queries_zh": ["q zh"]}, _cited_response(4), _cited_response(2, start=1)])
    hits = [_hit(1), _hit(2)]
    agent = ResearcherAgent(search_tool=_FakeSearch(hits), llm=llm)

    out, _ = await agent.run_researcher("job12", "topic")

    assert len(llm.calls) == 3
    assert "at least 2 DISTINCT pool entries" in llm.calls[2]["user_prompt"]
