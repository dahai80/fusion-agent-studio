"""Issue cowork#973: researcher result carries the derived English topic.

The cowork topical gate needs the derived topic_en Latin words so a Chinese
prompt can pass against an English evidence corpus.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fusion_contracts import RawSearchHit

from tests.test_issue_996_research_retrieval import _agent, _TopicLlm

ZO_PROMPT = "帮我洞察华为昇腾，输出一个pptx格式报告"


class _HitSearch:
    def __init__(self):
        self.academic = []
        self.web = []

    async def search_academic(self, query, max_results=5):
        self.academic.append(query)
        return [
            RawSearchHit(
                title=f"Ascend NPU study for {query}",
                authors="Lee",
                year=2025,
                venue="arXiv",
                url=f"https://arxiv.org/abs/2501.0{len(self.academic):03d}",
                snippet="Ascend NPU architecture analysis",
            )
        ]

    async def search_web(self, query, max_results=5):
        self.web.append(query)
        return []


@pytest.mark.asyncio
async def test_dossier_carries_derived_topic_en():
    agent = _agent(_TopicLlm(), _HitSearch())
    dossier, _ = await agent.run_researcher("job-973", ZO_PROMPT)
    assert dossier.get("topic_en") == "Huawei Ascend NPU"


class _DeriveFailLlm:
    def __init__(self):
        self.calls = 0

    async def generate_json(self, *, system_prompt, user_prompt, json_schema, temperature=0.15):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("derivation down")
        return {"topic": "华为昇腾", "sections": [], "citations": []}, 10


@pytest.mark.asyncio
async def test_deterministic_fallback_carries_latin_topic_en():
    agent = _agent(_DeriveFailLlm(), _HitSearch())
    dossier, _ = await agent.run_researcher("job-973b", "帮我洞察 Huawei Ascend，输出一个pptx")
    assert "huawei" in str(dossier.get("topic_en", "")).lower()
