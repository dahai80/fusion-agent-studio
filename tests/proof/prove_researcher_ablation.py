from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent_runtime.researcher_ablation import ablation_report  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("proof.researcher_ablation")


def prove_researcher_ablation() -> int:
    evidence_dir = Path(__file__).resolve().parent / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    dataset = Path(__file__).resolve().parents[1] / "fixtures" / "issue_913_multihop.json"
    first = asyncio.run(ablation_report(dataset, repetitions=3))
    second = asyncio.run(ablation_report(dataset, repetitions=3))
    if first != second:
        logger.error("researcher ablation outputs differ across identical runs")
        return 1
    if first["health"]["error_count"]:
        logger.error("researcher ablation harness errors: %s", first["health"]["errors"])
        return 1
    if first["health"]["oracle"]["answer_accuracy"] != 1.0:
        logger.error("oracle health check failed")
        return 1
    if first["health"]["null"]["answer_accuracy"] != 0.0:
        logger.error("null health check failed")
        return 1
    if first["dataset"]["duplicate_question_count"] or first["dataset"]["duplicate_case_id_count"]:
        logger.error("duplicate evaluation cases detected")
        return 1
    for arm in ("baseline", "treatment"):
        if first["metrics"][arm]["absolute"]["search_call_count"] != 8.0:
            logger.error("unequal search budget arm=%s", arm)
            return 1
    if not first["decision"]["experimental_material_win"]:
        logger.error("expected measured synthetic treatment win is absent")
        return 1
    if first["decision"]["integrate"]:
        logger.error("integration enabled without real-model acceptance")
        return 1
    output = evidence_dir / "issue_913_ablation.json"
    output.write_text(json.dumps(first, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    baseline = first["metrics"]["baseline"]["macro"]
    treatment = first["metrics"]["treatment"]["macro"]
    print(
        "PROOF researcher_ablation PASS "
        f"cases={first['case_count']} repetitions=3 rows={len(first['rows'])} "
        f"precision={baseline['citation_precision']:.6f}->{treatment['citation_precision']:.6f} "
        f"recall={baseline['citation_recall']:.6f}->{treatment['citation_recall']:.6f} "
        f"over_citation={baseline['over_citation']:.6f}->{treatment['over_citation']:.6f} "
        f"answer_accuracy={baseline['answer_accuracy']:.6f}->{treatment['answer_accuracy']:.6f} "
        f"pool_inflation={baseline['pool_inflation']:.6f}->{treatment['pool_inflation']:.6f} "
        "integrate=false output=" + str(output)
    )
    return 0


if __name__ == "__main__":
    sys.exit(prove_researcher_ablation())
