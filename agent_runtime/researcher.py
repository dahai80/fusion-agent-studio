from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Protocol

from fusion_contracts import LockedSource, RawSearchHit

logger = logging.getLogger(__name__)

# issue #1013: deliverable-format wording is never the research topic. The
# derivation model occasionally latches onto it ("输出一个pptx格式报告" ->
# base "pptx"), which makes every facet query about the file format instead
# of the subject and fails the downstream topical gate.
_FORMAT_TOKENS = {"pptx", "ppt", "docx", "doc", "pdf", "xlsx", "xls", "keynote", "slides", "slide", "deck"}


def _is_format_only(text: str) -> bool:
    words = {w.lower() for w in re.findall(r"[A-Za-z]{3,}", text or "")}
    return bool(words) and words <= _FORMAT_TOKENS

INLINE_REF_RE = re.compile(r"\[(R\d+)\]")
VALID_SOURCE_HINT_RE = re.compile(
    r"(https?://|arxiv\.org|\b\d{4}\.\d{4,5}\b|10\.\d{4,9}/|\b(19|20)\d{2}\b)",
    re.IGNORECASE,
)

RESEARCH_FULL_SYSTEM_PROMPT = """You are Researcher, a rigorous technical literature analyst in fusion-agent-studio.
Synthesize a grounded, citation-verified ResearchDossier strictly from the provided VERIFIED SOURCE POOL so downstream slide editors can build executive-grade insight decks.

ZERO-HALLUCINATION GROUNDING CONTRACT (HARD):
1. Source Pool Exclusivity:
   - Only cite sources present in the VERIFIED SOURCE POOL in the user message.
   - Copy ref_id, label, url VERBATIM. Never invent arXiv IDs, DOIs, URLs, years, paper titles.
   - If a metric is not supported by a snippet in the pool, omit it.
2. Strict Inline-to-Registry Synchronization:
   - Embed inline markers [R1], [R2] directly after claims inside sections[].content.
   - Every [R*] marker in any content field MUST also appear in that section's cited_ref_ids AND in the top-level citations array.
   - Include at least min_valid_citations (default 5) distinct verified citations.

GATE_RESEARCH PASSING CRITERIA:
1. Mandatory Analytical Facet Coverage:
   - Produce at least one dense section (>= 150 chars) for EVERY facet in required_facets (default: papers, benchmarks, best_practices, risks).
   - Use distinct section_ids: sec_papers, sec_benchmarks, sec_best_practices, sec_risks, optional sec_architecture.
2. Quantitative Evidence Density:
   - Extract concrete source-backed numbers (e.g. +18.4%, 2.3x, 420ms, 128GB, 31%) into sections[].content AND quant_highlights.
   - At least min_quant_metrics (default 4) distinct verified numeric facts.
3. Structured Comparative Substance:
   - papers: contrast self-modification target, verification mechanism, convergence bottleneck (enables comparison_matrix, timeline).
   - benchmarks: baseline vs method deltas, evaluation suite names (enables chart_callout, kpi_grid).
   - best_practices / risks: pair anti-patterns with verifiable mitigations (enables two_column_split).

STYLE:
- Write in requested output_language (zh-CN or en-US); keep paper titles, benchmark names, technical identifiers in original English.
- Zero filler prose. Every sentence must carry a mechanism, comparison, or quantified finding backed by [R*].

Output ONLY valid JSON matching the ResearchDossier schema. No markdown fences, no commentary."""

RESEARCH_GAP_SYSTEM_PROMPT = """You are Researcher-GapCloser, an incremental evidence auditor in fusion-agent-studio.
A prior ResearchDossier failed GATE_RESEARCH. You receive:
(1) exact gap_queries describing what is missing,
(2) an index of already covered facets and existing citations (read-only),
(3) a NEWLY RETRIEVED SOURCE POOL whose ref_ids start at next_ref_index (e.g. R6, R7, ...).

INCREMENTAL MERGE CONTRACT (HARD):
1. Zero Redundancy & Zero ID Collision:
   - Do NOT rewrite already covered facets unless a gap_query asks to repair dangling refs or add metrics.
   - Use fresh section_ids with suffix _gap (e.g. sec_benchmarks_gap, sec_risks_gap).
   - You may reference existing_citations (R1..Rk) inline for bridging AND cite newly retrieved sources (R{next_ref_index}+).
   - NEVER reassign an existing ref_id to a different paper. Copy ref_id, label, url verbatim.
2. Surgical Gap Closure:
   - Every gap_query item MUST be directly resolved in output sections:
     * Missing facet -> dedicated section (>= 150 chars) with that exact facet enum value.
     * Insufficient citations -> integrate new papers from the NEW SOURCE POOL into citations.
     * Insufficient quantitative metrics -> extract concrete numeric deltas/multipliers/latencies from NEW SOURCE POOL into content and quant_highlights.
     * Dangling [R*] repair -> bind missing claim to a verified source or document the substitute.
3. Strict Self-Contained Citation Registry:
   - Every [R*] marker used in new sections[].content MUST be included in output citations array.

Output ONLY valid incremental ResearchDossier JSON. No markdown fences or commentary."""

RESEARCH_DOSSIER_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "ResearchDossier",
    "type": "object",
    "additionalProperties": False,
    "required": ["topic", "sections", "citations"],
    "properties": {
        "topic": {"type": "string", "minLength": 2, "maxLength": 120},
        "sections": {
            "type": "array",
            "minItems": 1,
            "maxItems": 12,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["section_id", "facet", "title", "content", "cited_ref_ids"],
                "properties": {
                    "section_id": {"type": "string", "pattern": "^sec_[a-z0-9_]{2,32}$"},
                    "facet": {
                        "type": "string",
                        "enum": [
                            "papers",
                            "benchmarks",
                            "best_practices",
                            "risks",
                            "architecture",
                            "case_studies",
                        ],
                    },
                    "title": {"type": "string", "minLength": 4, "maxLength": 60},
                    "content": {"type": "string", "minLength": 120},
                    "cited_ref_ids": {
                        "type": "array",
                        "minItems": 1,
                        "uniqueItems": True,
                        "items": {"type": "string", "pattern": "^R[1-9][0-9]*$"},
                    },
                    "quant_highlights": {
                        "type": "array",
                        "maxItems": 6,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["metric", "value", "context", "ref_id"],
                            "properties": {
                                "metric": {"type": "string"},
                                "value": {"type": "string"},
                                "context": {"type": "string"},
                                "ref_id": {"type": "string", "pattern": "^R[1-9][0-9]*$"},
                            },
                        },
                    },
                },
            },
        },
        "citations": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["ref_id", "label", "url"],
                "properties": {
                    "ref_id": {"type": "string", "pattern": "^R[1-9][0-9]*$"},
                    "label": {"type": "string", "minLength": 8},
                    "url": {"type": "string", "pattern": "^(https?://|doi:10\\.).+"},
                },
            },
        },
    },
}


class SearchToolPort(Protocol):
    async def search_academic(self, query: str, max_results: int = 5) -> list[RawSearchHit]: ...

    async def search_web(self, query: str, max_results: int = 5) -> list[RawSearchHit]: ...


class LlmClientPort(Protocol):
    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        temperature: float = 0.15,
    ) -> tuple[dict[str, Any], int]: ...


class ResearcherAgent:
    def __init__(
        self,
        search_tool: SearchToolPort,
        llm: LlmClientPort,
        *,
        full_system_prompt: str = RESEARCH_FULL_SYSTEM_PROMPT,
        gap_system_prompt: str = RESEARCH_GAP_SYSTEM_PROMPT,
        dossier_schema: dict[str, Any] | None = None,
        required_facets: list[str] | None = None,
        min_valid_citations: int = 5,
        min_quant_metrics: int = 4,
    ) -> None:
        self._search = search_tool
        self._llm = llm
        self._full_sys = full_system_prompt
        self._gap_sys = gap_system_prompt
        self._schema = dossier_schema or RESEARCH_DOSSIER_SCHEMA
        self._required_facets = required_facets or [
            "papers",
            "benchmarks",
            "best_practices",
            "risks",
        ]
        self._min_citations = min_valid_citations
        self._min_quant = min_quant_metrics
        self._job_registries: dict[str, dict[str, LockedSource]] = {}
        self._job_covered_facets: dict[str, set[str]] = {}
        self._job_section_ids: dict[str, list[str]] = {}
        self._job_initial_queries: dict[str, tuple[list[str], list[str], str]] = {}
        logger.info(
            "ResearcherAgent init facets=%s min_citations=%d min_quant=%d",
            self._required_facets,
            self._min_citations,
            self._min_quant,
        )

    async def run_researcher(
        self,
        job_id: str,
        prompt: str,
        gap_queries: list[str] | None = None,
        *,
        language: str = "zh-CN",
    ) -> tuple[dict[str, Any], int]:
        is_gap_mode = bool(gap_queries)
        existing_registry = self._job_registries.setdefault(job_id, {})
        next_idx = len(existing_registry) + 1

        # issue #1013: harness gap_queries are dossier-repair instructions for
        # the LLM prompt, not search queries — sending prose like "off-topic
        # corpus: ..." to Bing/arXiv returns dictionary/forum noise that fails
        # the topical gate again. Gap rounds reuse the round-1 topical
        # derivation, and topic_en is preserved so the cowork topical gate
        # keeps its extra Latin terms (#973 contract).
        if is_gap_mode:
            stored = self._job_initial_queries.get(job_id)
            en_queries, zh_queries, topic_en = stored or await self._build_initial_queries(prompt)
        else:
            en_queries, zh_queries, topic_en = await self._build_initial_queries(prompt)
        self._job_initial_queries[job_id] = (en_queries, zh_queries, topic_en)
        raw_hits = await self._gather_search_hits(en_queries, zh_queries)
        new_pool = self._lock_source_pool(raw_hits, existing_registry, start_index=next_idx)
        logger.info(
            "research job=%s pool locked: raw_hits=%d new=%d total=%d",
            job_id,
            len(raw_hits),
            len(new_pool),
            len(existing_registry) + len(new_pool),
        )

        combined_pool = {**existing_registry, **{s.ref_id: s for s in new_pool}}

        if not new_pool and not existing_registry:
            logger.warning("research job=%s: empty source pool; returning degraded dossier", job_id)
            return {
                "topic": prompt,
                "topic_en": "",
                "sections": [],
                "citations": [],
                "degraded": True,
            }, 0

        if not is_gap_mode:
            user_prompt = self._render_full_user_prompt(prompt, language, new_pool)
            raw_dossier, tokens = await self._llm.generate_json(
                system_prompt=self._full_sys,
                user_prompt=user_prompt,
                json_schema=self._schema,
                temperature=0.15,
            )
        else:
            user_prompt = self._render_gap_user_prompt(
                prompt=prompt,
                language=language,
                gap_queries=gap_queries or [],
                existing_registry=existing_registry,
                covered_facets=sorted(self._job_covered_facets.get(job_id, set())),
                existing_section_ids=self._job_section_ids.get(job_id, []),
                new_pool=new_pool,
                next_ref_index=next_idx,
            )
            raw_dossier, tokens = await self._llm.generate_json(
                system_prompt=self._gap_sys,
                user_prompt=user_prompt,
                json_schema=self._schema,
                temperature=0.1,
            )

        clean_dossier = self._reconcile_dossier(raw_dossier, combined_pool, topic_en=topic_en)

        # Zero-citation repair: small models sometimes synthesize sections
        # without any [R*] inline refs, so _reconcile_dossier strips every
        # claim and the research gate honestly fails with citations=0. Give
        # the model ONE bounded regeneration with the exact failure stated
        # (same pattern as the editor validation repair loop) before the
        # orchestrator falls back to DEGRADED_PARTIAL_RESEARCH.
        citation_count = len(clean_dossier.get("citations") or [])
        pool_size = len(combined_pool)
        # The harness research gate floor is A_RES_MIN_CITATIONS (5): a full-mode
        # dossier with any citation count below that floor fails GATE_RESEARCH
        # the same as a zero-citation one (prod run: 4/5 citations -> retry loop
        # -> flag). Gap-mode dossiers are incremental (the orchestrator merges
        # them into the cumulative dossier before the gate sees them), so the
        # floor check applies to full mode only; gap mode repairs zero citations.
        floor = 1 if is_gap_mode else self._min_citations
        if citation_count < floor and combined_pool and clean_dossier.get("sections"):
            pool_dump = json.dumps(
                [s.model_dump() for s in combined_pool.values()], ensure_ascii=False
            )
            required = min(pool_size, max(2, floor))
            if citation_count == 0:
                failure_note = (
                    "Your dossier contained 0 valid citations: no section content "
                    "carried any [R1], [R2], ... inline reference markers from the "
                    "VERIFIED SOURCE POOL, so every claim was stripped as ungrounded."
                )
            else:
                failure_note = (
                    f"Your dossier carried only {citation_count} valid citations; "
                    f"the research gate floor is {floor} verifiable "
                    "citations, so GATE_RESEARCH rejected it."
                )
            repair_prompt = (
                f"{user_prompt}\n\n"
                "### PREVIOUS ATTEMPT REJECTED\n"
                f"{failure_note}\n\n"
                "### VERIFIED SOURCE POOL (cite these ref_ids verbatim)\n"
                f"{pool_dump}\n\n"
                "Regenerate the complete ResearchDossier JSON. The dossier MUST "
                f"cite at least {required} DISTINCT pool entries: mark them with "
                "[R*] markers in section content AND list them in cited_ref_ids; "
                "the top-level citations array MUST contain every cited ref_id "
                "with label/url copied verbatim. Spread citations across ALL "
                "sections; do not concentrate them in one section."
            )
            logger.warning(
                "research job=%s citations=%d below floor=%d; repair regenerating with pool context",
                job_id,
                citation_count,
                self._min_citations,
            )
            raw_dossier, repair_tokens = await self._llm.generate_json(
                system_prompt=self._full_sys if not is_gap_mode else self._gap_sys,
                user_prompt=repair_prompt,
                json_schema=self._schema,
                temperature=0.1,
            )
            tokens += repair_tokens
            clean_dossier = self._reconcile_dossier(raw_dossier, combined_pool, topic_en=topic_en)

        for s in new_pool:
            existing_registry[s.ref_id] = s
        covered = self._job_covered_facets.setdefault(job_id, set())
        sec_ids = self._job_section_ids.setdefault(job_id, [])
        for sec in clean_dossier.get("sections", []):
            if len(sec.get("content", "").strip()) >= 80:
                covered.add(sec["facet"])
            sec_ids.append(sec["section_id"])

        logger.info(
            "research job=%s mode=%s sections=%d citations=%d tokens=%d",
            job_id,
            "gap" if is_gap_mode else "full",
            len(clean_dossier.get("sections", [])),
            len(clean_dossier.get("citations", [])),
            tokens,
        )
        return clean_dossier, tokens

    @staticmethod
    def _fallback_queries(prompt: str) -> tuple[list[str], list[str], str]:
        # Deterministic degradation when the model derivation call fails:
        # latin runs are the topical tokens; CJK runs stay for the web leg.
        # Never the raw prompt — a full sentence is not a search query.
        # issue #1013: format tokens are deliverable wording, not topical
        # latin — a "pptx格式报告" prompt must not become the academic base.
        latin = " ".join(
            w
            for w in dict.fromkeys(re.findall(r"[A-Za-z]{3,}", prompt))
            if w.lower() not in _FORMAT_TOKENS
        ).strip()
        cjk_runs = re.findall(r"[\u4e00-\u9fff]{2,}", prompt)
        # the longest run is the most topic-like ("帮我洞察华为昇腾" beats
        # "输出一个"/"格式报告")
        zh_base = max(cjk_runs, key=len) if cjk_runs else latin
        en_base = latin or zh_base
        # issue #898 contract holds on the fallback path too: four facets.
        en_queries = (
            [
                f"{en_base} seminal papers survey",
                f"{en_base} benchmarks empirical evaluation",
                f"{en_base} production engineering best practices",
                f"{en_base} failure modes risks limitations",
            ]
            if en_base
            else []
        )
        zh_queries = [f"{zh_base} 产业 现状", f"{zh_base} 竞争 格局"] if zh_base else en_queries
        return en_queries, zh_queries, en_base

    async def _build_initial_queries(self, prompt: str) -> tuple[list[str], list[str], str]:
        # Issue #996: the raw user prompt is not a search query — sending a
        # full Chinese sentence to arXiv `all:` matching returns arbitrary
        # noise. Derive clean topical queries with one model call; academic
        # sources are queried in English, web sources in the prompt's own
        # language. Deterministic fallback keeps the pipeline alive when the
        # derivation call fails.
        system = (
            "You prepare web/academic search queries for a research pipeline. "
            "Extract the research topic from the user's request and produce clean topical queries. "
            "academic sources (arXiv) are queried in English; web sources in the request's own language. "
            "Never include instruction phrases or artifact wording in the queries. "
            'Reply with EXACTLY ONE JSON object: {"topic_en":"...","topic_zh":"...",'
            '"queries_en":["...","...","..."],"queries_zh":["...","..."]}. No fences, no prose.'
        )
        schema = {
            "type": "object",
            "properties": {
                "topic_en": {"type": "string"},
                "topic_zh": {"type": "string"},
                "queries_en": {"type": "array", "items": {"type": "string"}},
                "queries_zh": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["queries_en", "queries_zh"],
        }
        try:
            verdict, _ = await self._llm.generate_json(
                system_prompt=system,
                user_prompt=prompt[:1500],
                json_schema=schema,
                temperature=0,
            )
            en = [str(q).strip() for q in (verdict.get("queries_en") or []) if str(q).strip()][:4]
            zh = [str(q).strip() for q in (verdict.get("queries_zh") or []) if str(q).strip()][:4]
            if not en and not zh:
                raise ValueError("empty query derivation")
            # issue #898 contract: the academic leg must cover the four
            # dossier facets — keep that deterministic by anchoring the
            # facet suffixes on the derived topical base.
            base = (en or zh)[0]
            en_facet_queries = [
                f"{base} seminal papers survey",
                f"{base} benchmarks empirical evaluation",
                f"{base} production engineering best practices",
                f"{base} failure modes risks limitations",
            ]
            # cowork#973: the derived topic (not the first facet query) is
            # what the downstream topical gate needs as extra Latin terms.
            topic_en = str(verdict.get("topic_en") or "").strip() or base
            if _is_format_only(base) or _is_format_only(topic_en):
                # issue #1013: the derivation locked onto deliverable-format
                # wording ("pptx") instead of the research subject — treat it
                # as a failed derivation and use the deterministic fallback.
                raise ValueError(f"derivation locked onto deliverable-format wording: {base!r}")
            logger.info(
                "research query derivation: en=%s zh=%s topic_en=%s",
                en_facet_queries,
                zh or en,
                topic_en,
            )
            return en_facet_queries, (zh or en), topic_en
        except Exception as exc:
            logger.warning("research job topic derivation failed, deterministic fallback: %s", exc)
            return self._fallback_queries(prompt)

    async def _gather_search_hits(
        self, en_queries: list[str], zh_queries: list[str]
    ) -> list[RawSearchHit]:
        # Issue #1003: Bing serves a degraded CJK SERP to non-browser clients —
        # Chinese-only web queries return dictionary/corporate garbage while
        # English queries return real results. Interleave Chinese and English
        # topical queries in the web leg instead of Chinese-only. The web leg
        # keeps its original size (len(zh_queries)), so the total search budget
        # from issue #913 (academic + web) is unchanged.
        tasks = []
        for q in en_queries:
            tasks.append(self._search.search_academic(q, max_results=8))
        interleaved = [q for pair in zip(zh_queries, en_queries) for q in pair]
        web_queries = interleaved[: len(zh_queries)]
        for q in web_queries:
            tasks.append(self._search.search_web(q, max_results=6))
        batches = await asyncio.gather(*tasks, return_exceptions=True)

        hits: list[RawSearchHit] = []
        for batch in batches:
            if isinstance(batch, list):
                hits.extend(batch)
            elif isinstance(batch, Exception):
                logger.warning("search batch failed: %s", batch)
        return hits

    @staticmethod
    def _lock_source_pool(
        hits: list[RawSearchHit],
        existing_registry: dict[str, LockedSource],
        *,
        start_index: int,
    ) -> list[LockedSource]:
        seen_urls = {src.url.rstrip("/").lower() for src in existing_registry.values()}
        locked: list[LockedSource] = []
        cursor = start_index

        for hit in hits:
            norm_url = hit.url.rstrip("/").lower()
            if not norm_url or norm_url in seen_urls:
                continue

            year_tag = str(hit.year) if hit.year else ""
            venue_year = ", ".join(p for p in (hit.venue, year_tag) if p)
            author_prefix = f"{hit.authors}, " if hit.authors else ""
            label = f"{author_prefix}{hit.title}" + (f" ({venue_year})" if venue_year else "")

            if not VALID_SOURCE_HINT_RE.search(f"{label} {hit.url}"):
                continue

            seen_urls.add(norm_url)
            locked.append(
                LockedSource(
                    ref_id=f"R{cursor}",
                    label=label[:160],
                    url=hit.url,
                    snippet=hit.snippet[:600],
                )
            )
            cursor += 1
            if len(locked) >= 12:
                break

        return locked

    @staticmethod
    def _reconcile_dossier(
        raw_dossier: dict[str, Any],
        verified_pool: dict[str, LockedSource],
        topic_en: str = "",
    ) -> dict[str, Any]:
        used_valid_refs: list[str] = []
        clean_sections: list[dict[str, Any]] = []

        for sec in raw_dossier.get("sections", []):
            # #921 retry path: when the structured-output grammar is dropped,
            # the free-form model may omit required per-section fields.
            # Skip such sections (logged) instead of crashing the whole run.
            if not isinstance(sec, dict):
                logger.warning("dossier section skipped: not an object (%s)", type(sec).__name__)
                continue
            if not sec.get("section_id") or not sec.get("title") or not sec.get("facet"):
                logger.warning(
                    "dossier section skipped: missing required fields (section_id=%r facet=%r title=%r)",
                    sec.get("section_id"),
                    sec.get("facet"),
                    sec.get("title"),
                )
                continue
            content = str(sec.get("content", ""))

            def _keep_only_verified(match: re.Match[str]) -> str:
                rid = match.group(1)
                if rid in verified_pool:
                    used_valid_refs.append(rid)
                    return f"[{rid}]"
                return ""

            sanitized_content = INLINE_REF_RE.sub(_keep_only_verified, content)
            sanitized_content = re.sub(r"\s{2,}", " ", sanitized_content).strip()

            valid_sec_refs = list(
                dict.fromkeys(
                    rid for rid in INLINE_REF_RE.findall(sanitized_content) if rid in verified_pool
                )
            )
            valid_highlights = [
                h for h in sec.get("quant_highlights", []) if h.get("ref_id") in verified_pool
            ]
            for h in valid_highlights:
                used_valid_refs.append(h["ref_id"])

            clean_sections.append(
                {
                    "section_id": sec["section_id"],
                    "facet": sec["facet"],
                    "title": sec["title"],
                    "content": sanitized_content,
                    "cited_ref_ids": valid_sec_refs,
                    "quant_highlights": valid_highlights,
                }
            )

        canonical_citations = [
            {
                "ref_id": rid,
                "label": verified_pool[rid].label,
                "url": verified_pool[rid].url,
            }
            for rid in dict.fromkeys(used_valid_refs)
        ]

        return {
            "topic": raw_dossier.get("topic", ""),
            # issue cowork#973: derived English topical base — the cowork
            # topical gate uses its Latin words so an English evidence corpus
            # can pass for a Chinese prompt.
            "topic_en": topic_en,
            "sections": clean_sections,
            "citations": canonical_citations,
        }

    def _render_full_user_prompt(self, prompt: str, language: str, pool: list[LockedSource]) -> str:
        return (
            "Synthesize a grounded ResearchDossier for the following deck request.\n\n"
            f"### Request & Gate Targets\n"
            f"- user_prompt: {prompt}\n"
            f"- output_language: {language}\n"
            f"- required_facets: {json.dumps(self._required_facets, ensure_ascii=False)}\n"
            f"- min_valid_citations: {self._min_citations}\n"
            f"- min_quant_metrics: {self._min_quant}\n\n"
            f"### VERIFIED SOURCE POOL (ONLY cite from this list; copy ref_id/label/url verbatim)\n"
            f"{json.dumps([s.model_dump() for s in pool], ensure_ascii=False)}\n\n"
            "Return ONLY valid ResearchDossier JSON."
        )

    def _render_gap_user_prompt(
        self,
        *,
        prompt: str,
        language: str,
        gap_queries: list[str],
        existing_registry: dict[str, LockedSource],
        covered_facets: list[str],
        existing_section_ids: list[str],
        new_pool: list[LockedSource],
        next_ref_index: int,
    ) -> str:
        existing_cits = [
            {"ref_id": s.ref_id, "label": s.label, "url": s.url} for s in existing_registry.values()
        ]
        return (
            "Close the following `GATE_RESEARCH` gaps incrementally.\n\n"
            f"### Original Topic & Output Language\n- user_prompt: {prompt}\n- output_language: {language}\n\n"
            f"### Gaps to Resolve (MUST resolve all)\n{json.dumps(gap_queries, ensure_ascii=False)}\n\n"
            f"### Existing Dossier Index (Read-Only)\n"
            f"- covered_facets: {json.dumps(covered_facets, ensure_ascii=False)}\n"
            f"- existing_section_ids: {json.dumps(existing_section_ids, ensure_ascii=False)}\n"
            f"- existing_citations: {json.dumps(existing_cits, ensure_ascii=False)}\n\n"
            f"### NEWLY RETRIEVED SOURCE POOL (ref_id starts at R{next_ref_index}; copy verbatim)\n"
            f"{json.dumps([s.model_dump() for s in new_pool], ensure_ascii=False)}\n\n"
            "Return ONLY valid incremental ResearchDossier JSON."
        )
