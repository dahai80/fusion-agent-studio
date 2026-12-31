from __future__ import annotations

import asyncio
import json
import logging
import re
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_runtime.researcher import (
    LockedSource,
    RawSearchHit,
    ResearcherAgent,
)

logger = logging.getLogger(__name__)

TOKEN_RE = re.compile(r"[a-z0-9]+")
STOP_WORDS = {
    "a",
    "after",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "both",
    "by",
    "change",
    "did",
    "does",
    "effect",
    "family",
    "followed",
    "for",
    "from",
    "gain",
    "how",
    "in",
    "introduced",
    "is",
    "measured",
    "much",
    "of",
    "on",
    "or",
    "paper",
    "rate",
    "reach",
    "reduced",
    "reported",
    "resulted",
    "score",
    "the",
    "to",
    "used",
    "using",
    "what",
    "which",
    "with",
}


@dataclass(frozen=True)
class MultiHopCase:
    case_id: str
    domain: str
    question: str
    answer: str
    hop_count: int
    subquestions: tuple[str, ...]
    documents: tuple[dict[str, Any], ...]
    evidence_doc_ids: tuple[str, ...]
    distractor_doc_ids: tuple[str, ...]

    @property
    def document_by_id(self) -> dict[str, dict[str, Any]]:
        return {doc["doc_id"]: doc for doc in self.documents}


@dataclass(frozen=True)
class RetrievalTrace:
    queries: tuple[str, ...]
    raw_hits: tuple[RawSearchHit, ...]
    pool: tuple[LockedSource, ...]
    per_section_pools: dict[str, list[LockedSource]]
    search_call_count: int
    subquestion_pool_sizes: tuple[int, ...]


class FixtureSearch:
    def __init__(self, case: MultiHopCase) -> None:
        self._documents = case.documents
        self.calls: list[tuple[str, str, int]] = []

    async def search_academic(self, query: str, max_results: int = 5) -> list[RawSearchHit]:
        return self._search("academic", query, max_results)

    async def search_web(self, query: str, max_results: int = 5) -> list[RawSearchHit]:
        return self._search("web", query, max_results)

    def _search(self, channel: str, query: str, max_results: int) -> list[RawSearchHit]:
        self.calls.append((channel, query, max_results))
        query_terms = _terms(query)
        scored = []
        for position, doc in enumerate(self._documents):
            if channel not in doc["channels"]:
                continue
            doc_terms = _terms(f"{doc['title']} {doc['snippet']} {' '.join(doc['aliases'])}")
            overlap = len(query_terms & doc_terms)
            if overlap < 2:
                continue
            score = overlap / max(1, len(query_terms))
            scored.append((-score, position, doc))
        scored.sort(key=lambda item: (item[0], item[1]))
        hits = [
            RawSearchHit(
                title=doc["title"],
                authors=doc["authors"],
                year=doc["year"],
                venue=doc["venue"],
                url=doc["url"],
                snippet=doc["snippet"],
            )
            for _, _, doc in scored[:max_results]
        ]
        logger.debug(
            "fixture search channel=%s terms=%d hits=%d limit=%d",
            channel,
            len(query_terms),
            len(hits),
            max_results,
        )
        return hits


class PoolAnswerer:
    def answer(
        self,
        *,
        question: str,
        pool: list[LockedSource] | tuple[LockedSource, ...],
        per_section_pools: dict[str, list[LockedSource]],
    ) -> dict[str, Any]:
        sections = []
        for index, (section_id, sources) in enumerate(per_section_pools.items(), start=1):
            if not sources:
                continue
            ref_ids = [source.ref_id for source in sources]
            snippets = " ".join(source.snippet for source in sources)
            markers = " ".join(f"[{ref_id}]" for ref_id in ref_ids)
            sections.append(
                {
                    "section_id": section_id,
                    "facet": "papers",
                    "title": f"Evidence hop {index}",
                    "content": f"{snippets} {markers}",
                    "cited_ref_ids": ref_ids,
                    "quant_highlights": [],
                }
            )
        raw = {"topic": question[:120], "sections": sections, "citations": []}
        clean = ResearcherAgent._reconcile_dossier(raw, {s.ref_id: s for s in pool})
        answer = " ".join(section["content"] for section in clean["sections"])
        return {"answer": answer, "citations": clean["citations"], "dossier": clean}


def _terms(text: str) -> set[str]:
    return {token for token in TOKEN_RE.findall(text.lower()) if token not in STOP_WORDS}


def load_cases(path: str | Path) -> list[MultiHopCase]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = []
    for raw in payload["cases"]:
        cases.append(
            MultiHopCase(
                case_id=raw["case_id"],
                domain=raw["domain"],
                question=raw["question"],
                answer=raw["answer"],
                hop_count=raw["hop_count"],
                subquestions=tuple(raw["subquestions"]),
                documents=tuple(raw["documents"]),
                evidence_doc_ids=tuple(raw["evidence_doc_ids"]),
                distractor_doc_ids=tuple(raw["distractor_doc_ids"]),
            )
        )
    logger.info("loaded multi-hop cases count=%d path=%s", len(cases), path)
    return cases


def curated_subquestions(case: MultiHopCase) -> list[str]:
    return list(case.subquestions)


def deterministic_subquestions(
    question: str,
    seed_hits: list[RawSearchHit],
    *,
    limit: int,
) -> list[str]:
    question_terms = _terms(question)
    candidates = []
    for position, hit in enumerate(seed_hits):
        hit_terms = _terms(f"{hit.title} {hit.snippet}")
        overlap = len(question_terms & hit_terms)
        if overlap == 0:
            continue
        new_terms = hit_terms - question_terms
        if not new_terms:
            continue
        expansion = " ".join(
            token for token in TOKEN_RE.findall(hit.snippet.lower()) if token in new_terms
        )
        candidates.append((-overlap, -len(new_terms), position, f"{question} {expansion}"))
    candidates.sort(key=lambda item: item[:3])
    queries = [question]
    seen = {question}
    for _, _, _, query in candidates:
        if query not in seen:
            queries.append(query)
            seen.add(query)
        if len(queries) >= limit:
            break
    return queries[:limit]


def _overlap_score(query: str, hit: RawSearchHit) -> float:
    query_terms = _terms(query)
    hit_terms = _terms(f"{hit.title} {hit.snippet}")
    if not query_terms:
        return 0.0
    return len(query_terms & hit_terms) / len(query_terms)


def rerank_hits(
    query: str,
    hits: list[RawSearchHit],
    limit: int,
    *,
    anchor: str | None = None,
) -> list[RawSearchHit]:
    expansion_terms = _terms(query) - _terms(anchor or "")

    def score(hit: RawSearchHit) -> tuple[float, float]:
        hit_terms = _terms(f"{hit.title} {hit.snippet}")
        expansion_overlap = (
            len(expansion_terms & hit_terms) / len(expansion_terms) if expansion_terms else 0.0
        )
        return expansion_overlap, _overlap_score(query, hit)

    scored = [
        (-score(hit)[0], -score(hit)[1], index, hit)
        for index, hit in enumerate(hits)
        if _overlap_score(query, hit) >= 0.20
    ]
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [hit for _, _, _, hit in scored[:limit]]


def _doc_id_for_url(case: MultiHopCase, url: str) -> str:
    for doc in case.documents:
        if doc["url"] == url:
            return doc["doc_id"]
    raise ValueError(f"pool URL missing from case fixture: {url}")


def _baseline_queries(question: str) -> list[str]:
    # ablation must stay deterministic (reproducible measurement) — use the
    # deterministic fallback path, not the model-driven derivation. English
    # facet queries only, preserving the pinned 8-call search budget
    # (4 queries × academic+web legs) the ablation contract compares against.
    en, _zh, _topic_en = ResearcherAgent._fallback_queries(question)
    return en


async def _retrieve_baseline(case: MultiHopCase) -> RetrievalTrace:
    search = FixtureSearch(case)
    queries = _baseline_queries(case.question)
    agent = ResearcherAgent(search_tool=search, llm=PoolAnswerer())
    raw_hits = await agent._gather_search_hits(queries, queries)
    pool = agent._lock_source_pool(raw_hits, {}, start_index=1)
    return RetrievalTrace(
        queries=tuple(queries),
        raw_hits=tuple(raw_hits),
        pool=tuple(pool),
        per_section_pools={"sec_hop_1": pool},
        search_call_count=len(search.calls),
        subquestion_pool_sizes=(len(pool),),
    )


async def _retrieve_treatment(case: MultiHopCase) -> RetrievalTrace:
    search = FixtureSearch(case)
    seed_batches = await asyncio.gather(
        search.search_academic(case.question, max_results=4),
        search.search_web(case.question, max_results=3),
    )
    seed_hits = [hit for batch in seed_batches for hit in batch]
    queries = deterministic_subquestions(case.question, seed_hits, limit=4)
    agent = ResearcherAgent(search_tool=search, llm=PoolAnswerer())
    placeholder_queries = _baseline_queries(case.question)
    for query in placeholder_queries[len(queries) :]:
        await asyncio.gather(
            search.search_academic(query, max_results=4),
            search.search_web(query, max_results=3),
        )
    merged_hits: list[RawSearchHit] = []
    seen_urls: set[str] = set()
    per_section_hits: dict[str, list[RawSearchHit]] = {}
    sizes = []
    for index, query in enumerate(queries, start=1):
        if index == 1:
            batches = seed_batches
        else:
            batches = await asyncio.gather(
                search.search_academic(query, max_results=4),
                search.search_web(query, max_results=3),
            )
        hits = [hit for batch in batches for hit in batch]
        unique_hits = []
        query_urls: set[str] = set()
        for hit in hits:
            normalized = hit.url.rstrip("/").lower()
            if normalized not in query_urls:
                unique_hits.append(hit)
                query_urls.add(normalized)
        reranked = rerank_hits(
            query,
            unique_hits,
            limit=1 if index == 1 else 2,
            anchor=case.question,
        )
        per_section_hits[f"sec_hop_{index}"] = reranked
        sizes.append(len(reranked))
        for hit in reranked:
            normalized = hit.url.rstrip("/").lower()
            if normalized not in seen_urls:
                merged_hits.append(hit)
                seen_urls.add(normalized)
    pool = agent._lock_source_pool(merged_hits, {}, start_index=1)
    by_url = {source.url: source for source in pool}
    per_section_pools = {
        section_id: [by_url[hit.url] for hit in hits if hit.url in by_url]
        for section_id, hits in per_section_hits.items()
    }
    return RetrievalTrace(
        queries=tuple(queries),
        raw_hits=tuple(merged_hits),
        pool=tuple(pool),
        per_section_pools=per_section_pools,
        search_call_count=len(search.calls),
        subquestion_pool_sizes=tuple(sizes),
    )


async def run_arm(case: MultiHopCase, arm: str) -> dict[str, Any]:
    if arm == "baseline":
        trace = await _retrieve_baseline(case)
    elif arm == "treatment":
        trace = await _retrieve_treatment(case)
    elif arm == "null":
        trace = await _retrieve_baseline(case)
    elif arm == "oracle":
        evidence_urls = {case.document_by_id[doc_id]["url"] for doc_id in case.evidence_doc_ids}
        pool = ResearcherAgent._lock_source_pool(
            [
                RawSearchHit(
                    title=doc["title"],
                    authors=doc["authors"],
                    year=doc["year"],
                    venue=doc["venue"],
                    url=doc["url"],
                    snippet=doc["snippet"],
                )
                for doc in case.documents
                if doc["url"] in evidence_urls
            ],
            {},
            start_index=1,
        )
        trace = RetrievalTrace(
            queries=curated_subquestions(case),
            raw_hits=tuple(),
            pool=tuple(pool),
            per_section_pools={"sec_hop_1": pool},
            search_call_count=0,
            subquestion_pool_sizes=(len(pool),),
        )
    else:
        raise ValueError(f"unknown ablation arm: {arm}")
    if arm == "oracle":
        output = {
            "answer": case.answer,
            "citations": [
                {"ref_id": source.ref_id, "label": source.label, "url": source.url}
                for source in trace.pool
            ],
        }
        cited_doc_ids = list(case.evidence_doc_ids)
    elif arm == "null":
        output = {"answer": "", "citations": []}
        cited_doc_ids = []
    else:
        output = PoolAnswerer().answer(
            question=case.question,
            pool=list(trace.pool),
            per_section_pools=trace.per_section_pools,
        )
        cited_doc_ids = [_doc_id_for_url(case, citation["url"]) for citation in output["citations"]]
    pool_doc_ids = [_doc_id_for_url(case, source.url) for source in trace.pool]
    return score_case(
        case=case,
        arm=arm,
        pool_doc_ids=pool_doc_ids,
        cited_doc_ids=cited_doc_ids,
        answer=output["answer"],
        expected_answer=case.answer,
        pool_size=len(trace.pool),
        raw_hit_count=len(trace.raw_hits),
        search_call_count=trace.search_call_count,
        queries=list(trace.queries),
        citations=output["citations"],
        subquestion_pool_sizes=list(trace.subquestion_pool_sizes),
    )


def score_case(
    *,
    case: MultiHopCase,
    arm: str,
    pool_doc_ids: list[str],
    cited_doc_ids: list[str],
    answer: str,
    expected_answer: str,
    pool_size: int,
    raw_hit_count: int,
    search_call_count: int,
    queries: list[str],
    citations: list[dict[str, Any]],
    subquestion_pool_sizes: list[int] | None = None,
) -> dict[str, Any]:
    gold = set(case.evidence_doc_ids)
    cited = set(cited_doc_ids)
    true_positive = len(gold & cited)
    precision = true_positive / len(cited) if cited else 0.0
    recall = true_positive / len(gold) if gold else 0.0
    over_citation = len(cited - gold) / len(cited) if cited else 0.0
    answer_terms = _terms(expected_answer)
    answer_string_match = float(bool(answer_terms) and answer_terms <= _terms(answer))
    answer_accuracy = float(bool(gold) and gold <= cited)
    pool_inflation = max(0, len(set(pool_doc_ids) - gold)) / len(gold)
    return {
        "case_id": case.case_id,
        "domain": case.domain,
        "hop_count": case.hop_count,
        "arm": arm,
        "question": case.question,
        "expected_answer": expected_answer,
        "answer": answer,
        "evidence_doc_ids": list(gold),
        "pool_doc_ids": pool_doc_ids,
        "cited_doc_ids": cited_doc_ids,
        "citation_precision": precision,
        "citation_recall": recall,
        "over_citation": over_citation,
        "answer_accuracy": answer_accuracy,
        "answer_string_match": answer_string_match,
        "pool_inflation": pool_inflation,
        "pool_size": pool_size,
        "raw_hit_count": raw_hit_count,
        "search_call_count": search_call_count,
        "queries": queries,
        "citations": citations,
        "subquestion_pool_sizes": subquestion_pool_sizes or [],
        "status": "ok",
        "error_class": None,
    }


METRICS = (
    "citation_precision",
    "citation_recall",
    "over_citation",
    "answer_accuracy",
    "pool_inflation",
)


def _ci95(values: list[float]) -> list[float]:
    if len(values) <= 1:
        value = values[0] if values else 0.0
        return [value, value]
    margin = 1.96 * statistics.stdev(values) / (len(values) ** 0.5)
    mean = statistics.mean(values)
    return [mean - margin, mean + margin]


def summarize_arms(rows: list[dict[str, Any]], repetitions: int) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    row_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        if row["status"] == "ok":
            row_groups.setdefault((row["arm"], row["case_id"]), []).append(row)
    case_rows = []
    for group in row_groups.values():
        averaged = dict(group[0])
        for key, value in group[0].items():
            if isinstance(value, (int, float)):
                averaged[key] = statistics.mean(row[key] for row in group)
        case_rows.append(averaged)
    for arm in ("baseline", "treatment"):
        arm_rows = [row for row in case_rows if row["arm"] == arm]
        micro_tp = sum(
            len(set(row["cited_doc_ids"]) & set(row["evidence_doc_ids"])) for row in arm_rows
        )
        micro_cited = sum(len(set(row["cited_doc_ids"])) for row in arm_rows)
        micro_gold = sum(len(set(row["evidence_doc_ids"])) for row in arm_rows)
        summary[arm] = {
            "case_count": len(arm_rows),
            "macro": {
                metric: statistics.mean(row[metric] for row in arm_rows) for metric in METRICS
            },
            "macro_ci95": {metric: _ci95([row[metric] for row in arm_rows]) for metric in METRICS},
            "micro": {
                "citation_precision": micro_tp / micro_cited if micro_cited else 0.0,
                "citation_recall": micro_tp / micro_gold if micro_gold else 0.0,
            },
            "absolute": {
                "pool_size": statistics.mean(row["pool_size"] for row in arm_rows),
                "raw_hit_count": statistics.mean(row["raw_hit_count"] for row in arm_rows),
                "search_call_count": statistics.mean(row["search_call_count"] for row in arm_rows),
            },
        }
    paired = {}
    baseline_rows: dict[str, list[dict[str, Any]]] = {}
    treatment_rows: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row["arm"] == "baseline" and row["status"] == "ok":
            baseline_rows.setdefault(row["case_id"], []).append(row)
        if row["arm"] == "treatment" and row["status"] == "ok":
            treatment_rows.setdefault(row["case_id"], []).append(row)
    shared_keys = sorted(set(baseline_rows) & set(treatment_rows))
    for metric in (*METRICS, "pool_size"):
        differences = [
            statistics.mean(row[metric] for row in treatment_rows[key])
            - statistics.mean(row[metric] for row in baseline_rows[key])
            for key in shared_keys
        ]
        paired[metric] = {
            "mean_difference": statistics.mean(differences) if differences else 0.0,
            "ci95": _ci95(differences),
            "improved_case_count": sum(
                difference > 0
                if metric not in {"over_citation", "pool_inflation", "pool_size"}
                else difference < 0
                for difference in differences
            ),
            "regressed_case_count": sum(
                difference < 0
                if metric not in {"over_citation", "pool_inflation", "pool_size"}
                else difference > 0
                for difference in differences
            ),
        }
    summary["paired"] = paired
    summary["reproducibility"] = {
        "repetitions": repetitions,
        "paired_case_count": len(shared_keys),
        "confidence_interval_unit": "case",
        "deterministic_grader": True,
        "search_fixture": "lexical-overlap",
        "answerer": "citation-restricted-pool-concatenation",
    }
    return summary


def _decision(summary: dict[str, Any]) -> dict[str, Any]:
    recall = summary["paired"]["citation_recall"]
    precision = summary["paired"]["citation_precision"]
    accuracy = summary["paired"]["answer_accuracy"]
    over_citation = summary["paired"]["over_citation"]
    material_win = (
        recall["mean_difference"] > 0
        and recall["ci95"][0] > 0
        and accuracy["mean_difference"] >= 0
        and precision["mean_difference"] >= 0
        and over_citation["mean_difference"] <= 0
    )
    return {
        "integrate": False,
        "experimental_material_win": material_win,
        "reason": (
            "Deterministic synthetic win requires real-model acceptance before integration."
            if material_win
            else "No material deterministic win; keep Researcher behavior unchanged."
        ),
        "acceptance_required": [
            "actual loaded local model on port 11434",
            "model-assisted decomposition versus curated decomposition",
            "natural-language answer and citation grading on an independent held-out set",
            "per-section evidence bundle consumer acceptance",
        ],
    }


async def ablation_report(dataset_path: str | Path, repetitions: int = 3) -> dict[str, Any]:
    cases = load_cases(dataset_path)
    rows = []
    errors = []
    for rep in range(repetitions):
        for case in cases:
            for arm in ("baseline", "treatment"):
                try:
                    row = await asyncio.wait_for(run_arm(case, arm), timeout=5)
                    row["rep"] = rep
                    rows.append(row)
                except Exception as exc:
                    logger.exception(
                        "ablation case failed case=%s arm=%s rep=%d", case.case_id, arm, rep
                    )
                    errors.append(
                        {
                            "case_id": case.case_id,
                            "arm": arm,
                            "rep": rep,
                            "error_class": "harness",
                            "message": str(exc),
                        }
                    )
    health_rows = {}
    for arm in ("oracle", "null"):
        arm_rows = []
        for case in cases:
            row = await run_arm(case, arm)
            arm_rows.append(row)
        health_rows[arm] = {
            "citation_precision": statistics.mean(row["citation_precision"] for row in arm_rows),
            "citation_recall": statistics.mean(row["citation_recall"] for row in arm_rows),
            "answer_accuracy": statistics.mean(row["answer_accuracy"] for row in arm_rows),
        }
    summary = summarize_arms(rows, repetitions)
    report = {
        "schema_version": 1,
        "issue": 913,
        "evaluation_scope": "deterministic synthetic multi-hop retrieval and citation-pool ablation",
        "dataset": {
            "path": str(dataset_path),
            "case_count": len(cases),
            "gold_provenance": "manually authored synthetic evidence and answers",
            "hop_counts": {
                str(hops): sum(case.hop_count == hops for case in cases) for hops in (2, 3)
            },
            "domains": sorted({case.domain for case in cases}),
            "duplicate_question_count": len(cases) - len({case.question for case in cases}),
            "duplicate_case_id_count": len(cases) - len({case.case_id for case in cases}),
        },
        "case_count": len(cases),
        "health": {
            "error_count": len(errors),
            "errors": errors,
            "oracle": health_rows["oracle"],
            "null": health_rows["null"],
        },
        "metrics": summary,
        "decision": _decision(summary),
        "limitations": [
            "Synthetic fixtures isolate retrieval mechanics and do not estimate live-web generalization.",
            "Curated subquestions are audit labels only and never feed the grounded treatment.",
            "Pool-concatenation answers expose retrieved evidence; answer_accuracy means all gold evidence is cited.",
            "Deterministic pool concatenation cites every selected source and does not measure live LLM citation selection.",
            "Unused treatment queries trigger fallback searches to equalize the eight-call budget; their hits are discarded.",
            "ResearcherAgent has no production caller in this revision; no rollout is claimed.",
        ],
        "rows": rows,
    }
    logger.info(
        "ablation complete cases=%d repetitions=%d rows=%d errors=%d integrate=%s",
        len(cases),
        repetitions,
        len(rows),
        len(errors),
        report["decision"]["integrate"],
    )
    return report
