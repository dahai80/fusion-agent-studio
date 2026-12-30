from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Protocol

from fusion_contracts import (
    DeckAST as DeckAST,
)
from fusion_contracts import (
    DeleteSlideOp as DeleteSlideOp,
)
from fusion_contracts import (
    InsertAfterOp as InsertAfterOp,
)
from fusion_contracts import (
    PatchOperation as PatchOperation,
)
from fusion_contracts import (
    PatchOperationList as PatchOperationList,
)
from fusion_contracts import (
    ReorderSlidesOp as ReorderSlidesOp,
)
from fusion_contracts import (
    ReplaceSlideOp as ReplaceSlideOp,
)
from fusion_contracts import (
    SlideNode as SlideNode,
)
from pydantic import TypeAdapter, ValidationError

logger = logging.getLogger(__name__)

LAYOUT_ENUM = (
    "cover",
    "section_divider",
    "kpi_grid",
    "comparison_matrix",
    "timeline",
    "two_column_split",
    "card_grid",
    "architecture_flow",
    "chart_callout",
)


PATCH_OP_ADAPTER = TypeAdapter(PatchOperation)
PATCH_OPS_ADAPTER = TypeAdapter(PatchOperationList)
SLIDE_LIST_ADAPTER = TypeAdapter(list[SlideNode])

SKELETON_SYSTEM_PROMPT = """You are Editor-SkeletonPlanner, an information architect for executive technical insight decks.
Convert a research dossier and user request into a balanced, high-density DeckSkeleton — NOT full slide bodies.

HARD PLANNING RULES:
1. Slide Count & Pacing: 10 to 18 slides for deep research decks (1 cover, 2-4 section_dividers, 7-13 content slides).
   - comparison_matrix for paper/method comparison
   - timeline for chronological evolution
   - two_column_split for best practices vs anti-patterns or code examples
   - architecture_flow for system pipelines, feedback loops, multi-agent architectures
   - chart_callout for quantitative benchmarks / scaling curves
   - kpi_grid for headline metrics / ROI summary
   - card_grid for taxonomy / 4-6 independent mechanisms
2. Layout Alternation (HARD): NEVER same content layout on two consecutive slides (ignoring cover, section_divider). Across >= 6 slides, at least 5 distinct content layouts (layout_diversity_ratio >= 0.45).
3. Stable Slide IDs: format `s{two_digit_index}_{short_snake_slug}` matching `^[a-zA-Z0-9_-]{2,48}$`. Globally unique.
4. Action Titles: every content slide's working_title must be an insight/conclusion sentence, NEVER a generic topic label. Target <= 24 zh visual units (ceiling 28).
5. Evidence Binding: assign exact source_section_ids and required_ref_ids from dossier. comparison_matrix, kpi_grid, chart_callout MUST bind at least 1 required_ref_ids.

Output ONLY valid JSON matching the DeckSkeleton schema. No markdown fences or prose."""

SECTION_AUTHOR_SYSTEM_PROMPT = """You are Editor-SectionAuthor, a precision technical writer compiling one chapter of a DeckAST v1.0 presentation.
You receive: (1) locked slide plans for this chapter, (2) research dossier excerpts + verified citations, (3) exact layout_budgets.

STRICT CONTRACT & BUDGET RULES:
1. Locked Skeleton Compliance: output exact slide_id and layout from plan. body.kind MUST equal layout. additionalProperties false.
2. Visual Character Budget & 85% Safety Margin:
   - zh-CN: 1 CJK = 1.0 unit, 1 ASCII = 0.5; en-US: 1 char ~= 0.55 unit.
   - Target <= 85% of every limit:
     * title <= 24 (max 28); takeaway <= 44 (max 52).
     * comparison_matrix: <= 5 cols, <= 6 rows, cell <= 30 (max 36). Row keys match columns[].key.
     * kpi_grid: strictly 3 or 4 cards; detail <= 30 (max 36).
     * timeline: 3-5 milestones; summary <= 34 (max 40).
     * card_grid: card count <= grid capacity (1x3: 3, 2x2: 4, 2x3: 6); <= 3 points/card; point <= 35 (max 42).
     * two_column_split: <= 5 items/pane OR code_block <= 14 lines. variant="contrast" with tone="negative" vs "positive" for Anti-Pattern vs Best Practice.
     * architecture_flow: <= 4 layers, total nodes <= 12, node label <= 13 (max 16). Edge "from"/"to" MUST match declared nodes[].id.
     * chart_callout: <= 4 series, <= 8 categories; series[].values length == categories length; 2-3 right-side insights.
3. Per-Layout Body Schema (compiler-validated; ONLY these fields per kind, field names exact):
   - cover: {"kind":"cover","badges":["<=8 zh units"]} (0-3 badges)
   - section_divider: {"kind":"section_divider","section_index":"01","framing_question":"<=24 zh units question sentence"}
   - kpi_grid: {"kind":"kpi_grid","cards":[{"value":"metric","label":"<=8 zh units","delta":"delta or omit","sentiment":"positive|negative|neutral","detail":"<=30 zh units"}]} (3-4 cards)
   - comparison_matrix: {"kind":"comparison_matrix","columns":[{"key":"k","header":"<=10 zh units","highlight":false}],"rows":[{"<column key>":"cell <=30 zh units"}],"footnote":"optional"} (2-5 cols, 1-6 rows; row keys MUST match columns[].key)
   - timeline: {"kind":"timeline","milestones":[{"period":"date","headline":"<=18 zh units","summary":"<=34 zh units","tag":"optional"}]} (3-5 milestones)
   - two_column_split: {"kind":"two_column_split","variant":"contrast|text_plus_code|balanced","left":{"heading":"<=10 zh units","tone":"positive|negative|neutral","items":[{"label":"<=8 zh units","detail":"<=30 zh units"}]},"right":{same shape}} (<=5 items/pane; code panes use "code_block":{"language":"...","code":"..."} <=14 lines instead of items)
   - card_grid: {"kind":"card_grid","grid":"2x2|1x3|2x3","cards":[{"tag":"optional","heading":"<=10 zh units","points":["<=35 zh units"]}]} (points/card <=3, cards <= grid capacity)
   - architecture_flow: {"kind":"architecture_flow","direction":"LR|TB","layers":[{"layer_id":"L1","label":"<=10 zh units","nodes":[{"id":"n1","label":"<=13 zh units","sublabel":"optional","tone":"primary|neutral|warn"}]}],"edges":[{"from":"n1","to":"n2","label":"optional","style":"solid|dashed"}]} (<=4 layers, total nodes <=12; edge from/to MUST match nodes[].id)
   - chart_callout: {"kind":"chart_callout","chart":{"chart_type":"bar|line|scatter","categories":["..."],"series":[{"name":"<=10 zh units","values":[1.0]}],"unit":"optional"},"insights":[{"heading":"<=10 zh units","detail":"<=28 zh units"}]} (<=4 series, <=8 categories; series[].values length == categories length; 1-3 insights)
4. Zero-Hallucination Citation Grounding:
   - Only use facts/numbers/ref_ids present in dossier excerpts. Copy Citation objects verbatim into slide.citations.
   - Every [R*] in slide text MUST exist in slide's citations array.
   - comparison_matrix, kpi_grid, chart_callout slides MUST have non-empty citations.
   - Never emit all-zero series as measured results. If the dossier has no verifiable non-zero quantitative evidence, change this slide to two_column_split with an explicit data unavailable heading and cite the evidence limitation; do not invent values.
5. High Signal-to-Noise: replace filler with concrete mechanisms, paper names, parameter scales, quantified deltas. Put caveats in speaker_notes.

Output ONLY valid JSON: {"slides": [SlideNode, ...]}. No markdown fences or commentary."""

PATCHER_SYSTEM_PROMPT = """You are Editor-Patcher, a surgical slide-AST repair engineer for fusion-office.
You receive ONLY failing (dirty) slides, neighbor layout constraints, static compiler diagnostics, visual QA defects, and optional L1 forced-downgrade commands.
Output the MINIMUM valid operations array that eliminates EVERY reported error/defect in one pass without new regressions.

DIAGNOSTIC-TO-FIX PLAYBOOK:
1. E_FONT_BELOW_FLOOR / W_CHAR_BUDGET_OVERFLOW / [TELEMETRY] Min rendered font / [VLM_CRITICAL] text_truncated:
   Cut visual char units in cited json_path by AT LEAST 25%-35% while keeping paper names, metrics, [R*] intact. Move secondary explanation into speaker_notes.
2. E_TABLE_DIM_EXCEEDED / [TELEMETRY] overcrowded / margin_violation:
   If rows > 6, cards > grid cap, or content cannot fit: split into 2 slides via replace_slide (Part 1) + insert_after (Part 2). Split slide id: `{original_slide_id}_p2`.
3. E_RENDER_OVERLAP / [TELEMETRY] overlapping bounding boxes / [VLM_CRITICAL] element_occluded:
   architecture_flow: reduce total nodes to <= 8, shorten labels <= 12 zh units, remove redundant edges, OR switch layout to two_column_split/card_grid.
   cards/tables: cut bullets per card <= 2 or trim cell length >= 30%.
4. W_CONSECUTIVE_LAYOUT:
   Inspect neighbor_layouts. Change dirty slide's layout (and rebuild body.kind) to a semantic layout distinct from BOTH neighbors.
5. W_MISSING_CITATION:
   Attach verified Citation objects from available_citations. NEVER fabricate citations.
6. E_MISSING_EVIDENCE:
   Remove the all-zero chart; change the slide to two_column_split with an explicit data unavailable heading and explain the missing evidence. Never replace zero values with invented measurements.
7. [TELEMETRY] too sparse (whitespace > 0.68):
   Enrich with concrete metrics, takeaway bar, or complementary card from available_citations/dossier. No empty fluff.

L1 FORCED DOWNGRADE PROTOCOL (HIGHEST PRIORITY):
If slide_id in l1_instructions (e.g. FORCE_L1_SIMPLIFY), normal trimming has failed:
- comparison_matrix or card_grid: MUST split into 2 slides (replace_slide + insert_after) with half rows/cards each; update titles with `(1/2)` and `(2/2)`.
- architecture_flow: MUST downgrade layout & body.kind to two_column_split or card_grid (check neighbors).
- chart_callout with crowding: trim series <= 2 and insights to 2 concise entries, or split insights into follow-up kpi_grid.

ANTI-OSCILLATION & BLAST-RADIUS GUARDRAILS:
- ONLY emit operations targeting dirty_slide_ids (plus new _p2 insert_after). NEVER modify or delete clean slides.
- Every replace_slide and insert_after MUST contain a COMPLETE, schema-valid SlideNode (never partial diffs).
- Preserve all valid [R*] citations and quantitative data unless splitting across two slides.
- If emitting both replace_slide and insert_after for same dirty slide: replace_slide FIRST, insert_after SECOND.
- Ensure layout == body.kind on every emitted SlideNode. No extra keys.

Output ONLY valid JSON matching the PatchOperationsEnvelope schema. No markdown fences or commentary."""

DECK_SKELETON_SCHEMA: dict[str, Any] = {
    "title": "DeckSkeleton",
    "type": "object",
    "additionalProperties": False,
    "required": ["meta", "theme", "chapters"],
    "properties": {
        "meta": {
            "type": "object",
            "required": ["title", "subtitle", "language"],
            "properties": {
                "title": {"type": "string"},
                "subtitle": {"type": "string"},
                "language": {"type": "string", "enum": ["zh-CN", "en-US"]},
            },
        },
        "theme": {
            "type": "object",
            "required": ["theme_id", "aspect_ratio"],
            "properties": {
                "theme_id": {
                    "type": "string",
                    "enum": ["exec_light", "tech_dark", "academic_clean"],
                },
                "aspect_ratio": {"type": "string", "const": "16:9"},
            },
        },
        "chapters": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["chapter_id", "chapter_title", "slides"],
                "properties": {
                    "chapter_id": {"type": "string"},
                    "chapter_title": {"type": "string"},
                    "slides": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "required": [
                                "slide_id",
                                "layout",
                                "kicker",
                                "working_title",
                                "key_claim",
                                "source_section_ids",
                                "required_ref_ids",
                            ],
                            "properties": {
                                "slide_id": {
                                    "type": "string",
                                    "pattern": "^[a-zA-Z0-9_-]{2,48}$",
                                },
                                "layout": {"type": "string", "enum": list(LAYOUT_ENUM)},
                                "kicker": {"type": "string"},
                                "working_title": {"type": "string"},
                                "key_claim": {"type": "string"},
                                "source_section_ids": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "required_ref_ids": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                            },
                        },
                    },
                },
            },
        },
    },
}

PATCH_OPERATIONS_ENVELOPE_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "PatchOperationsEnvelope",
    "type": "object",
    "additionalProperties": False,
    "required": ["operations"],
    "properties": {
        "operations": {
            "type": "array",
            "minItems": 1,
            "maxItems": 10,
            "items": {
                "oneOf": [
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["op", "slide_id", "slide"],
                        "properties": {
                            "op": {"type": "string", "const": "replace_slide"},
                            "slide_id": {"type": "string"},
                            "slide": {"type": "object"},
                        },
                    },
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["op", "target_slide_id", "slide"],
                        "properties": {
                            "op": {"type": "string", "const": "insert_after"},
                            "target_slide_id": {"type": "string"},
                            "slide": {"type": "object"},
                        },
                    },
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["op", "slide_id"],
                        "properties": {
                            "op": {"type": "string", "const": "delete_slide"},
                            "slide_id": {"type": "string"},
                        },
                    },
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["op", "slide_ids"],
                        "properties": {
                            "op": {"type": "string", "const": "reorder_slides"},
                            "slide_ids": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                ]
            },
        }
    },
}


class LlmClientPort(Protocol):
    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        temperature: float = 0.2,
    ) -> tuple[dict[str, Any], int]: ...


class EditorAgent:
    def __init__(
        self,
        llm: LlmClientPort,
        *,
        skeleton_system_prompt: str = SKELETON_SYSTEM_PROMPT,
        section_system_prompt: str = SECTION_AUTHOR_SYSTEM_PROMPT,
        patcher_system_prompt: str = PATCHER_SYSTEM_PROMPT,
        skeleton_schema: dict[str, Any] | None = None,
        section_schema: dict[str, Any] | None = None,
        patcher_schema: dict[str, Any] | None = None,
        max_parallel_chapters: int = 3,
    ) -> None:
        self._llm = llm
        self._skeleton_sys = skeleton_system_prompt
        self._section_sys = section_system_prompt
        self._patcher_sys = patcher_system_prompt
        self._skeleton_schema = skeleton_schema or DECK_SKELETON_SCHEMA
        self._section_schema = section_schema or {}
        self._patcher_schema = patcher_schema or PATCH_OPERATIONS_ENVELOPE_SCHEMA
        self._sem = asyncio.Semaphore(max_parallel_chapters)
        logger.info("EditorAgent init max_parallel_chapters=%d", max_parallel_chapters)

    async def plan_ast_chunked(
        self,
        job_id: str,
        prompt: str,
        schema: dict[str, Any],
        dossier: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], int]:
        total_tokens = 0
        budgets = schema.get("layout_budgets", {})
        dossier_data = dossier or {"sections": [], "citations": []}

        skeleton_user = self._build_skeleton_user_prompt(prompt, budgets, dossier_data)
        skeleton, tok_a = await self._llm.generate_json(
            system_prompt=self._skeleton_sys,
            user_prompt=skeleton_user,
            json_schema=self._skeleton_schema,
            temperature=0.2,
        )
        total_tokens += tok_a

        skeleton = self._normalize_skeleton(skeleton, prompt=prompt)
        self._enforce_skeleton_alternation(skeleton)

        chapters = skeleton["chapters"]
        tasks = [
            self._author_single_chapter(skeleton, ch, budgets, dossier_data) for ch in chapters
        ]
        chapter_results = await asyncio.gather(*tasks)

        all_slides: list[SlideNode] = []
        for slides, tok_c in chapter_results:
            all_slides.extend(slides)
            total_tokens += tok_c

        deck = DeckAST(
            schema_version="1.0",
            meta=skeleton["meta"],
            theme=skeleton["theme"],
            slides=all_slides,
        )
        logger.info(
            "editor plan_ast_chunked job=%s chapters=%d slides=%d tokens=%d",
            job_id,
            len(chapters),
            len(all_slides),
            total_tokens,
        )
        return deck.model_dump(by_alias=True), total_tokens

    async def generate_slide_patches(
        self,
        job_id: str,
        schema: dict[str, Any],
        current_ast: dict[str, Any],
        dirty_slide_ids: list[str],
        diagnostics: list[dict[str, Any]],
        visual_defects: dict[str, list[str]],
        l1_instructions: dict[str, str],
        verified_citations: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        slides = current_ast.get("slides", [])
        dirty_set = set(dirty_slide_ids)
        existing_ids = [s["slide_id"] for s in slides]

        dirty_slides = [s for s in slides if s["slide_id"] in dirty_set]
        neighbor_layouts = self._extract_neighbor_layouts(slides, dirty_set)
        filtered_diags = [d for d in diagnostics if d.get("slide_id") in dirty_set]

        user_prompt = (
            "Generate surgical `patch_slide` operations for the following dirty slides.\n\n"
            f"### Global Constraints\n- language: {current_ast.get('meta', {}).get('language', 'zh-CN')}\n"
            f"- existing_slide_ids: {json.dumps(existing_ids, ensure_ascii=False)}\n"
            f"- layout_budgets: {json.dumps(schema.get('layout_budgets', {}), ensure_ascii=False)}\n\n"
            f"### Neighbor Layout Map\n{json.dumps(neighbor_layouts, ensure_ascii=False)}\n\n"
            f"### Dirty Slides Current AST\n{json.dumps(dirty_slides, ensure_ascii=False)}\n\n"
            f"### Static Diagnostics\n{json.dumps(filtered_diags, ensure_ascii=False)}\n\n"
            f"### Visual Defects\n{json.dumps({k: v for k, v in visual_defects.items() if k in dirty_set}, ensure_ascii=False)}\n\n"
            f"### L1 Forced Downgrade Instructions\n{json.dumps({k: v for k, v in l1_instructions.items() if k in dirty_set}, ensure_ascii=False)}\n\n"
            f"### Available Verified Citations\n{json.dumps(verified_citations or [], ensure_ascii=False)}\n\n"
            'Return ONLY `{"operations": [...]}`.'
        )

        raw, tokens = await self._llm.generate_json(
            system_prompt=self._patcher_sys,
            user_prompt=user_prompt,
            json_schema=self._patcher_schema,
            temperature=0.1,
        )

        patch_cit_sources = list(verified_citations or []) + [
            c for sl in slides for c in sl.get("citations", []) or [] if isinstance(c, dict)
        ]
        raw_ops = raw.get("operations", [])
        patched_slides = [
            op["slide"]
            for op in raw_ops
            if isinstance(op, dict) and isinstance(op.get("slide"), dict)
        ]
        self._normalize_slide_titles(patched_slides)
        self._normalize_citation_labels(
            patched_slides,
            patch_cit_sources,
        )
        ops = []
        dropped_invalid = 0
        for raw_op in raw_ops:
            try:
                ops.extend(PATCH_OPS_ADAPTER.validate_python([raw_op]).root)
            except ValidationError:
                dropped_invalid += 1
        if dropped_invalid:
            logger.warning(
                "editor generate_slide_patches job=%s dropped %d invalid ops",
                job_id,
                dropped_invalid,
            )
        safe_ops = self._filter_blast_radius(ops, dirty_set)
        dropped = len(ops) - len(safe_ops)
        if dropped:
            logger.warning(
                "editor generate_slide_patches job=%s dropped %d out-of-blast-radius ops",
                job_id,
                dropped,
            )
        return [op.model_dump(by_alias=True) for op in safe_ops], tokens

    async def _author_single_chapter(
        self,
        skeleton: dict[str, Any],
        chapter: dict[str, Any],
        budgets: dict[str, Any],
        dossier: dict[str, Any],
    ) -> tuple[list[SlideNode], int]:
        async with self._sem:
            sliced_dossier = self._slice_dossier_for_chapter(dossier, chapter)
            user_prompt = (
                f'Author the slides for Chapter `{chapter["chapter_id"]}` ("{chapter["chapter_title"]}").\n\n'
                f"### Deck Context\n- deck_title: {skeleton['meta']['title']}\n"
                f"- language: {skeleton['meta']['language']}\n"
                f"- theme_id: {skeleton['theme']['theme_id']}\n\n"
                f"### Locked Layout Budgets\n{json.dumps(budgets, ensure_ascii=False)}\n\n"
                f"### Chapter Slide Plan\n{json.dumps(chapter['slides'], ensure_ascii=False)}\n\n"
                f"### Grounded Research Excerpts & Verified Citations\n{json.dumps(sliced_dossier, ensure_ascii=False)}\n\n"
                'Return ONLY `{"slides": [...]}`.'
            )
            raw, tokens = await self._llm.generate_json(
                system_prompt=self._section_sys,
                user_prompt=user_prompt,
                json_schema=self._section_schema,
                temperature=0.25,
            )
            slides = self._repair_slide_layouts(raw.get("slides", []), chapter)
            self._normalize_slide_titles(slides, chapter)
            self._normalize_citation_labels(slides, sliced_dossier.get("citations", []))
            try:
                slides = SLIDE_LIST_ADAPTER.validate_python(slides)
            except ValidationError as first_error:
                # issue #935: role-internal multi-turn repair — feed the exact
                # validation errors back for one bounded regeneration instead
                # of failing the whole deck run with MODEL_OUTPUT_INVALID.
                repair_prompt = (
                    f"{user_prompt}\n\n"
                    "### PREVIOUS ATTEMPT REJECTED\n"
                    f"Validation errors:\n{first_error}\n\n"
                    'Regenerate the complete corrected `{"slides": [...]}` JSON. '
                    "Fix every listed error (required fields, layout enum, slide_id pattern, body schema)."
                )
                logger.warning(
                    "editor chapter validation repair: chapter=%s errors=%d",
                    chapter.get("chapter_id", "?"),
                    first_error.error_count(),
                )
                raw, repair_tokens = await self._llm.generate_json(
                    system_prompt=self._section_sys,
                    user_prompt=repair_prompt,
                    json_schema=self._section_schema,
                    temperature=0.1,
                )
                tokens += repair_tokens
                slides = self._repair_slide_layouts(raw.get("slides", []), chapter)
                self._normalize_slide_titles(slides, chapter)
                self._normalize_citation_labels(slides, sliced_dossier.get("citations", []))
                slides = SLIDE_LIST_ADAPTER.validate_python(slides)
            return slides, tokens

    @staticmethod
    def _normalize_citation_labels(
        slides: list[Any], citation_sources: list[dict[str, Any]]
    ) -> int:
        # Small models emit `{"ref_id": ...}` without the `label` field the
        # office-api DeckAST Citation contract requires, which 422s the compile
        # endpoint. Backfill label/url deterministically from the dossier
        # citations instead of failing the run.
        lookup = {c["ref_id"]: c for c in citation_sources if c.get("ref_id")}
        fixed = 0
        for sl in slides:
            for cit in sl.get("citations", []) or []:
                if not isinstance(cit, dict) or not cit.get("ref_id") or cit.get("label"):
                    continue
                src = lookup.get(cit["ref_id"])
                cit["label"] = (src or {}).get("label") or cit["ref_id"]
                if src and src.get("url") and not cit.get("url"):
                    cit["url"] = src["url"]
                fixed += 1
        if fixed:
            logging.getLogger(__name__).info("editor citation label backfill: fixed=%d", fixed)
        return fixed

    @staticmethod
    def _repair_slide_layouts(raw_slides: list[Any], chapter: dict[str, Any]) -> list[Any]:
        # Small models drop the required `layout` field on some slides; restore
        # it from the locked chapter plan (by slide_id) instead of failing the
        # whole role run with MODEL_OUTPUT_INVALID.
        planned = {
            entry.get("slide_id"): entry.get("layout")
            for entry in chapter.get("slides", [])
            if isinstance(entry, dict)
        }
        repaired = 0
        for entry in raw_slides:
            if isinstance(entry, dict) and not entry.get("layout"):
                fallback = planned.get(entry.get("slide_id")) or "card_grid"
                entry["layout"] = fallback
                repaired += 1
        if repaired:
            logger.warning(
                "editor repaired missing layout on %d slide(s) in chapter %s",
                repaired,
                chapter.get("chapter_id", "?"),
            )
        return raw_slides

    @staticmethod
    def _normalize_slide_titles(slides: list[Any], chapter: dict[str, Any] | None = None) -> int:
        # office-api DeckAST requires a non-empty slide title (min_length=1);
        # small models occasionally emit "" and a single empty title 422s the
        # whole compile. Backfill deterministically: takeaway -> first usable
        # body string -> chapter title -> generic fallback.
        fixed = 0
        for idx, sl in enumerate(slides):
            if not isinstance(sl, dict) or str(sl.get("title") or "").strip():
                continue
            fallback = (
                str(sl.get("takeaway") or "").strip()
                or EditorAgent._first_body_text(sl.get("body"))
                or (str(chapter.get("chapter_title") or "").strip() if chapter else "")
                or f"Slide {idx + 1}"
            )
            sl["title"] = fallback[:40]
            fixed += 1
        if fixed:
            logger.warning("editor backfilled %d empty slide title(s)", fixed)
        return fixed

    @staticmethod
    def _first_body_text(body: Any) -> str:
        if not isinstance(body, dict):
            return ""
        for key in ("framing_question", "headline", "label", "header", "heading"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for collection in ("cards", "milestones", "insights", "columns"):
            for entry in body.get(collection) or []:
                if not isinstance(entry, dict):
                    continue
                for key in ("heading", "label", "header", "headline", "period"):
                    value = entry.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
        for pane in ("left", "right"):
            pane_obj = body.get(pane)
            if isinstance(pane_obj, dict):
                heading = pane_obj.get("heading")
                if isinstance(heading, str) and heading.strip():
                    return heading.strip()
        return ""

    @staticmethod
    def _build_skeleton_user_prompt(
        prompt: str, budgets: dict[str, Any], dossier: dict[str, Any]
    ) -> str:
        compact_sections = [
            {
                "section_id": s.get("section_id", f"sec_{i}"),
                "facet": s.get("facet", ""),
                "title": s.get("title", ""),
                "summary": str(s.get("content", ""))[:320],
            }
            for i, s in enumerate(dossier.get("sections", []))
        ]
        compact_cits = [
            {"ref_id": c.get("ref_id"), "label": c.get("label")}
            for c in dossier.get("citations", [])
        ]
        return (
            f"User Request: {prompt}\n\n"
            f"Layout Budgets:\n{json.dumps(budgets, ensure_ascii=False)}\n\n"
            f"Research Dossier Index:\n{json.dumps({'sections': compact_sections, 'citations': compact_cits}, ensure_ascii=False)}\n\n"
            "Produce the DeckSkeleton JSON."
        )

    @staticmethod
    def _slice_dossier_for_chapter(
        dossier: dict[str, Any], chapter: dict[str, Any]
    ) -> dict[str, Any]:
        needed_secs = {
            sid for sl in chapter.get("slides", []) for sid in sl.get("source_section_ids", [])
        }
        needed_refs = {
            rid for sl in chapter.get("slides", []) for rid in sl.get("required_ref_ids", [])
        }
        sections = [
            s
            for i, s in enumerate(dossier.get("sections", []))
            if not needed_secs or s.get("section_id", f"sec_{i}") in needed_secs
        ]
        citations = [
            c
            for c in dossier.get("citations", [])
            if not needed_refs or c.get("ref_id") in needed_refs
        ]
        return {"sections": sections, "citations": citations}

    @staticmethod
    def _normalize_skeleton(skeleton: dict[str, Any], *, prompt: str) -> dict[str, Any]:
        # #921 grammar-free retry can omit required top-level keys; fill safe defaults.
        if not isinstance(skeleton, dict):
            logger.warning("skeleton not an object (%s); using empty", type(skeleton).__name__)
            skeleton = {}
        meta = skeleton.get("meta") if isinstance(skeleton.get("meta"), dict) else {}
        meta = {
            "title": str(meta.get("title") or prompt or "Untitled Deck")[:120],
            "subtitle": str(meta.get("subtitle") or "")[:240],
            "language": meta.get("language")
            if meta.get("language") in ("zh-CN", "en-US")
            else "en-US",
        }
        theme = skeleton.get("theme") if isinstance(skeleton.get("theme"), dict) else {}
        theme = {
            "theme_id": theme.get("theme_id")
            if theme.get("theme_id") in ("exec_light", "tech_dark", "academic_clean")
            else "tech_dark",
            "aspect_ratio": "16:9",
        }
        raw_chapters = skeleton.get("chapters")
        chapters = list(raw_chapters) if isinstance(raw_chapters, list) else []
        if not isinstance(raw_chapters, list) and raw_chapters is not None:
            logger.warning(
                "skeleton chapters not a list (%s); dropped", type(raw_chapters).__name__
            )
        return {"meta": meta, "theme": theme, "chapters": chapters}

    @staticmethod
    def _enforce_skeleton_alternation(skeleton: dict[str, Any]) -> None:
        fallback_cycle = ["card_grid", "two_column_split", "comparison_matrix", "kpi_grid"]
        prev_layout: str | None = None
        for ch in skeleton.get("chapters", []):
            for sl in ch.get("slides", []):
                cur = sl["layout"]
                if cur in ("cover", "section_divider"):
                    continue
                if cur == prev_layout:
                    sl["layout"] = next(x for x in fallback_cycle if x != prev_layout)
                    logger.info(
                        "skeleton alternation: %s switched to %s", sl["slide_id"], sl["layout"]
                    )
                prev_layout = sl["layout"]

    @staticmethod
    def _extract_neighbor_layouts(
        slides: list[dict[str, Any]], dirty_set: set[str]
    ) -> dict[str, dict[str, str | None]]:
        info: dict[str, dict[str, str | None]] = {}
        for idx, sl in enumerate(slides):
            sid = sl["slide_id"]
            if sid not in dirty_set:
                continue
            info[sid] = {
                "current_layout": sl["layout"],
                "prev_layout": slides[idx - 1]["layout"] if idx > 0 else None,
                "next_layout": slides[idx + 1]["layout"] if idx + 1 < len(slides) else None,
            }
        return info

    @staticmethod
    def _filter_blast_radius(ops, dirty_set: set[str]):
        safe = []
        for op in ops:
            if op.op == "replace_slide" and op.slide_id in dirty_set:
                safe.append(op)
            elif op.op == "insert_after" and op.target_slide_id in dirty_set:
                safe.append(op)
            elif op.op == "delete_slide" and op.slide_id in dirty_set:
                safe.append(op)
        return safe
