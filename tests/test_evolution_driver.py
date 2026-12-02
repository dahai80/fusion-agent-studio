"""Tests for the evolution driver : generic propose -> score ->
gate -> record loop over any component's prompt, consuming the harness
selection/oracle options. Executor and proposer are injected callables so
tests run with zero model calls."""

import pytest

from agent_runtime import evolution_driver as ed

try:
    from fusion_harness.selection import anchor_violations  # noqa: F401

    _HAS_ANCHOR_HELPER = True
except ImportError:
    _HAS_ANCHOR_HELPER = False

FIXTURE_OK = {
    "name": "fx-ok",
    "messages": [{"role": "user", "content": "task transcript"}],
    "task_markers": ["src/app/main.py"],
    "rules": [],
}

FIXTURE_BAD = {
    "name": "fx-bad",
    "messages": [{"role": "user", "content": "other transcript"}],
    "task_markers": ["src/app/main.py"],
    "rules": [],
}


def _six_fixtures():
    return [dict(FIXTURE_OK, name="fx-%d" % i) for i in range(7)] + [
        dict(FIXTURE_OK, name="fx-easy")
    ]


def test_render_and_scores_executor_output():
    score = ed.render_and_score(
        lambda fx: "touched src/app/main.py", FIXTURE_OK, containment="verbatim"
    )
    assert score == 2.0


def test_render_and_score_marks_missing_marker():
    score = ed.render_and_score(lambda fx: "unrelated text", FIXTURE_OK, containment="verbatim")
    assert score == 1.0


def test_render_and_score_rejects_unknown_containment():
    with pytest.raises(ValueError, match="containment"):
        ed.render_and_score(lambda fx: "x", FIXTURE_OK, containment="exact")


def test_run_round_keeps_dominating_candidate():
    calls = []

    def propose(incumbent, failures, example, lessons):
        calls.append(incumbent)
        return {"rationale": "r", "predicted_outcomes": ["p"], "prompt": "candidate"}

    def execute(prompt, fx):
        if fx["name"] == "fx-easy":
            return "has src/app/main.py"
        return "has src/app/main.py" if prompt == "candidate" else "nothing"

    incumbent, result = ed.run_round(
        "test:component",
        "incumbent",
        _six_fixtures(),
        propose,
        execute,
        trials=1,
        seed=0,
    )
    assert result["verdict"] == "keep"
    assert incumbent == "candidate"


def test_run_round_rolls_back_weaker_candidate():
    def propose(incumbent, failures, example, lessons):
        return {"rationale": "r", "predicted_outcomes": [], "prompt": "cand"}

    def execute(prompt, fx):
        return "nothing" if prompt == "cand" else "has src/app/main.py"

    incumbent, result = ed.run_round(
        "test:component", "incumbent", [FIXTURE_OK], propose, execute, trials=1, seed=0
    )
    assert result["verdict"] != "keep"
    assert incumbent == "incumbent"


def test_run_round_passes_stat_to_gate(monkeypatch):
    seen = {}

    def fake_gate(inc, cand, alpha=0.05, seed=0, stat="mean", trim_frac=0.125, **kw):
        seen["stat"] = stat
        seen["trim_frac"] = trim_frac
        return {
            "verdict": "rollback",
            "delta": 0.0,
            "p": 1.0,
            "noise_band": 0.0,
            "incumbent_mean": 0.0,
            "candidate_mean": 0.0,
        }

    monkeypatch.setattr(ed, "compare_paired", fake_gate)
    ed.run_round(
        "test:component",
        "incumbent",
        [FIXTURE_OK],
        lambda i, f, e, l: {"rationale": "", "predicted_outcomes": [], "prompt": "c"},
        lambda prompt, fx: "x",
        trials=1,
        stat="trimmed_mean",
        trim_frac=0.25,
    )
    assert seen["stat"] == "trimmed_mean"
    assert seen["trim_frac"] == 0.25


def test_run_round_rejects_unknown_stat():
    with pytest.raises(ValueError, match="stat"):
        ed.run_round(
            "c",
            "i",
            [FIXTURE_OK],
            lambda i, f, e, l: {"prompt": "p"},
            lambda prompt, fx: "x",
            stat="median",
        )


def test_run_round_appends_memory_record(tmp_path):
    from fusion_harness.evolution_memory import EvolutionMemory

    path = str(tmp_path / "mem.jsonl")
    mem = EvolutionMemory(path=path)
    ed.run_round(
        "test:component",
        "incumbent",
        _six_fixtures(),
        lambda i, f, e, l: {"rationale": "why", "predicted_outcomes": ["p"], "prompt": "c"},
        lambda prompt, fx: "has src/app/main.py" if prompt == "c" else "nothing",
        trials=1,
        seed=0,
        memory=mem,
    )
    assert mem.counts()["keep"] == 1


def test_parse_json_reply_plain_and_fenced():
    plain = '{"rationale": "r", "prompt": "p"}'
    assert ed.parse_json_reply(plain)["prompt"] == "p"
    fenced = "```json\n" + plain + "\n```"
    assert ed.parse_json_reply(fenced)["prompt"] == "p"
    with pytest.raises(ValueError):
        ed.parse_json_reply("no json here")


def _anchor_fixtures():
    # 14 win fixtures (two markers each: incumbent holds one marker ->
    # 1.5, candidate holds both -> 2.0) plus one anchor fixture (marker +
    # rule: incumbent 2.0, candidate drops the marker -> 1.0). The
    # candidate wins the average (exact p ~ 0.0065, keep) while eroding
    # the anchor fixture below its incumbent level — the single-round
    # erosion shape the anchor guard exists for.
    fixtures = [
        {
            "name": "fx-win-%d" % i,
            "messages": [{"role": "user", "content": "t"}],
            "task_markers": ["m1", "m2"],
            "rules": ["R"],
        }
        for i in range(14)
    ]
    fixtures.append(
        {
            "name": "fx-anchor",
            "messages": [{"role": "user", "content": "t"}],
            "task_markers": ["m1"],
            "rules": ["R"],
        }
    )
    return fixtures


def _anchor_execute(prompt, fx):
    if prompt == "candidate":
        if fx["name"] == "fx-anchor":
            return "has R only"
        return "has m1 m2 and R"
    return "has m1 and R"


def test_run_round_default_anchor_keeps_eroding_candidate():
    incumbent, result = ed.run_round(
        "test:component",
        "incumbent",
        _anchor_fixtures(),
        lambda i, f, e, l: {"rationale": "r", "predicted_outcomes": [], "prompt": "candidate"},
        _anchor_execute,
        trials=1,
        seed=0,
    )
    assert result["verdict"] == "keep"
    assert incumbent == "candidate"


@pytest.mark.skipif(
    not _HAS_ANCHOR_HELPER,
    reason="requires fusion-harness >= 0.40 (selection.anchor_violations)",
)
def test_run_round_incumbent_anchor_blocks_eroding_candidate():
    incumbent, result = ed.run_round(
        "test:component",
        "incumbent",
        _anchor_fixtures(),
        lambda i, f, e, l: {"rationale": "r", "predicted_outcomes": [], "prompt": "candidate"},
        _anchor_execute,
        trials=1,
        seed=0,
        anchor="incumbent",
        anchor_tol=0.05,
    )
    assert result["verdict"] == "rollback"
    assert result["anchor_violations"] == ["fx-anchor"]
    assert incumbent == "incumbent"


def test_run_round_rejects_unknown_anchor():
    with pytest.raises(ValueError, match="anchor"):
        ed.run_round(
            "c",
            "i",
            [FIXTURE_OK],
            lambda i, f, e, l: {"prompt": "p"},
            lambda prompt, fx: "x",
            anchor="best",
        )


def test_run_round_anchor_on_old_harness_fails_visibly(monkeypatch):
    import fusion_harness.selection as sel

    monkeypatch.delattr(sel, "anchor_violations", raising=False)
    with pytest.raises(ValueError, match="0.40"):
        ed.run_round(
            "c",
            "i",
            [FIXTURE_OK],
            lambda i, f, e, l: {"prompt": "p"},
            lambda prompt, fx: "x",
            anchor="incumbent",
        )


def _record_scenarios_fixtures():
    # Eight win fixtures (candidate doubles marker recall) plus one tie
    # fixture where candidate does not move the current level. The tie
    # fixture previously peaked at 2.0 (stored level); this round both
    # arms score 1.0 there — erosion vs the STORED record level that
    # only anchor=record can catch, invisible to anchor=incumbent.
    fixtures = [
        {
            "name": "fx-w%d" % i,
            "messages": [{"role": "user", "content": "t"}],
            "task_markers": ["m1", "m2"],
            "rules": [],
        }
        for i in range(8)
    ]
    fixtures.append(
        {
            "name": "fx-a",
            "messages": [{"role": "user", "content": "t"}],
            "task_markers": ["m1", "m2"],
            "rules": [],
        }
    )
    return fixtures


def _record_scenario_execute(prompt, fx):
    if prompt == "candidate":
        return "m1" if fx["name"] == "fx-a" else "m1 m2"
    return "m1"


def _memory_with_levels(tmp_path, levels):
    from fusion_harness.evolution_memory import EvolutionMemory, EvolutionRecord

    mem = EvolutionMemory(path=str(tmp_path / "mem.jsonl"))
    mem.append(
        EvolutionRecord(
            component="test:component",
            rationale="seed",
            predicted_outcomes=["x"],
            observed_outcomes=["seed"],
            verdict="keep",
            eval_context={"anchor_levels": levels},
            provenance="test",
        )
    )
    return mem


@pytest.mark.skipif(
    not _HAS_ANCHOR_HELPER,
    reason="requires fusion-harness >= 0.40 (selection.anchor_violations)",
)
def test_record_anchor_blocks_below_stored_level(tmp_path):
    mem = _memory_with_levels(tmp_path, {"fx-a": 2.0})
    incumbent, result = ed.run_round(
        "test:component",
        "incumbent",
        _record_scenarios_fixtures(),
        lambda i, f, e, l: {"rationale": "r", "predicted_outcomes": ["x"], "prompt": "candidate"},
        _record_scenario_execute,
        trials=1,
        seed=0,
        memory=mem,
        anchor="record",
        anchor_tol=0.05,
    )
    assert result["verdict"] == "rollback"
    assert result["anchor_violations"] == ["fx-a"]
    assert incumbent == "incumbent"


@pytest.mark.skipif(
    not _HAS_ANCHOR_HELPER,
    reason="requires fusion-harness >= 0.40 (selection.anchor_violations)",
)
def test_incumbent_anchor_misses_cross_run_erosion(tmp_path):
    # Same scenario with anchor=incumbent: the candidate clears the
    # current-incumbent check, demonstrating why record mode exists.
    mem = _memory_with_levels(tmp_path, {"fx-a": 2.0})
    incumbent, result = ed.run_round(
        "test:component",
        "incumbent",
        _record_scenarios_fixtures(),
        lambda i, f, e, l: {"rationale": "r", "predicted_outcomes": ["x"], "prompt": "candidate"},
        _record_scenario_execute,
        trials=1,
        seed=0,
        memory=mem,
        anchor="incumbent",
        anchor_tol=0.05,
    )
    assert result["verdict"] == "keep"
    assert incumbent == "candidate"


@pytest.mark.skipif(
    not _HAS_ANCHOR_HELPER,
    reason="requires fusion-harness >= 0.40 (selection.anchor_violations)",
)
def test_record_anchor_persists_levels_on_keep(tmp_path):
    fixtures = [
        {
            "name": "fx-%d" % i,
            "messages": [{"role": "user", "content": "t"}],
            "task_markers": ["m1"],
            "rules": [],
        }
        for i in range(8)
    ]
    mem = _memory_with_levels(tmp_path, {"fx-0": 0.5})
    incumbent, result = ed.run_round(
        "test:component",
        "incumbent",
        fixtures,
        lambda i, f, e, l: {"rationale": "r", "predicted_outcomes": ["x"], "prompt": "candidate"},
        lambda prompt, fx: "m1" if prompt == "candidate" else "no",
        trials=1,
        seed=0,
        memory=mem,
        anchor="record",
        anchor_tol=0.05,
    )
    assert result["verdict"] == "keep"
    record = mem.latest_record("test:component")
    levels = record.eval_context["anchor_levels"]
    assert levels["fx-0"] == 2.0
    assert all(levels["fx-%d" % i] == 2.0 for i in range(1, 8))


def test_record_anchor_requires_memory():
    with pytest.raises(ValueError, match="memory"):
        ed.run_round(
            "c",
            "i",
            [FIXTURE_OK],
            lambda i, f, e, l: {"prompt": "p"},
            lambda prompt, fx: "x",
            anchor="record",
        )


def test_record_anchor_on_old_harness_fails_visibly(tmp_path, monkeypatch):
    from fusion_harness.evolution_memory import EvolutionMemory

    mem = EvolutionMemory(path=str(tmp_path / "mem.jsonl"))
    monkeypatch.delattr(type(mem), "latest_record", raising=False)
    with pytest.raises(ValueError, match="0.41"):
        ed.run_round(
            "test:component",
            "i",
            [FIXTURE_OK],
            lambda i, f, e, l: {"prompt": "p"},
            lambda prompt, fx: "x",
            memory=mem,
            anchor="record",
        )
