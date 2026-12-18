from agent_runtime.researcher import LockedSource, ResearcherAgent


def _pool():
    return {
        "R1": LockedSource(
            ref_id="R1",
            label="Auth, A (NeurIPS, 2024)",
            url="https://arxiv.org/abs/2401.00001",
            snippet="",
        ),
    }


def test_reconcile_skips_section_missing_facet():
    raw = {
        "topic": "t",
        "sections": [
            {
                "section_id": "sec_papers",
                "title": "papers",
                "content": "Body [R1] here.",
                "cited_ref_ids": ["R1"],
            },
            {
                "section_id": "sec_ok",
                "facet": "papers",
                "title": "ok",
                "content": "Body [R1] here.",
                "cited_ref_ids": ["R1"],
                "quant_highlights": [],
            },
        ],
        "citations": [],
    }
    out = ResearcherAgent._reconcile_dossier(raw, _pool())
    assert len(out["sections"]) == 1
    assert out["sections"][0]["section_id"] == "sec_ok"


def test_reconcile_skips_section_missing_title():
    raw = {
        "topic": "t",
        "sections": [
            {"section_id": "sec_no_title", "facet": "papers", "content": "Body [R1].", "cited_ref_ids": ["R1"]},
            {
                "section_id": "sec_ok",
                "facet": "papers",
                "title": "ok",
                "content": "Body [R1].",
                "cited_ref_ids": ["R1"],
                "quant_highlights": [],
            },
        ],
        "citations": [],
    }
    out = ResearcherAgent._reconcile_dossier(raw, _pool())
    assert len(out["sections"]) == 1
    assert out["sections"][0]["section_id"] == "sec_ok"


def test_reconcile_skips_non_object_section():
    raw = {
        "topic": "t",
        "sections": [
            "not-an-object",
            {
                "section_id": "sec_ok",
                "facet": "papers",
                "title": "ok",
                "content": "Body [R1].",
                "cited_ref_ids": ["R1"],
                "quant_highlights": [],
            },
        ],
        "citations": [],
    }
    out = ResearcherAgent._reconcile_dossier(raw, _pool())
    assert len(out["sections"]) == 1
    assert out["sections"][0]["section_id"] == "sec_ok"


def test_reconcile_skips_section_missing_section_id():
    raw = {
        "topic": "t",
        "sections": [
            {"facet": "papers", "title": "no id", "content": "Body [R1].", "cited_ref_ids": ["R1"]},
            {
                "section_id": "sec_ok",
                "facet": "papers",
                "title": "ok",
                "content": "Body [R1].",
                "cited_ref_ids": ["R1"],
                "quant_highlights": [],
            },
        ],
        "citations": [],
    }
    out = ResearcherAgent._reconcile_dossier(raw, _pool())
    assert len(out["sections"]) == 1
    assert out["sections"][0]["section_id"] == "sec_ok"
