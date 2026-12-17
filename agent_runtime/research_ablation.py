from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from fusion_contracts import RawSearchHit

logger = logging.getLogger(__name__)

MAX_SUBQUESTIONS = 5
DECOMPOSE_SYSTEM_PROMPT = (
    "You decompose a research question into atomic subquestions suitable for "
    "independent literature retrieval. Each subquestion must be self-contained "
    "(no pronouns referring to the other subquestions), cover one fact or "
    "relationship, and together cover the original question. Output JSON only."
)
DECOMPOSE_SCHEMA = {
    "type": "object",
    "properties": {
        "subquestions": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": MAX_SUBQUESTIONS,
        }
    },
    "required": ["subquestions"],
    "additionalProperties": False,
}


@dataclass
class MetricsResult:
    citation_precision: float
    citation_recall: float
    over_citation_rate: float

    def to_dict(self) -> dict[str, float]:
        return {
            "citation_precision": self.citation_precision,
            "citation_recall": self.citation_recall,
            "over_citation_rate": self.over_citation_rate,
        }


async def decompose_query(
    llm: Any,
    question: str,
    max_subquestions: int = MAX_SUBQUESTIONS,
) -> list[str]:
    # Deterministic fallback: any LLM failure or malformed output degrades to
    # the original single query so the ablation always produces a pool.
    try:
        result, _tokens = await llm.generate_json(
            system_prompt=DECOMPOSE_SYSTEM_PROMPT,
            user_prompt=(
                f"Research question: {question}\n"
                f"Produce at most {max_subquestions} atomic subquestions."
            ),
            json_schema=DECOMPOSE_SCHEMA,
            temperature=0.1,
        )
        raw = result.get("subquestions")
        if not isinstance(raw, list):
            raise ValueError("subquestions must be a list")
        subs: list[str] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, str):
                continue
            text = " ".join(item.split())
            key = text.casefold()
            if not text or key in seen:
                continue
            seen.add(key)
            subs.append(text)
            if len(subs) >= max_subquestions:
                break
        if not subs:
            raise ValueError("no usable subquestions")
        logger.info("decompose_query produced %d subquestions", len(subs))
        return subs
    except Exception as exc:
        logger.warning("decompose_query failed (%s); falling back to single query", exc)
        return [question.strip()]


def _hit_key(hit: RawSearchHit) -> str:
    # URL is the canonical identity (arXiv ids can differ across versions of
    # the same record); fall back to the id only when the url is empty.
    if hit.url:
        return f"url:{hit.url}"
    return f"arxiv:{hit.arxiv_id}"


async def build_decomposed_pool(
    search_tool: Any,
    llm: Any,
    question: str,
    per_subq_max: int = 5,
    max_subquestions: int = MAX_SUBQUESTIONS,
) -> list[RawSearchHit]:
    # Per-subquestion retrieval then merge: dedup by arxiv id (else url),
    # preserve first-seen order, respect the per-subquestion cap so one broad
    # subquestion cannot drown the pool.
    subs = await decompose_query(llm, question, max_subquestions=max_subquestions)
    pool: list[RawSearchHit] = []
    seen: set[str] = set()
    for sub in subs:
        try:
            hits = await search_tool.search_academic(sub, max_results=per_subq_max)
        except Exception as exc:
            logger.warning("sub-question retrieval failed q=%s err=%s", sub, exc)
            hits = []
        for hit in hits:
            key = _hit_key(hit)
            if key in seen:
                continue
            seen.add(key)
            pool.append(hit)
    logger.info("decomposed pool built subquestions=%d hits=%d", len(subs), len(pool))
    return pool


def citation_metrics(
    cited_ids: set[str],
    evidence_ids: set[str],
) -> MetricsResult:
    # Citation precision: fraction of emitted citations backed by evidence.
    # Recall: fraction of the evidence set covered by citations.
    # Over-citation: citations the evidence set does not support.
    relevant = cited_ids & evidence_ids
    precision = len(relevant) / len(cited_ids) if cited_ids else 0.0
    recall = len(relevant) / len(evidence_ids) if evidence_ids else 0.0
    over = len(cited_ids - evidence_ids) / len(cited_ids) if cited_ids else 0.0
    return MetricsResult(
        citation_precision=precision,
        citation_recall=recall,
        over_citation_rate=over,
    )
