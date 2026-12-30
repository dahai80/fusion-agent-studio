import pytest
from fusion_contracts import (
    DeckAST as CanonicalDeckAST,
)
from fusion_contracts import (
    DeleteSlideOp as CanonicalDeleteSlideOp,
)
from fusion_contracts import (
    InsertAfterOp as CanonicalInsertAfterOp,
)
from fusion_contracts import (
    PatchOperation as CanonicalPatchOperation,
)
from fusion_contracts import (
    PatchOperationList as CanonicalPatchOperationList,
)
from fusion_contracts import (
    ReorderSlidesOp as CanonicalReorderSlidesOp,
)
from fusion_contracts import (
    ReplaceSlideOp as CanonicalReplaceSlideOp,
)
from fusion_contracts import (
    SlideNode as CanonicalSlideNode,
)

from agent_runtime.editor import (
    DeckAST,
    DeleteSlideOp,
    EditorAgent,
    InsertAfterOp,
    PatchOperation,
    ReorderSlidesOp,
    ReplaceSlideOp,
    SlideNode,
)


def test_editor_wire_models_are_canonical():
    from agent_runtime.editor import PATCH_OP_ADAPTER, PATCH_OPS_ADAPTER

    assert SlideNode is CanonicalSlideNode
    assert DeckAST is CanonicalDeckAST
    assert DeleteSlideOp is CanonicalDeleteSlideOp
    assert InsertAfterOp is CanonicalInsertAfterOp
    assert ReorderSlidesOp is CanonicalReorderSlidesOp
    assert ReplaceSlideOp is CanonicalReplaceSlideOp
    assert PatchOperation is CanonicalPatchOperation
    assert PATCH_OP_ADAPTER.core_schema["cls"] is CanonicalPatchOperation
    assert PATCH_OPS_ADAPTER.core_schema["cls"] is CanonicalPatchOperationList


class _FakeLlm:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def generate_json(self, *, system_prompt, user_prompt, json_schema, temperature=0.2):
        self.calls.append({"system": system_prompt, "user": user_prompt, "temp": temperature})
        return self._responses.pop(0), 100


def _agent(responses):
    return EditorAgent(llm=_FakeLlm(responses), max_parallel_chapters=2)


def _slide(sid, layout, **kw):
    return SlideNode(slide_id=sid, layout=layout, **kw)


def _ch(cid, slides):
    return {"chapter_id": cid, "chapter_title": cid.title(), "slides": slides}


def _plan_slide(sid, layout):
    return {
        "slide_id": sid,
        "layout": layout,
        "kicker": "k",
        "working_title": "t",
        "key_claim": "c",
        "source_section_ids": ["sec_papers"],
        "required_ref_ids": ["R1"],
    }


def test_repair_slide_layouts_restores_from_plan():
    chapter = _ch("c1", [_plan_slide("s01_a", "card_grid"), _plan_slide("s01_b", "timeline")])
    raw = [
        {"slide_id": "s01_a", "kicker": "k", "title": "t"},
        {"slide_id": "s01_b", "layout": "", "kicker": "k", "title": "t"},
        {"slide_id": "s01_zz", "kicker": "k", "title": "t"},
    ]
    repaired = EditorAgent._repair_slide_layouts(raw, chapter)
    assert repaired[0]["layout"] == "card_grid"
    assert repaired[1]["layout"] == "timeline"
    assert repaired[2]["layout"] == "card_grid"


def test_enforce_skeleton_alternation_no_consecutive_layout():
    skel = {
        "chapters": [
            _ch(
                "c1",
                [
                    _plan_slide("s01_cover", "cover"),
                    _plan_slide("s02_a", "comparison_matrix"),
                    _plan_slide("s03_b", "comparison_matrix"),
                    _plan_slide("s04_c", "comparison_matrix"),
                ],
            )
        ]
    }
    EditorAgent._enforce_skeleton_alternation(skel)
    layouts = [s["layout"] for s in skel["chapters"][0]["slides"]]
    assert layouts[0] == "cover"
    for i in range(1, len(layouts) - 1):
        if layouts[i] == "section_divider":
            continue
        assert layouts[i] != layouts[i + 1]


def test_enforce_skeleton_alternation_skips_cover_divider():
    skel = {
        "chapters": [
            _ch("c1", [_plan_slide("s01_cover", "cover")]),
            _ch("c2", [_plan_slide("s02_div", "section_divider")]),
            _ch(
                "c3",
                [
                    _plan_slide("s03_a", "card_grid"),
                    _plan_slide("s04_b", "card_grid"),
                ],
            ),
        ]
    }
    EditorAgent._enforce_skeleton_alternation(skel)
    assert skel["chapters"][0]["slides"][0]["layout"] == "cover"
    assert skel["chapters"][1]["slides"][0]["layout"] == "section_divider"
    last_two = [s["layout"] for s in skel["chapters"][2]["slides"]]
    assert last_two[0] != last_two[1]


def test_extract_neighbor_layouts():
    slides = [
        {"slide_id": "a_x", "layout": "cover"},
        {"slide_id": "b_x", "layout": "card_grid"},
        {"slide_id": "c_x", "layout": "timeline"},
        {"slide_id": "d_x", "layout": "kpi_grid"},
    ]
    info = EditorAgent._extract_neighbor_layouts(slides, {"b_x", "d_x"})
    assert info["b_x"]["prev_layout"] == "cover"
    assert info["b_x"]["next_layout"] == "timeline"
    assert info["d_x"]["next_layout"] is None


def test_filter_blast_radius_drops_rogue_ops():
    dirty = {"b_x"}
    ops = [
        ReplaceSlideOp(op="replace_slide", slide_id="b_x", slide=_slide("b_x", "card_grid")),
        ReplaceSlideOp(op="replace_slide", slide_id="z_x", slide=_slide("z_x", "card_grid")),
        InsertAfterOp(op="insert_after", target_slide_id="b_x", slide=_slide("b_x_p2", "timeline")),
        DeleteSlideOp(op="delete_slide", slide_id="z_x"),
        ReorderSlidesOp(op="reorder_slides", slide_ids=["a", "b"]),
    ]
    safe = EditorAgent._filter_blast_radius(ops, dirty)
    assert len(safe) == 2
    assert safe[0].slide_id == "b_x"
    assert safe[1].target_slide_id == "b_x"


def test_slice_dossier_for_chapter_filters():
    dossier = {
        "sections": [
            {"section_id": "sec_papers", "facet": "papers", "content": "a" * 150},
            {"section_id": "sec_bench", "facet": "benchmarks", "content": "b" * 150},
            {"section_id": "sec_risks", "facet": "risks", "content": "c" * 150},
        ],
        "citations": [
            {"ref_id": "R1", "label": "L1"},
            {"ref_id": "R2", "label": "L2"},
        ],
    }
    chapter = {
        "chapter_id": "c1",
        "chapter_title": "t",
        "slides": [
            _plan_slide("s01", "card_grid"),
        ],
    }
    chapter["slides"][0]["source_section_ids"] = ["sec_bench"]
    chapter["slides"][0]["required_ref_ids"] = ["R2"]
    sliced = EditorAgent._slice_dossier_for_chapter(dossier, chapter)
    assert len(sliced["sections"]) == 1
    assert sliced["sections"][0]["section_id"] == "sec_bench"
    assert len(sliced["citations"]) == 1
    assert sliced["citations"][0]["ref_id"] == "R2"


@pytest.mark.asyncio
async def test_plan_ast_chunked_happy_path():
    skeleton = {
        "meta": {"title": "T", "subtitle": "S", "language": "zh-CN"},
        "theme": {"theme_id": "exec_light", "aspect_ratio": "16:9"},
        "chapters": [
            _ch("c1", [_plan_slide("s01_a", "card_grid")]),
            _ch("c2", [_plan_slide("s02_b", "timeline")]),
        ],
    }
    ch1_resp = {
        "slides": [
            {
                "slide_id": "s01_a",
                "layout": "card_grid",
                "kicker": "k",
                "title": "t",
                "body": {"kind": "card_grid"},
                "citations": [],
            }
        ]
    }
    ch2_resp = {
        "slides": [
            {
                "slide_id": "s02_b",
                "layout": "timeline",
                "kicker": "k",
                "title": "t",
                "body": {"kind": "timeline"},
                "citations": [],
            }
        ]
    }
    agent = _agent([skeleton, ch1_resp, ch2_resp])
    dossier = {"sections": [], "citations": []}
    deck, tokens = await agent.plan_ast_chunked("j1", "topic", {"layout_budgets": {}}, dossier)
    assert deck["schema_version"] == "1.0"
    assert len(deck["slides"]) == 2
    assert tokens == 300


@pytest.mark.asyncio
async def test_generate_slide_patches_filters_rogue():
    current_ast = {
        "meta": {"language": "zh-CN"},
        "slides": [
            {"slide_id": "a_x", "layout": "cover"},
            {"slide_id": "b_x", "layout": "card_grid", "body": {"kind": "card_grid"}},
            {"slide_id": "c_x", "layout": "timeline"},
        ],
    }
    patch_resp = {
        "operations": [
            {
                "op": "replace_slide",
                "slide_id": "b_x",
                "slide": {
                    "slide_id": "b_x",
                    "layout": "card_grid",
                    "body": {"kind": "card_grid"},
                    "citations": [],
                },
            },
            {
                "op": "replace_slide",
                "slide_id": "c_x",
                "slide": {
                    "slide_id": "c_x",
                    "layout": "timeline",
                    "body": {"kind": "timeline"},
                    "citations": [],
                },
            },
        ]
    }
    agent = _agent([patch_resp])
    ops, tokens = await agent.generate_slide_patches(
        job_id="j2",
        schema={"layout_budgets": {}},
        current_ast=current_ast,
        dirty_slide_ids=["b_x"],
        diagnostics=[{"slide_id": "b_x", "code": "E_FONT_BELOW_FLOOR"}],
        visual_defects={"b_x": ["text_truncated"]},
        l1_instructions={},
        verified_citations=[],
    )
    assert len(ops) == 1
    assert ops[0]["slide_id"] == "b_x"
    assert tokens == 100


async def test_generate_slide_patches_salvages_valid_ops_from_malformed_output():
    # cn run_642d55bb856b (2026-12-30): the patcher LLM returned malformed ops
    # (unknown fields, missing payloads); PATCH_OPS_ADAPTER.validate_python on
    # the whole list raised ValidationError with 17 errors and crashed the
    # patch role, failing the entire deck run. Valid ops must be salvaged and
    # invalid ones dropped with a warning.
    current_ast = {
        "meta": {"language": "zh-CN"},
        "slides": [
            {"slide_id": "a_x", "layout": "cover"},
            {"slide_id": "b_x", "layout": "card_grid", "body": {"kind": "card_grid"}},
        ],
    }
    patch_resp = {
        "operations": [
            {"op": "set_body", "slide_id": "b_x", "body": {"kind": "card_grid"}},
            {"op": "replace_slide"},
            {
                "op": "replace_slide",
                "slide_id": "b_x",
                "slide": {
                    "slide_id": "b_x",
                    "layout": "card_grid",
                    "body": {"kind": "card_grid"},
                    "citations": [],
                },
            },
        ]
    }
    agent = _agent([patch_resp])
    ops, tokens = await agent.generate_slide_patches(
        job_id="j3",
        schema={"layout_budgets": {}},
        current_ast=current_ast,
        dirty_slide_ids=["b_x"],
        diagnostics=[{"slide_id": "b_x", "code": "E_FONT_BELOW_FLOOR"}],
        visual_defects={"b_x": ["text_truncated"]},
        l1_instructions={},
        verified_citations=[],
    )
    assert len(ops) == 1
    assert ops[0]["slide_id"] == "b_x"
    assert tokens == 100


def test_patch_ops_adapter_validates_all_four():
    from agent_runtime.editor import PATCH_OPS_ADAPTER

    ops_raw = [
        {
            "op": "replace_slide",
            "slide_id": "b_x",
            "slide": {
                "slide_id": "b_x",
                "layout": "card_grid",
                "body": {"kind": "card_grid"},
                "citations": [],
            },
        },
        {
            "op": "insert_after",
            "target_slide_id": "b_x",
            "slide": {
                "slide_id": "b_x_p2",
                "layout": "timeline",
                "body": {"kind": "timeline"},
                "citations": [],
            },
        },
        {"op": "delete_slide", "slide_id": "x_x"},
        {"op": "reorder_slides", "slide_ids": ["a", "b"]},
    ]
    ops = PATCH_OPS_ADAPTER.validate_python(ops_raw).root
    assert len(ops) == 4
    assert ops[0].op == "replace_slide"
    assert ops[1].op == "insert_after"
    assert ops[2].op == "delete_slide"
    assert ops[3].op == "reorder_slides"


@pytest.mark.asyncio
async def test_author_chapter_repairs_from_validation_error_feedback():
    # issue #935: role-internal multi-turn — a chapter whose first attempt
    # fails SlideNode validation is regenerated once with the exact errors
    # fed back, instead of crashing the whole deck run.
    skeleton = {
        "meta": {"title": "T", "subtitle": "S", "language": "zh-CN"},
        "theme": {"theme_id": "exec_light", "aspect_ratio": "16:9"},
        "chapters": [_ch("c1", [_plan_slide("s01_a", "card_grid")])],
    }
    bad_resp = {
        "slides": [
            {"layout": "card_grid", "kicker": "k", "title": "t", "body": {"kind": "card_grid"}}
        ]
    }
    good_resp = {
        "slides": [
            {
                "slide_id": "s01_a",
                "layout": "card_grid",
                "kicker": "k",
                "title": "t",
                "body": {"kind": "card_grid"},
                "citations": [],
            }
        ]
    }
    agent = _agent([skeleton, bad_resp, good_resp])
    deck, tokens = await agent.plan_ast_chunked(
        "j935", "topic", {"layout_budgets": {}}, {"sections": [], "citations": []}
    )
    assert len(deck["slides"]) == 1
    assert tokens == 300
    repair_call = agent._llm.calls[-1]
    assert "PREVIOUS ATTEMPT REJECTED" in repair_call["user"]
    assert repair_call["temp"] == 0.1


@pytest.mark.asyncio
async def test_author_chapter_repair_exhaustion_still_fails():
    skeleton = {
        "meta": {"title": "T", "subtitle": "S", "language": "zh-CN"},
        "theme": {"theme_id": "exec_light", "aspect_ratio": "16:9"},
        "chapters": [_ch("c1", [_plan_slide("s01_a", "card_grid")])],
    }
    bad_resp = {
        "slides": [
            {"layout": "card_grid", "kicker": "k", "title": "t", "body": {"kind": "card_grid"}}
        ]
    }
    agent = _agent([skeleton, bad_resp, bad_resp])
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        await agent.plan_ast_chunked(
            "j935b", "topic", {"layout_budgets": {}}, {"sections": [], "citations": []}
        )
    assert len(agent._llm.calls) == 3


@pytest.mark.asyncio
async def test_author_chapter_backfills_citation_labels_from_dossier():
    # DeckAST Citation (office-api compile) requires `label`; the loose
    # SlideNode.citations contract let the model emit bare ref_ids which 422ed
    # the compile endpoint. Editor must backfill deterministically.
    skeleton = {
        "meta": {"title": "T", "subtitle": "S", "language": "zh-CN"},
        "theme": {"theme_id": "exec_light", "aspect_ratio": "16:9"},
        "chapters": [_ch("c1", [_plan_slide("s01_a", "card_grid")])],
    }
    dossier = {
        "sections": [{"section_id": "sec_papers", "facet": "papers", "title": "t", "content": "x"}],
        "citations": [
            {
                "ref_id": "R1",
                "label": "vLLM adoption survey",
                "url": "https://arxiv.org/abs/2401.1",
            },
            {"ref_id": "R2", "label": "Bing corpus"},
        ],
    }
    resp = {
        "slides": [
            {
                "slide_id": "s01_a",
                "layout": "card_grid",
                "kicker": "k",
                "title": "t",
                "body": {"kind": "card_grid"},
                "citations": [
                    {"ref_id": "R1"},
                    {"ref_id": "R2"},
                    {"ref_id": "R9"},
                ],
            }
        ]
    }
    agent = _agent([skeleton, resp])
    deck, _tokens = await agent.plan_ast_chunked("j935c", "topic", {"layout_budgets": {}}, dossier)
    cites = deck["slides"][0]["citations"]
    assert cites[0]["label"] == "vLLM adoption survey"
    assert cites[0]["url"] == "https://arxiv.org/abs/2401.1"
    # R2 not in the chapter slice (not a required_ref_id) — falls back to ref_id
    assert cites[1]["label"] == "R2"
    assert "url" not in cites[1]
    assert cites[2]["label"] == "R9"


def test_section_prompt_forbids_zero_valued_measured_charts():
    from agent_runtime.editor import SECTION_AUTHOR_SYSTEM_PROMPT

    assert "all-zero" in SECTION_AUTHOR_SYSTEM_PROMPT
    assert "data unavailable" in SECTION_AUTHOR_SYSTEM_PROMPT


def test_patcher_prompt_rejects_zero_valued_measured_charts():
    from agent_runtime.editor import PATCHER_SYSTEM_PROMPT

    assert "E_MISSING_EVIDENCE" in PATCHER_SYSTEM_PROMPT
    assert "all-zero" in PATCHER_SYSTEM_PROMPT


def test_normalize_citation_labels_skips_preserved_fields():
    from agent_runtime.editor import EditorAgent

    slides = [{"citations": [{"ref_id": "R1", "label": "keep", "url": "u1"}]}]
    fixed = EditorAgent._normalize_citation_labels(slides, [{"ref_id": "R1", "label": "other"}])
    assert fixed == 0
    assert slides[0]["citations"][0] == {"ref_id": "R1", "label": "keep", "url": "u1"}


def test_skeleton_user_prompt_includes_compact_dossier():
    dossier = {
        "sections": [
            {"section_id": "sec_papers", "facet": "papers", "title": "t", "content": "x" * 500}
        ],
        "citations": [{"ref_id": "R1", "label": "L1"}],
    }
    text = EditorAgent._build_skeleton_user_prompt("topic", {}, dossier)
    assert "sec_papers" in text
    assert "R1" in text
    assert len(text) < 5000


def test_normalize_slide_titles_backfills_from_takeaway_and_body():
    from agent_runtime.editor import EditorAgent

    slides = [
        {"slide_id": "s1", "title": "", "takeaway": "推理成本下降 10x", "body": {}},
        {
            "slide_id": "s2",
            "title": "  ",
            "takeaway": "",
            "body": {"cards": [{"heading": "并行采样", "points": ["x"]}]},
        },
        {
            "slide_id": "s3",
            "title": "",
            "takeaway": "",
            "body": {"framing_question": "为何本地部署？"},
        },
        {"slide_id": "s4", "title": "", "takeaway": "", "body": {}},
    ]
    fixed = EditorAgent._normalize_slide_titles(slides, {"chapter_title": "差距结论"})
    assert fixed == 4
    assert slides[0]["title"] == "推理成本下降 10x"
    assert slides[1]["title"] == "并行采样"
    assert slides[2]["title"] == "为何本地部署？"
    assert slides[3]["title"] == "差距结论"


def test_normalize_slide_titles_keeps_valid_titles():
    from agent_runtime.editor import EditorAgent

    slides = [{"slide_id": "s1", "title": "已有标题", "takeaway": "被保留"}]
    assert EditorAgent._normalize_slide_titles(slides, {"chapter_title": "ch"}) == 0
    assert slides[0]["title"] == "已有标题"
