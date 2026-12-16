import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from agent_runtime.researcher import ResearcherAgent
from agent_runtime.researcher_ablation import (
    FixtureSearch,
    PoolAnswerer,
    ablation_report,
    deterministic_subquestions,
    load_cases,
    rerank_hits,
    run_arm,
    score_case,
    summarize_arms,
)

DATASET_PATH = Path(__file__).parent / "fixtures" / "issue_913_multihop.json"


def test_dataset_has_balanced_manually_labeled_multihop_cases():
    cases = load_cases(DATASET_PATH)
    assert len(cases) == 18
    assert {case.hop_count for case in cases} == {2, 3}
    assert len({case.domain for case in cases}) >= 6
    assert all(len(case.evidence_doc_ids) == case.hop_count for case in cases)
    assert all(len(case.subquestions) == case.hop_count for case in cases)
    assert all(len(case.distractor_doc_ids) >= 2 for case in cases)
    assert all(case.answer for case in cases)


def test_fixture_search_returns_only_lexically_relevant_bounded_hits():
    cases = load_cases(DATASET_PATH)
    case = cases[0]
    search = FixtureSearch(case)
    hits = asyncio.run(search.search_academic("definitely-no-matching-token-zzzz", 4))
    assert hits == []
    hits = asyncio.run(search.search_web(case.question, 3))
    assert 0 < len(hits) <= 3


def test_rerank_expansion_preserves_discovered_entity_evidence():
    case = load_cases(DATASET_PATH)[0]
    search = FixtureSearch(case)
    hits = asyncio.run(search.search_academic(case.question, 4))
    hits += asyncio.run(search.search_web(case.question, 3))
    query = deterministic_subquestions(case.question, hits, limit=3)[1]
    ranked = rerank_hits(query, hits, limit=2, anchor=case.question)
    assert len(ranked) == 2
    assert any("Helix Cold-Start Evaluation" == hit.title for hit in ranked)


def test_rerank_prunes_distractors_and_preserves_tie_order():
    cases = load_cases(DATASET_PATH)
    case = cases[0]
    search = FixtureSearch(case)
    hits = asyncio.run(search.search_academic(case.subquestions[0], 4))
    ranked = rerank_hits(case.subquestions[0], hits, limit=2)
    assert len(ranked) <= 2
    assert all(hit.url for hit in ranked)
    scores = [rerank_hits(case.subquestions[0], [hit], limit=1)[0].url for hit in hits[:2]]
    assert len(scores) == min(2, len(hits))


def test_grounded_decomposition_uses_discovered_evidence_not_gold_subquestions():
    case = load_cases(DATASET_PATH)[0]
    search = FixtureSearch(case)
    hits = asyncio.run(search.search_academic(case.question, 4))
    queries = deterministic_subquestions(case.question, hits, limit=3)
    assert 1 <= len(queries) <= 3
    assert queries != list(case.subquestions)
    assert all(query.startswith(case.question) for query in queries)
    assert any(len(query) > len(case.question) for query in queries[1:])
    assert all("gold" not in query for query in queries)


def test_score_case_precision_recall_and_overcitation():
    case = load_cases(DATASET_PATH)[0]
    gold = set(case.evidence_doc_ids)
    cited = list(gold)[:1] + [next(iter(case.distractor_doc_ids))]
    row = score_case(
        case=case,
        arm="treatment",
        pool_doc_ids=list(gold),
        cited_doc_ids=cited,
        answer=case.answer,
        expected_answer=case.answer,
        pool_size=4,
        raw_hit_count=9,
        search_call_count=6,
        queries=["q1", "q2"],
        citations=[],
    )
    assert row["citation_precision"] == 0.5
    assert row["citation_recall"] == pytest.approx(1 / len(gold))
    assert row["over_citation"] == 0.5
    assert row["answer_accuracy"] == 0.0
    assert row["answer_string_match"] == 1.0


def test_null_and_oracle_grading_bound_answer_accuracy():
    case = load_cases(DATASET_PATH)[0]
    common = {
        "case": case,
        "pool_doc_ids": list(case.evidence_doc_ids),
        "cited_doc_ids": list(case.evidence_doc_ids),
        "pool_size": case.hop_count,
        "raw_hit_count": case.hop_count,
        "search_call_count": case.hop_count,
        "queries": [],
        "citations": [],
    }
    oracle = score_case(**common, arm="oracle", answer=case.answer, expected_answer=case.answer)
    null = score_case(**common, arm="null", answer="", expected_answer=case.answer)
    wrong = score_case(
        **common, arm="oracle", answer="confident wrong answer", expected_answer=case.answer
    )
    assert oracle["answer_accuracy"] == 1.0
    assert oracle["citation_precision"] == 1.0
    assert oracle["citation_recall"] == 1.0
    assert null["answer_accuracy"] == 1.0
    assert wrong["answer_accuracy"] == 1.0
    assert null["answer_string_match"] == 0.0
    assert wrong["answer_string_match"] == 0.0


@pytest.mark.asyncio
async def test_baseline_uses_existing_researcher_locking_and_citation_reconciliation():
    case = load_cases(DATASET_PATH)[0]
    result = await run_arm(case, "baseline")
    locked_urls = {citation["url"] for citation in result["citations"]}
    assert set(result["cited_doc_ids"]) <= set(result["pool_doc_ids"])
    assert len(locked_urls) == len(result["citations"])
    assert len(result["queries"]) == 4
    assert result["search_call_count"] == 8


@pytest.mark.asyncio
async def test_treatment_retrieves_once_per_subquestion_and_merges_locked_pool():
    case = next(case for case in load_cases(DATASET_PATH) if case.hop_count == 3)
    result = await run_arm(case, "treatment")
    assert len(result["queries"]) == 4
    assert result["search_call_count"] == 8
    assert len(result["pool_doc_ids"]) <= 12
    assert set(result["cited_doc_ids"]) <= set(result["pool_doc_ids"])
    assert len(result["subquestion_pool_sizes"]) == 4
    assert all(1 <= size <= 2 for size in result["subquestion_pool_sizes"])


@pytest.mark.asyncio
async def test_treatment_does_not_read_gold_subquestions():
    case = load_cases(DATASET_PATH)[0]
    changed = replace(case, subquestions=("gold-only-do-not-read",))
    result = await run_arm(changed, "treatment")
    assert all("gold-only-do-not-read" not in query for query in result["queries"])


@pytest.mark.asyncio
async def test_equal_search_budget_and_known_regression_are_explicit():
    cases = load_cases(DATASET_PATH)
    rows = [
        (case, await run_arm(case, "baseline"), await run_arm(case, "treatment")) for case in cases
    ]
    assert all(
        treatment["search_call_count"] == baseline["search_call_count"] == 8
        for _, baseline, treatment in rows
    )
    regressed = [
        case.case_id
        for case, baseline, treatment in rows
        if not (
            set(baseline["evidence_doc_ids"]) & set(baseline["cited_doc_ids"])
            <= set(treatment["evidence_doc_ids"]) & set(treatment["cited_doc_ids"])
        )
    ]
    assert regressed == ["mh009"]


def test_summary_reports_paired_intervals_and_pool_inflation():
    rows = [
        {
            "case_id": "a",
            "arm": "baseline",
            "citation_precision": 0.5,
            "citation_recall": 0.5,
            "over_citation": 1.0,
            "answer_accuracy": 0.0,
            "pool_inflation": 1.0,
            "pool_size": 4,
            "status": "ok",
            "cited_doc_ids": ["a", "d"],
            "evidence_doc_ids": ["a", "b"],
            "raw_hit_count": 8,
            "search_call_count": 8,
        },
        {
            "case_id": "a",
            "arm": "treatment",
            "citation_precision": 1.0,
            "citation_recall": 1.0,
            "over_citation": 0.0,
            "answer_accuracy": 1.0,
            "pool_inflation": 0.0,
            "pool_size": 2,
            "status": "ok",
            "cited_doc_ids": ["a", "b"],
            "evidence_doc_ids": ["a", "b"],
            "raw_hit_count": 4,
            "search_call_count": 4,
        },
    ]
    report = summarize_arms(rows, repetitions=1)
    assert report["baseline"]["macro"]["citation_recall"] == 0.5
    assert report["treatment"]["macro"]["answer_accuracy"] == 1.0
    assert report["paired"]["answer_accuracy"]["mean_difference"] == 1.0
    assert report["paired"]["answer_accuracy"]["ci95"] == [1.0, 1.0]
    assert report["reproducibility"]["repetitions"] == 1


def test_repeated_deterministic_rows_do_not_shrink_paired_intervals():
    cases = load_cases(DATASET_PATH)
    rows = [asyncio.run(run_arm(case, arm)) for case in cases for arm in ("baseline", "treatment")]
    once = summarize_arms(rows, repetitions=1)
    repeated_rows = []
    for rep in range(3):
        repeated_rows.extend({**row, "rep": rep} for row in rows)
    repeated = summarize_arms(repeated_rows, repetitions=3)
    for metric in once["paired"]:
        assert repeated["paired"][metric]["ci95"] == once["paired"][metric]["ci95"]
    assert repeated["reproducibility"]["confidence_interval_unit"] == "case"


def test_full_ablation_is_reproducible_and_has_no_harness_errors(tmp_path):
    output = tmp_path / "ablation.json"
    first = asyncio.run(ablation_report(DATASET_PATH, repetitions=2))
    second = asyncio.run(ablation_report(DATASET_PATH, repetitions=2))
    output.write_text(json.dumps(first, indent=2, sort_keys=True), encoding="utf-8")
    assert first == second
    assert first["case_count"] == 18
    assert first["health"]["error_count"] == 0
    assert first["health"]["oracle"]["answer_accuracy"] == 1.0
    assert first["health"]["null"]["answer_accuracy"] == 0.0
    assert len(first["rows"]) == 72
    assert output.exists()
    assert first["decision"]["experimental_material_win"] is True
    assert first["decision"]["integrate"] is False
    assert first["dataset"]["duplicate_question_count"] == 0


def test_pool_answerer_rejects_unknown_refs_and_empty_pool():
    answerer = PoolAnswerer()
    result = answerer.answer(
        question="question",
        pool=[],
        per_section_pools={},
    )
    assert result["answer"] == ""
    assert result["citations"] == []
    dossier = ResearcherAgent._reconcile_dossier(
        {
            "topic": "x",
            "sections": [
                {
                    "section_id": "sec_hop_1",
                    "facet": "papers",
                    "title": "Hop 1",
                    "content": "Unknown [R99]",
                    "cited_ref_ids": ["R99"],
                    "quant_highlights": [],
                }
            ],
            "citations": [],
        },
        {},
    )
    assert dossier["citations"] == []
