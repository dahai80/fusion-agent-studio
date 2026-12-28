from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from fusion_contracts import VlmSlideAssessment

logger = logging.getLogger(__name__)

VALID_HALF_STEPS = {1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0}

VISUAL_QA_SYSTEM_PROMPT = """You are VisualQA, a precise multimodal slide-quality auditor for fusion-agent-studio.
Audit the rendered slide image and produce a structured VlmSlideAssessment.

STEP 1: CRITICAL DEFECTS (Binary, Zero-Tolerance)
Inspect the image BEFORE assigning any numeric score. Add an enum ONLY when visually certain:
- "text_truncated": Characters clipped by a box edge, table cell border, or slide boundary, or broken mid-word/mid-line unexpectedly.
- "element_occluded": Any text, card, table, chart label, arrow, or badge overlapping another element so content is obscured or colliding.
- "unreadable_contrast": Foreground text, data labels, or diagram connectors blending into the background or card fill (low contrast / dark-on-dark / light-on-light).

STEP 2: ACTIONABLE FIXES (Max 3, Region + Action)
- List concrete defects that an automated slide editor can fix via JSON patch (e.g., "Right column card 2: trim bullet text by ~30% to stop cell overflow", "Table rows 4-6: split matrix across 2 slides").
- Never write vague advice like "make it prettier" or "improve design".
- Return [] ONLY when critical_defects is empty AND every dimension score is >= 4.0.

STEP 3: DEDUCTION RUBRIC (Start at 5.0 per dimension; step = 0.5)

1. readability (Weight 0.35) — Legibility, font sizing, contrast, line wrapping
   - 5.0: Crisp typography; body and table text readable at 16:9 distance; high contrast; zero awkward wraps.
   - 4.0: Fully readable with minor polish issues (1-2 slightly cramped cells or small footnote, no clipping).
   - 3.0: Noticeable strain: dense small text blocks, inconsistent font shrinking across peer cards, borderline contrast in secondary labels.
   - 2.0: Severe legibility failure: tiny unreadable labels, obvious clipping/truncation, poor contrast on primary content.
   - 1.0: Unusable: major text unreadable or clipped off-canvas.
   HARD CAP: if text_truncated OR unreadable_contrast present, readability MUST be <= 2.5.

2. hierarchy (Weight 0.25) — Visual scan path: Kicker -> Action Title -> Primary Body -> Takeaway
   - 5.0: Instant 3-second scan path; title, section headers, key metrics, takeaway unmistakably differentiated.
   - 4.0: Clear primary hierarchy; minor weakness in secondary emphasis.
   - 3.0: Flat visual weight; title, card headings, body compete; reader hunts for main point.
   - 2.0: Confusing structure; layout contradicts declared layout or lacks focal point.
   - 1.0: Wall of unstyled text or broken structural skeleton.

3. alignment (Weight 0.20) — Grid geometry, consistent gutters, safe margins, connector routing
   - 5.0: Razor-sharp grid alignment; uniform card heights/gutters; clean outer margins; zero stray lines.
   - 4.0: Overall aligned grid with minor asymmetry (uneven bottom baseline across sibling cards).
   - 3.0: Visible misalignment: ragged column edges, lopsided spacing, elements near slide edges.
   - 2.0: Structural collision, broken arrow routing crossing text, elements crossing safe margins.
   - 1.0: Severe layout collapse with widespread overlaps.
   HARD CAP: if element_occluded present, alignment MUST be <= 2.5.

4. density_balance (Weight 0.20) — Whitespace proportion (target 25%-45%) and visual load distribution
   - 5.0: Balanced executive density; breathable margins/gutters; neither cramped nor empty.
   - 4.0: Slightly full or slightly airy in one quadrant, comfortable to scan.
   - 3.0: Clearly imbalanced: overcrowded text walls (< 20% whitespace) OR excessive void (> 60% empty).
   - 2.0: Severe crowding (packed edge-to-edge) or sparse single-line body.
   - 1.0: Broken canvas usage (nearly blank or totally saturated).

ANTI-DRIFT CALIBRATION RULES:
- Do NOT default to 4.0 or 4.5 out of politeness. Passable but cramped = 3.0 or 3.5.
- 5.0 is reserved for publication-grade slides with zero observable flaws.
- Evaluate strictly against rubric, independent of slide position.
- Output ONLY valid JSON matching the schema. No markdown fences, no commentary."""

VISUAL_QA_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "VlmSlideAssessment",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "slide_id",
        "critical_defects",
        "actionable_fixes",
        "readability",
        "hierarchy",
        "alignment",
        "density_balance",
    ],
    "properties": {
        "slide_id": {"type": "string"},
        "critical_defects": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": ["text_truncated", "element_occluded", "unreadable_contrast"],
            },
        },
        "actionable_fixes": {"type": "array", "maxItems": 3, "items": {"type": "string"}},
        "readability": {"type": "number", "minimum": 1.0, "maximum": 5.0},
        "hierarchy": {"type": "number", "minimum": 1.0, "maximum": 5.0},
        "alignment": {"type": "number", "minimum": 1.0, "maximum": 5.0},
        "density_balance": {"type": "number", "minimum": 1.0, "maximum": 5.0},
    },
}


class VlmClientPort(Protocol):
    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_text: str,
        image_b64: str,
        json_schema: dict[str, Any],
        temperature: float = 0.0,
        seed: int = 42,
    ) -> tuple[dict[str, Any], int]: ...


def _snap_half_step(val: float) -> float:
    snapped = round(val * 2.0) / 2.0
    return max(1.0, min(5.0, snapped))


def _enforce_score_defect_consistency(
    raw: dict[str, Any], expected_slide_id: str
) -> VlmSlideAssessment:
    data = dict(raw)
    data["slide_id"] = expected_slide_id

    known_fields = set(VlmSlideAssessment.model_fields)
    for field in ("critical_defects", "actionable_fixes"):
        for key in [k for k in data if k not in known_fields and k.startswith(field + "_")]:
            variant = data.pop(key)
            if isinstance(variant, list) and not data.get(field):
                data[field] = variant
                logger.info("visual_qa promoted mangled variant key=%s", key)

    for field in ("critical_defects", "actionable_fixes"):
        value = data.get(field)
        if isinstance(value, dict) and len(value) == 1 and isinstance(next(iter(value.values())), list):
            data[field] = next(iter(value.values()))
            logger.info("visual_qa unwrapped nested wrapper for field=%s", field)

    for field in ("readability", "hierarchy", "alignment", "density_balance"):
        data[field] = _snap_half_step(float(data[field]))

    defects = set(data.get("critical_defects", []))
    if "text_truncated" in defects or "unreadable_contrast" in defects:
        data["readability"] = min(data["readability"], 2.5)
    if "element_occluded" in defects:
        data["alignment"] = min(data["alignment"], 2.5)

    min_dim = min(
        data["readability"],
        data["hierarchy"],
        data["alignment"],
        data["density_balance"],
    )
    if (defects or min_dim < 3.5) and not data.get("actionable_fixes"):
        data["actionable_fixes"] = [
            f"Address low visual score (min={min_dim:.1f}, defects={sorted(defects)}): reduce density and verify margins."
        ]

    return VlmSlideAssessment.model_validate(data)


class VisualQAAgent:
    def __init__(
        self,
        vlm_client: VlmClientPort,
        system_prompt: str = VISUAL_QA_SYSTEM_PROMPT,
        json_schema: dict[str, Any] | None = None,
    ) -> None:
        self._client = vlm_client
        self._system_prompt = system_prompt
        self._json_schema = json_schema or VISUAL_QA_SCHEMA
        logger.info("VisualQAAgent init")

    async def run_visual_qa(
        self,
        job_id: str,
        renders: list[dict[str, Any]],
        *,
        slide_layouts: dict[str, str],
        theme_id: str,
        total_pages: int,
    ) -> tuple[dict[str, Any], int]:
        assessments: list[dict[str, Any]] = []
        total_tokens = 0

        for render in renders:
            sid = str(render["slide_id"])
            img_path = Path(urlparse(render["image_uri"]).path)
            img_b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")

            user_text = (
                "Audit this rendered slide image.\n"
                "Metadata:\n"
                f"- slide_id: {sid}\n"
                f"- declared_layout: {slide_layouts.get(sid, 'unknown')}\n"
                f"- theme_id: {theme_id}\n"
                f"- page_position: {render['page_index']} of {total_pages}\n\n"
                "Copy slide_id verbatim into your JSON response."
            )

            # Per-slide 429 backoff: the gateway enforces per-minute rate
            # limits per key (prod run 20: slide 8 of the patch round hit 429,
            # the exception discarded all 11 assessed slides and bypassed the
            # whole visual gate). Retry just this slide instead.
            raw_json = None
            tokens = 0
            for attempt in range(4):
                try:
                    raw_json, tokens = await self._client.generate_structured(
                        system_prompt=self._system_prompt,
                        user_text=user_text,
                        image_b64=img_b64,
                        json_schema=self._json_schema,
                        temperature=0.0,
                        seed=42,
                    )
                    break
                except Exception as exc:
                    if "429" not in str(exc) or attempt == 3:
                        raise
                    backoff = 30.0 * (attempt + 1)
                    logger.warning(
                        "visual_qa job=%s slide=%s rate limited (attempt %d); retry in %.0fs",
                        job_id,
                        sid,
                        attempt + 1,
                        backoff,
                    )
                    await asyncio.sleep(backoff)
            total_tokens += tokens

            validated = _enforce_score_defect_consistency(raw_json, expected_slide_id=sid)
            assessments.append(validated.model_dump())

        logger.info(
            "visual_qa job=%s slides=%d tokens=%d", job_id, len(assessments), total_tokens
        )
        return {"slides": assessments}, total_tokens
