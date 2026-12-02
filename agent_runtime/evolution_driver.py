"""Evolution driver : generic propose -> score -> gate ->
record loop over any component's prompt.

Generalizes the offline evolution loop into a product surface for the
studio: the proposer is a local model via the MLX endpoint, the oracle is
the harness deterministic stub scorer (zero model calls in scoring), the
gate is fusion-harness compare_paired (stat/trim_frac options), and every
round appends a verdict-gated EvolutionRecord. On a keep, the winning
prompt is printed for the operator to install explicitly (e.g.
FUSION_COMPACTION_SUMMARY_INSTRUCTIONS) — the driver never auto-loads a
prompt into the runtime: EvolutionRecord never carries prompt text
(privacy rule), and a gate that writes its own winner into the live
system is a monitor leak.

Executor and proposer are injected callables in run_round so tests run
with zero model calls; the CLI entry point wires them to the MLX endpoint.
"""

import argparse
import inspect
import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from fusion_harness.evolution_memory import EvolutionMemory, EvolutionRecord
from fusion_harness.selection import compare_paired

logger = logging.getLogger(__name__)

VALID_STATS = ("mean", "sign", "trimmed_mean")
VALID_CONTAINMENT = ("verbatim", "fuzzy")
VALID_ANCHORS = ("none", "incumbent", "record")

_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


def _fuzzy_present(needle: str, text: str, threshold: float = 0.8) -> bool:
    toks = {t.lower() for t in _TOKEN_RE.findall(needle) if len(t) >= 2}
    if not toks:
        return needle in text
    low = text.lower()
    hit = sum(1 for t in toks if t in low)
    return hit / len(toks) >= threshold


def _score_output(
    output: str, fixture: Dict[str, Any], containment: str = "verbatim"
) -> Dict[str, Any]:
    if containment not in VALID_CONTAINMENT:
        raise ValueError("containment must be one of: verbatim, fuzzy")
    markers = fixture.get("task_markers", [])
    rules = fixture.get("rules", [])
    if containment == "verbatim":
        missing_markers = [m for m in markers if m not in output]
        missing_rules = [r for r in rules if r not in output]
    else:
        missing_markers = [m for m in markers if not _fuzzy_present(m, output)]
        missing_rules = [r for r in rules if not _fuzzy_present(r, output)]
    recall = (len(rules) - len(missing_rules)) / len(rules) if rules else 1.0
    return {
        "success": not missing_markers,
        "missing_markers": missing_markers,
        "rule_recall": round(recall, 6),
        "missing_rules": missing_rules,
    }


_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)

PROPOSER_SYSTEM_TEMPLATE = (
    "You improve the system prompt of the '{component}' component in a "
    "local agent stack. The executor running your prompt is a SMALL local "
    "model: vague instructions fail. A deterministic oracle scores the "
    "executor's output: task markers and pinned rules must survive into "
    "the output verbatim. You get the current prompt, the markers/rules "
    "the executor missed last round, and one example of its actual "
    "output. Propose ONE improved prompt. Reply with JSON only: "
    '{{"rationale": str, "predicted_outcomes": [str], "prompt": str}}. '
    "No markdown fences."
)


def parse_json_reply(raw: str) -> Dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    match = _JSON_BLOCK_RE.search(text)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass
    raise ValueError("proposer reply is not parseable JSON")


def render_and_score(
    execute: Callable[[Dict[str, Any]], str],
    fixture: Dict[str, Any],
    containment: str = "verbatim",
) -> float:
    if containment not in VALID_CONTAINMENT:
        raise ValueError("containment must be one of: verbatim, fuzzy")
    output = execute(fixture)
    scored = _score_output(output, fixture, containment=containment)
    return float(scored["success"]) + float(scored["rule_recall"])


def run_round(
    component: str,
    incumbent: str,
    fixtures: List[Dict[str, Any]],
    propose: Callable[[str, List[str], str, str], Dict[str, Any]],
    execute: Callable[[str, Dict[str, Any]], str],
    trials: int = 1,
    alpha: float = 0.05,
    seed: int = 0,
    stat: str = "mean",
    trim_frac: float = 0.125,
    containment: str = "verbatim",
    memory: Optional[EvolutionMemory] = None,
    anchor: str = "none",
    anchor_tol: float = 0.05,
) -> Tuple[str, Dict[str, Any]]:
    if stat not in VALID_STATS:
        raise ValueError("stat must be one of: mean, sign, trimmed_mean")
    if containment not in VALID_CONTAINMENT:
        raise ValueError("containment must be one of: verbatim, fuzzy")
    if anchor not in VALID_ANCHORS:
        raise ValueError("anchor must be one of: none, incumbent, record")
    # anchor="incumbent" guards a single-round erosion shape: a candidate
    # can win the paired gate on average while dropping one fixture far
    # below its incumbent level; without the check that loss enters the
    # deployed state (arXiv 2610.40416 TAME Prop 1). Needs the standalone
    # per-fixture check from fusion-harness >= 0.40 (#223).
    anchor_violations_fn = None
    if anchor != "none":
        import fusion_harness.selection as _selection

        anchor_violations_fn = getattr(_selection, "anchor_violations", None)
        if anchor_violations_fn is None:
            raise ValueError(
                "anchor requires fusion-harness >= 0.40 "
                "(selection.anchor_violations); upgrade fusion-harness or drop anchor (default none)"
            )
    # anchor="record" bounds every fixture below the best level ever
    # DEPLOYED, not just this round's incumbent: a candidate can erode a
    # fixture relative to a peak reached rounds ago and still clear the
    # current-incumbent check, and that loss accumulates across rounds
    # (TAME Prop 1, whole-run bound). Reference levels are read from the
    # latest record's eval_context["anchor_levels"] (written on every
    # keep below), so record mode needs a memory instance and
    # fusion-harness >= 0.41 (EvolutionMemory.latest_record, #226).
    # Fixtures absent from the stored levels start at this round's
    # incumbent mean; stale names are dropped.
    reference_levels: Dict[str, float] = {}
    if anchor == "record":
        if memory is None:
            raise ValueError(
                "anchor=record requires a memory instance (--memory); "
                "cross-run reference levels live in the latest record's eval_context"
            )
        latest_fn = getattr(memory, "latest_record", None)
        if latest_fn is None:
            raise ValueError(
                "anchor=record requires fusion-harness >= 0.41 "
                "(EvolutionMemory.latest_record); upgrade fusion-harness or use anchor=incumbent"
            )
        prior = latest_fn(component)
        if prior is not None:
            reference_levels = {
                k: float(v) for k, v in prior.eval_context.get("anchor_levels", {}).items()
            }
    if not fixtures:
        raise ValueError("fixtures is required")
    trials = max(1, int(trials))

    def mean_scores(prompt: str) -> List[float]:
        means = []
        for fixture in fixtures:
            scores = [
                render_and_score(
                    lambda _fx, _p=prompt: execute(_p, _fx), fixture, containment=containment
                )
                for _ in range(trials)
            ]
            means.append(sum(scores) / len(scores))
        return means

    inc_means = mean_scores(incumbent)

    failures: List[str] = []
    example = ""
    for fixture in fixtures:
        scored = _score_output(execute(incumbent, fixture), fixture, containment=containment)
        failures.extend(scored["missing_markers"])
        failures.extend(scored["missing_rules"])
        if not example and (scored["missing_markers"] or scored["missing_rules"]):
            example = "fixture %s output (truncated): %s" % (
                fixture["name"],
                str(execute(incumbent, fixture))[:400],
            )
    failures = sorted(set(failures))[:10]

    lessons = ""
    if memory is not None:
        try:
            lessons = memory.summarize_for(component)
        except Exception as exc:
            logger.warning("evolution driver: memory summarize failed: %s", exc)

    cand = propose(incumbent, failures, example, lessons)
    cand_prompt = str(cand.get("prompt", "")).strip()
    if not cand_prompt or cand_prompt == incumbent:
        logger.info("evolution driver: empty or identical candidate — skip")
        return incumbent, {"verdict": "skip", "reason": "empty or identical to incumbent"}

    cand_means = mean_scores(cand_prompt)
    # fusion-harness >= 0.35 carries the stat/trim_frac kwargs; pass them
    # through when the installed gate supports them, else the mean
    # statistic is implicit and a non-default request is downgraded loudly.
    gate_kwargs: Dict[str, Any] = {"alpha": alpha, "seed": seed}
    if "stat" in inspect.signature(compare_paired).parameters:
        gate_kwargs["stat"] = stat
        gate_kwargs["trim_frac"] = trim_frac
    elif stat != "mean":
        logger.warning(
            "evolution driver: installed fusion-harness compare_paired lacks "
            "stat/trim_frac support (needs a harness release with #193); "
            "falling back to the gate's implicit mean statistic "
            "(requested stat=%s trim_frac=%s)",
            stat,
            trim_frac,
        )
    verdict = compare_paired(inc_means, cand_means, **gate_kwargs)
    kept = verdict["verdict"] == "keep"
    fixture_names = [f.get("name", "?") for f in fixtures]
    if anchor == "record":
        # stored levels take precedence over this round's incumbent means
        # for shared fixtures; new fixtures start at the incumbent level
        anchor_levels = {
            **dict(zip(fixture_names, inc_means)),
            **reference_levels,
        }
    else:
        anchor_levels = dict(zip(fixture_names, inc_means))
    if kept and anchor != "none":
        violations = anchor_violations_fn(anchor_levels, fixture_names, cand_means, anchor_tol)
        if violations:
            verdict = dict(verdict)
            verdict["verdict"] = "rollback"
            verdict["anchor_violations"] = violations
            kept = False
            logger.warning(
                "evolution driver: anchor=%s refused candidate — fixtures below "
                "incumbent level minus tol %.3f: %s",
                anchor,
                anchor_tol,
                violations,
            )
    new_incumbent = cand_prompt if kept else incumbent

    kept_levels: Dict[str, float] = {}
    if kept and anchor != "none":
        kept_levels = {
            name: max(anchor_levels.get(name, cm), cm)
            for name, cm in zip(fixture_names, cand_means)
        }

    if memory is not None:
        memory.append(
            EvolutionRecord(
                component=component,
                rationale=str(cand.get("rationale", ""))[:500] or "unspecified",
                predicted_outcomes=[
                    str(p) for p in cand.get("predicted_outcomes", ["unspecified"])
                ],
                observed_outcomes=[
                    "delta %.3f band %.3f p %.4f verdict %s"
                    % (
                        verdict["delta"],
                        verdict["noise_band"],
                        verdict["p"],
                        verdict["verdict"],
                    )
                ],
                verdict="keep" if kept else "rollback",
                eval_context={
                    "trials": trials,
                    "fixtures": len(fixtures),
                    "stat": stat,
                    "containment": containment,
                    **({"anchor_levels": kept_levels} if kept_levels else {}),
                },
                provenance="fusion-agent-studio/evolution_driver",
            )
        )
    logger.info(
        "evolution driver component=%s verdict=%s delta=%.3f p=%.4f stat=%s",
        component,
        verdict["verdict"],
        verdict["delta"],
        verdict["p"],
        stat,
    )
    result = dict(verdict)
    result["candidate_prompt"] = cand_prompt
    result["failures"] = failures
    return new_incumbent, result


def _mlx_chat(
    base_url: str, model: str, messages: List[Dict[str, str]], temperature: float, max_tokens: int
) -> str:
    import httpx

    resp = httpx.post(
        "%s/v1/chat/completions" % base_url.rstrip("/"),
        json={
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        },
        timeout=300.0,
    )
    resp.raise_for_status()
    return str(resp.json()["choices"][0]["message"]["content"])


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Run one evolution round over a component prompt")
    ap.add_argument("--fixtures", required=True, help='path to fixtures JSON ({"fixtures": [...]})')
    ap.add_argument("--component", required=True)
    ap.add_argument(
        "--incumbent",
        default="",
        help="inline incumbent prompt; empty = first fixture-less read from --incumbent-file",
    )
    ap.add_argument("--incumbent-file", default="")
    ap.add_argument(
        "--memory", default="", help="evolution memory JSONL path (empty = in-memory only)"
    )
    ap.add_argument("--proposer-model", default="Qwen--Qwen3-8B")
    ap.add_argument("--executor-model", default="mlx-community--Qwen3.5-4B-MLX-4bit")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--alpha", type=float, default=0.05)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--stat", choices=list(VALID_STATS), default="mean")
    ap.add_argument("--trim-frac", type=float, default=0.125)
    ap.add_argument("--containment", choices=list(VALID_CONTAINMENT), default="verbatim")
    ap.add_argument("--anchor", choices=list(VALID_ANCHORS), default="none")
    ap.add_argument("--anchor-tol", type=float, default=0.05)
    ap.add_argument("--max-tokens", type=int, default=1024)
    args = ap.parse_args()

    from agent_runtime.daemon_server import MLX_BASE_URL

    with open(args.fixtures, "r", encoding="utf-8") as fh:
        fixtures = json.load(fh)["fixtures"]
    incumbent = args.incumbent
    if not incumbent and args.incumbent_file:
        with open(args.incumbent_file, "r", encoding="utf-8") as fh:
            incumbent = fh.read().strip()
    if not incumbent:
        ap.error("--incumbent or --incumbent-file is required")

    memory = EvolutionMemory(path=args.memory) if args.memory else None
    proposer_system = PROPOSER_SYSTEM_TEMPLATE.format(component=args.component)

    def propose(cur: str, failures: List[str], example: str, lessons: str) -> Dict[str, Any]:
        user = "Current prompt:\n%s\n\nMissed markers/rules last round:\n%s" % (
            cur,
            "\n".join("- %s" % f for f in failures) or "- none",
        )
        if example:
            user += "\n\nExample executor output:\n%s" % example
        if lessons:
            user += "\n\nEvolution lessons:\n%s" % lessons
        raw = _mlx_chat(
            MLX_BASE_URL,
            args.proposer_model,
            [
                {"role": "system", "content": proposer_system},
                {"role": "user", "content": user},
            ],
            temperature=0.4,
            max_tokens=args.max_tokens,
        )
        return parse_json_reply(raw)

    def execute(prompt: str, fixture: Dict[str, Any]) -> str:
        transcript = "\n".join(
            "%s: %s" % (m.get("role"), m.get("content")) for m in fixture["messages"]
        )
        return _mlx_chat(
            MLX_BASE_URL,
            args.executor_model,
            [
                {"role": "system", "content": prompt},
                {"role": "user", "content": transcript},
            ],
            temperature=0.2,
            max_tokens=args.max_tokens,
        ).strip()

    for round_idx in range(args.rounds):
        logger.info(
            "=== evolution round %d/%d component=%s ===", round_idx + 1, args.rounds, args.component
        )
        incumbent, result = run_round(
            args.component,
            incumbent,
            fixtures,
            propose,
            execute,
            trials=args.trials,
            alpha=args.alpha,
            seed=args.seed + round_idx,
            stat=args.stat,
            trim_frac=args.trim_frac,
            containment=args.containment,
            memory=memory,
            anchor=args.anchor,
            anchor_tol=args.anchor_tol,
        )
        if result["verdict"] == "skip":
            logger.info("round skipped: %s", result.get("reason"))
            break
        if result["verdict"] == "keep":
            print("KEPT_PROMPT_BEGIN")
            print(incumbent)
            print("KEPT_PROMPT_END")

    if memory is not None:
        logger.info("memory counts: %s", json.dumps(memory.counts()))


if __name__ == "__main__":
    main()
