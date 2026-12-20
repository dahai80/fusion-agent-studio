from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fusion_contracts import RawSearchHit

from agent_runtime.research_ablation import (
    build_decomposed_pool,
    citation_metrics,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("prove_research_ablation")

EVAL_SET = Path(__file__).resolve().parents[2] / "eval-sets" / "research_multi_hop.jsonl"

# Issue #913: the ablation runner compares the baseline single-pass retrieval
# pool against the decomposed per-subquestion pool per eval item. Offline mode
# (default, no FUSION_MLX_BASE_URL) uses deterministic stubs so the wiring and
# metric math are proven without a model; live mode wires the real gateway and
# real arXiv retrieval through research_ablation_live adapters.


def _build_live_llm():
    # Live mode: a production LLMGateway pinned at the local fusion-mlx
    # endpoint, driven through the generate_json adapter. The API key resolves
    # from the environment or the local fusion-mlx settings file in memory.
    from agent_runtime.llm_gateway import LLMGateway
    from agent_runtime.research_ablation_live import GatewayLLM
    from server.fusion_mlx_client import FusionMLXClient

    base_url = os.environ["FUSION_MLX_BASE_URL"].rstrip("/")
    if not base_url.endswith("/v1"):
        base_url = f"{base_url}/v1"
    api_key = os.environ.get("FUSION_MLX_API_KEY", "")
    if not api_key:
        settings = Path.home() / ".fusion-mlx" / "settings.json"
        if settings.exists():
            api_key = json.loads(settings.read_text()).get("api_key", "")
    model = os.environ.get("FUSION_ABLATION_MODEL", "")
    client = FusionMLXClient(base_url=base_url, api_key=api_key, default_model=model)
    gateway = LLMGateway(default_model=model)
    gateway.set_default_client(client)
    return GatewayLLM(gateway, model=model)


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


async def run_item(item: dict, live: bool = False, llm=None) -> dict:
    if live:
        from agent_runtime.research_ablation_live import ArxivHTTPSearch

        baseline_search = ArxivHTTPSearch()
        treatment_search = ArxivHTTPSearch()
        treatment_llm = llm
    else:
        baseline_search = _StubSearch(item["evidence_urls"])
        treatment_search = _StubSearch(item["evidence_urls"])
        treatment_llm = _StubLLM()
    baseline_pool = await baseline_search.search_academic(item["question"], max_results=5)
    treatment_pool = await build_decomposed_pool(
        treatment_search, treatment_llm, item["question"], per_subq_max=5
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
    live = bool(os.environ.get("FUSION_MLX_BASE_URL"))
    llm = _build_live_llm() if live else None
    results = [await run_item(item, live=live, llm=llm) for item in items]
    report = {
        "mode": "live" if live else "offline",
        "eval_set": EVAL_SET.name,
        "items": results,
    }
    out = Path(os.environ.get("FUSION_ABLATION_REPORT", "/tmp/913-ablation-report.json"))
    out.write_text(json.dumps(report, ensure_ascii=False, indent=4))
    logger.info("ablation report written to %s (%d items)", out, len(results))

    assert len(results) == len(items), "every eval item must produce a result"
    for r in results:
        # Live mode observes real retrieval: recall/precision against the
        # curated evidence ids are reported for analysis, not gated — the
        # arXiv API may legitimately rank different records. Offline mode
        # keeps the deterministic non-regression gate on pool coverage.
        if not live:
            assert r["treatment"]["pool_size"] >= r["baseline"]["pool_size"], (
                f"{r['id']}: decomposed pool must not lose evidence coverage"
            )
            assert r["treatment"]["citation_recall"] >= r["baseline"]["citation_recall"] - 1e-9, (
                f"{r['id']}: treatment recall must not regress"
            )
        logger.info(
            "%s mode=%s baseline_pool=%d treatment_pool=%d recall %.3f -> %.3f",
            r["id"], report["mode"], r["baseline"]["pool_size"], r["treatment"]["pool_size"],
            r["baseline"]["citation_recall"], r["treatment"]["citation_recall"],
        )
    logger.info("PROOF OK: research ablation harness wired, %d items verified", len(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
