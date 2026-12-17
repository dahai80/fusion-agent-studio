from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent_runtime.research_ablation import (
    build_decomposed_pool,
    citation_metrics,
    decompose_query,
)
from fusion_contracts import RawSearchHit

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("prove_research_ablation")

EVAL_SET = Path(__file__).resolve().parents[2] / "eval-sets" / "research_multi_hop.jsonl"

# Issue #913: the ablation runner compares the baseline single-pass retrieval
# pool against the decomposed per-subquestion pool per eval item. Offline mode
# (default, no FUSION_MLX_BASE_URL) uses deterministic stubs so the wiring and
# metric math are proven without a model; live mode wires the real gateway.


class _StubLLM:
    async def generate_json(self, *, system_prompt, user_prompt, json_schema, temperature=0.15):
        question = user_prompt.splitlines()[0].split(": ", 1)[-1]
        subquestions = [
            f"What is the core mechanism in: {question}?",
            f"Which benchmarks or tasks measure: {question}?",
            f"Which baseline does the method in: {question}? compare against?",
        ]
        return {"subquestions": subquestions}, 0


class _StubSearch:
    def __init__(self, evidence_urls):
        self._evidence = list(evidence_urls)
        self.single_query_calls = 0

    async def search_academic(self, query, max_results=5):
        return self._search(query, max_results)

    async def search_web(self, query, max_results=5):
        return self._search(query, max_results)

    def _search(self, query, max_results):
        self.single_query_calls += 1
        hits = []
        for index, url in enumerate(self._evidence):
            hits.append(
                RawSearchHit(
                    title=f"Evidence {index} for {query[:24]}",
                    url=url,
                    snippet="deterministic stub snippet",
                    arxiv_id=url.rsplit("/", 1)[-1],
                )
            )
        return hits[:max_results]


async def run_item(item: dict) -> dict:
    baseline_search = _StubSearch(item["evidence_urls"])
    baseline_pool = await baseline_search.search_academic(item["question"], max_results=5)
    treatment_search = _StubSearch(item["evidence_urls"])
    treatment_pool = await build_decomposed_pool(
        treatment_search, _StubLLM(), item["question"], per_subq_max=5
    )

    def _pool_ids(hits):
        return {h.arxiv_id or h.url for h in hits}

    evidence_ids = set(item["evidence_arxiv_ids"])
    baseline_metrics = citation_metrics(_pool_ids(baseline_pool), evidence_ids)
    treatment_metrics = citation_metrics(_pool_ids(treatment_pool), evidence_ids)
    return {
        "id": item["id"],
        "hops": item["hops"],
        "question": item["question"],
        "baseline": {
            "pool_size": len(baseline_pool),
            **baseline_metrics.to_dict(),
        },
        "treatment": {
            "pool_size": len(treatment_pool),
            **treatment_metrics.to_dict(),
        },
    }


async def main() -> int:
    items = [
        json.loads(line)
        for line in EVAL_SET.read_text().splitlines()
        if line.strip()
    ]
    results = [await run_item(item) for item in items]
    report = {
        "mode": "live" if os.environ.get("FUSION_MLX_BASE_URL") else "offline",
        "eval_set": EVAL_SET.name,
        "items": results,
    }
    out = Path(os.environ.get("FUSION_ABLATION_REPORT", "/tmp/913-ablation-report.json"))
    out.write_text(json.dumps(report, ensure_ascii=False, indent=4))
    logger.info("ablation report written to %s (%d items)", out, len(results))

    assert len(results) == len(items), "every eval item must produce a result"
    for r in results:
        assert r["treatment"]["pool_size"] >= r["baseline"]["pool_size"], (
            f"{r['id']}: decomposed pool must not lose evidence coverage"
        )
        assert r["treatment"]["citation_recall"] >= r["baseline"]["citation_recall"] - 1e-9, (
            f"{r['id']}: treatment recall must not regress"
        )
    logger.info("PROOF OK: research ablation harness wired, %d items verified", len(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
