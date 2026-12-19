from __future__ import annotations

from agent_runtime.editor import EditorAgent


def test_normalize_skeleton_fills_missing_meta():
    skeleton = {"theme": {"theme_id": "tech_dark", "aspect_ratio": "16:9"}, "chapters": []}
    out = EditorAgent._normalize_skeleton(skeleton, prompt="Demo deck")
    assert out["meta"]["title"] == "Demo deck"
    assert out["meta"]["language"] == "en-US"
    assert out["theme"]["theme_id"] == "tech_dark"


def test_normalize_skeleton_fills_missing_theme():
    skeleton = {"meta": {"title": "T", "subtitle": "S", "language": "en-US"}, "chapters": []}
    out = EditorAgent._normalize_skeleton(skeleton, prompt="ignored")
    assert out["theme"]["theme_id"] == "tech_dark"
    assert out["theme"]["aspect_ratio"] == "16:9"


def test_normalize_skeleton_fills_meta_subfields():
    skeleton = {
        "meta": {"title": "Real"},
        "theme": {"theme_id": "exec_light", "aspect_ratio": "16:9"},
        "chapters": [],
    }
    out = EditorAgent._normalize_skeleton(skeleton, prompt="ignored")
    assert out["meta"]["title"] == "Real"
    assert out["meta"]["subtitle"] == ""
    assert out["meta"]["language"] == "en-US"


def test_normalize_skeleton_drops_empty_chapters():
    skeleton = {
        "meta": {"title": "T", "subtitle": "S", "language": "en-US"},
        "theme": {"theme_id": "tech_dark", "aspect_ratio": "16:9"},
    }
    out = EditorAgent._normalize_skeleton(skeleton, prompt="ignored")
    assert out["chapters"] == []


def test_normalize_skeleton_preserves_existing_chapter():
    chapter = {
        "chapter_id": "ch1",
        "chapter_title": "One",
        "slides": [
            {
                "slide_id": "s1",
                "layout": "cover",
                "kicker": "",
                "working_title": "W",
                "key_claim": "K",
                "source_section_ids": [],
                "required_ref_ids": [],
            }
        ],
    }
    skeleton = {
        "meta": {"title": "T", "subtitle": "S", "language": "en-US"},
        "theme": {"theme_id": "tech_dark", "aspect_ratio": "16:9"},
        "chapters": [chapter],
    }
    out = EditorAgent._normalize_skeleton(skeleton, prompt="ignored")
    assert len(out["chapters"]) == 1
    assert out["chapters"][0]["chapter_id"] == "ch1"
