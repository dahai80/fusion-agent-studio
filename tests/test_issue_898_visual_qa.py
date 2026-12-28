
import pytest
from fusion_contracts import VlmSlideAssessment as CanonicalVlmSlideAssessment

from agent_runtime.visual_qa import (
    VisualQAAgent,
    VlmSlideAssessment,
    _enforce_score_defect_consistency,
    _snap_half_step,
)


def test_visual_qa_wire_model_is_canonical():
    assert VlmSlideAssessment is CanonicalVlmSlideAssessment


def _raw(slide_id="s01_x", **overrides):
    data = {
        "slide_id": slide_id,
        "critical_defects": [],
        "actionable_fixes": [],
        "readability": 4.0,
        "hierarchy": 4.0,
        "alignment": 4.0,
        "density_balance": 4.0,
    }
    data.update(overrides)
    return data


def test_snap_half_step():
    assert _snap_half_step(4.13) == 4.0
    assert _snap_half_step(4.26) == 4.5
    assert _snap_half_step(0.3) == 1.0
    assert _snap_half_step(7.2) == 5.0


def test_enforce_fixes_typo_slide_id():
    out = _enforce_score_defect_consistency(_raw(slide_id="wrong"), expected_slide_id="s01_x")
    assert out.slide_id == "s01_x"


def test_enforce_caps_readability_when_text_truncated():
    out = _enforce_score_defect_consistency(
        _raw(readability=4.5, critical_defects=["text_truncated"]),
        expected_slide_id="s01_x",
    )
    assert out.readability == 2.5


def test_enforce_caps_readability_when_unreadable_contrast():
    out = _enforce_score_defect_consistency(
        _raw(readability=4.0, critical_defects=["unreadable_contrast"]),
        expected_slide_id="s01_x",
    )
    assert out.readability == 2.5


def test_enforce_caps_alignment_when_occluded():
    out = _enforce_score_defect_consistency(
        _raw(alignment=4.5, critical_defects=["element_occluded"]),
        expected_slide_id="s01_x",
    )
    assert out.alignment == 2.5


def test_enforce_injects_fallback_fix_when_low_score_no_fixes():
    out = _enforce_score_defect_consistency(
        _raw(readability=2.5, actionable_fixes=[]),
        expected_slide_id="s01_x",
    )
    assert len(out.actionable_fixes) == 1
    assert "min=" in out.actionable_fixes[0]


def test_enforce_injects_fallback_when_defects_present():
    out = _enforce_score_defect_consistency(
        _raw(critical_defects=["text_truncated"], actionable_fixes=[]),
        expected_slide_id="s01_x",
    )
    assert len(out.actionable_fixes) == 1


def test_enforce_no_fallback_when_high_score_no_defects():
    out = _enforce_score_defect_consistency(
        _raw(readability=4.0, actionable_fixes=[]),
        expected_slide_id="s01_x",
    )
    assert out.actionable_fixes == []


class _FakeVlm:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def generate_structured(self, *, system_prompt, user_text, image_b64, json_schema, temperature=0.0, seed=42):
        self.calls.append({"user": user_text, "img_bytes": len(image_b64)})
        return dict(self._responses.pop(0)), 50


@pytest.mark.asyncio
async def test_run_visual_qa_serial(tmp_path):
    img = tmp_path / "slide.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    renders = [
        {"slide_id": "s01_x", "image_uri": img.as_uri(), "page_index": 1},
        {"slide_id": "s02_y", "image_uri": img.as_uri(), "page_index": 2},
    ]
    vlm = _FakeVlm([_raw(slide_id="s01_x"), _raw(slide_id="s02_y")])
    agent = VisualQAAgent(vlm_client=vlm)
    out, tokens = await agent.run_visual_qa(
        job_id="j1",
        renders=renders,
        slide_layouts={"s01_x": "card_grid", "s02_y": "timeline"},
        theme_id="exec_light",
        total_pages=2,
    )
    assert len(out["slides"]) == 2
    assert tokens == 100
    assert vlm.calls[0]["user"].startswith("Audit this rendered slide image.")
    assert "declared_layout: card_grid" in vlm.calls[0]["user"]
    assert "page_position: 1 of 2" in vlm.calls[0]["user"]


def test_vlm_schema_rejects_unknown_fields():
    with pytest.raises(Exception):
        VlmSlideAssessment.model_validate(_raw(unknown_field=1))


GOLDEN_ANCHOR_SCENARIOS = [
    {
        "name": "anchor_pass_matrix",
        "raw": _raw(slide_id="anchor_pass", readability=4.5, hierarchy=4.5, alignment=4.5, density_balance=4.5),
        "expect_defects": [],
        "expect_weighted_range": (4.2, 5.0),
    },
    {
        "name": "anchor_borderline_dense",
        "raw": _raw(slide_id="anchor_dense", readability=3.5, hierarchy=3.5, alignment=3.5, density_balance=3.0),
        "expect_defects": [],
        "expect_weighted_range": (3.0, 3.7),
    },
    {
        "name": "anchor_fail_truncated",
        "raw": _raw(slide_id="anchor_trunc", readability=4.0, hierarchy=3.0, alignment=3.5, density_balance=3.0, critical_defects=["text_truncated"]),
        "expect_defects": ["text_truncated"],
        "expect_weighted_max": 3.0,
        "expect_readability_cap": 2.5,
    },
    {
        "name": "anchor_fail_occluded",
        "raw": _raw(slide_id="anchor_occl", readability=3.0, hierarchy=3.0, alignment=4.5, density_balance=3.0, critical_defects=["element_occluded"]),
        "expect_defects": ["element_occluded"],
        "expect_weighted_max": 3.0,
        "expect_alignment_cap": 2.5,
    },
]

_WEIGHTS = {"readability": 0.35, "hierarchy": 0.25, "alignment": 0.20, "density_balance": 0.20}


def _weighted(assessment: VlmSlideAssessment) -> float:
    return sum(getattr(assessment, k) * w for k, w in _WEIGHTS.items())


@pytest.mark.parametrize("scenario", GOLDEN_ANCHOR_SCENARIOS, ids=[s["name"] for s in GOLDEN_ANCHOR_SCENARIOS])
def test_golden_anchor_scenarios(scenario):
    out = _enforce_score_defect_consistency(scenario["raw"], expected_slide_id=scenario["raw"]["slide_id"])
    assert sorted(out.critical_defects) == sorted(scenario["expect_defects"])
    weighted = _weighted(out)
    if "expect_weighted_range" in scenario:
        lo, hi = scenario["expect_weighted_range"]
        assert lo <= weighted <= hi
    if "expect_weighted_max" in scenario:
        assert weighted <= scenario["expect_weighted_max"]
    if "expect_readability_cap" in scenario:
        assert out.readability <= scenario["expect_readability_cap"]
    if "expect_alignment_cap" in scenario:
        assert out.alignment <= scenario["expect_alignment_cap"]


def test_golden_anchor_determinism_three_rounds():
    import random

    rounds = 3
    per_anchor_scores: dict[str, list[tuple[float, float, float, float]]] = {}
    for r in range(rounds):
        shuffled = GOLDEN_ANCHOR_SCENARIOS[:]
        random.Random(r).shuffle(shuffled)
        for scenario in shuffled:
            out = _enforce_score_defect_consistency(
                scenario["raw"], expected_slide_id=scenario["raw"]["slide_id"]
            )
            per_anchor_scores.setdefault(scenario["name"], []).append(
                (out.readability, out.hierarchy, out.alignment, out.density_balance)
            )
    for name, scores in per_anchor_scores.items():
        first = scores[0]
        for r in scores[1:]:
            delta = max(abs(a - b) for a, b in zip(first, r, strict=True))
            assert delta == 0.0, f"{name} cross-round delta {delta} != 0.0"


def test_golden_anchor_mae_vs_human_baseline():
    human_baselines = {
        "anchor_pass_matrix": 4.5,
        "anchor_borderline_dense": 3.4,
        "anchor_fail_truncated": 2.925,
        "anchor_fail_occluded": 2.9,
    }
    deltas = []
    for scenario in GOLDEN_ANCHOR_SCENARIOS:
        out = _enforce_score_defect_consistency(scenario["raw"], expected_slide_id=scenario["raw"]["slide_id"])
        model_weighted = _weighted(out)
        human = human_baselines[scenario["name"]]
        deltas.append(abs(model_weighted - human))
    mae = sum(deltas) / len(deltas)
    assert mae <= 0.35, f"MAE {mae} > 0.35 vs human baseline"


def test_enforce_unwraps_nested_wrapper_objects():
    nested = _raw(
        critical_defects={"defects": ["text_truncated"]},
        actionable_fixes={"fixes": ["increase contrast"]},
    )
    out = _enforce_score_defect_consistency(nested, expected_slide_id="s01_x")
    assert out.critical_defects == ["text_truncated"]
    assert out.actionable_fixes == ["increase contrast"]


def test_enforce_unwraps_nested_wrapper_with_empty_lists():
    nested = _raw(critical_defects={"defects": []}, actionable_fixes={"fixes": []})
    out = _enforce_score_defect_consistency(nested, expected_slide_id="s01_x")
    assert out.critical_defects == []
    assert out.actionable_fixes == []


def test_enforce_rejects_wrapper_with_non_list_payload():
    bad = _raw(critical_defects={"defects": "text_truncated"})
    with pytest.raises(Exception):
        _enforce_score_defect_consistency(bad, expected_slide_id="s01_x")


def test_enforce_promotes_mangled_flat_variant_keys():
    mangled = {
        "slide_id": "s01_x",
        "critical_defects_defects": [],
        "actionable_fixes_fixes": [],
        "readability": 4.0,
        "hierarchy": 4.0,
        "alignment": 4.0,
        "density_balance": 4.0,
    }
    out = _enforce_score_defect_consistency(mangled, expected_slide_id="s01_x")
    assert out.critical_defects == []
    assert out.actionable_fixes == []


def test_enforce_promotes_nonempty_mangled_defects():
    mangled = _raw(critical_defects_defects=["text_truncated"])
    out = _enforce_score_defect_consistency(mangled, expected_slide_id="s01_x")
    assert out.critical_defects == ["text_truncated"]


class _FlakyVlm:
    def __init__(self, errors_then_response):
        self._plan = list(errors_then_response)
        self.calls = 0

    async def generate_structured(self, *, system_prompt, user_text, image_b64, json_schema, temperature=0.0, seed=42):
        self.calls += 1
        nxt = self._plan.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return dict(nxt), 50


@pytest.mark.asyncio
async def test_run_visual_qa_retries_on_429(tmp_path, monkeypatch):
    async def _no_sleep(_):
        return None

    monkeypatch.setattr("agent_runtime.visual_qa.asyncio.sleep", _no_sleep)
    img = tmp_path / "slide.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    renders = [{"slide_id": "s01_x", "image_uri": img.as_uri(), "page_index": 1}]
    vlm = _FlakyVlm(
        [
            Exception("429 Too Many Requests"),
            Exception("429 Too Many Requests"),
            _raw(slide_id="s01_x"),
        ]
    )
    agent = VisualQAAgent(vlm_client=vlm)
    out, tokens = await agent.run_visual_qa(
        job_id="j2",
        renders=renders,
        slide_layouts={"s01_x": "card_grid"},
        theme_id="exec_light",
        total_pages=1,
    )
    assert len(out["slides"]) == 1
    assert tokens == 50
    assert vlm.calls == 3


@pytest.mark.asyncio
async def test_run_visual_qa_raises_non_429_immediately(tmp_path):
    img = tmp_path / "slide.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    renders = [{"slide_id": "s01_x", "image_uri": img.as_uri(), "page_index": 1}]
    vlm = _FlakyVlm([Exception("500 Internal Server Error")])
    agent = VisualQAAgent(vlm_client=vlm)
    with pytest.raises(Exception, match="500"):
        await agent.run_visual_qa(
            job_id="j3",
            renders=renders,
            slide_layouts={"s01_x": "card_grid"},
            theme_id="exec_light",
            total_pages=1,
        )
    assert vlm.calls == 1
