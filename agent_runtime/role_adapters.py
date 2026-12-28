from __future__ import annotations

import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx
from fusion_contracts import RawSearchHit

logger = logging.getLogger(__name__)

ARXIV_API_URL = "https://export.arxiv.org/api/query"
ATOM_NS = "http://www.w3.org/2005/Atom"
ARXIV_NS = "http://arxiv.org/schemas/atom"
MAX_ARXIV_RESULTS = 10
MAX_ARXIV_RESPONSE_BYTES = 1_000_000


@dataclass
class RoleValidationError(Exception):
    code: str
    message: str
    param: str = ""
    details: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.param:
            result["param"] = self.param
        if self.details:
            result["details"] = self.details
        return result


class GatewayStructuredClient:
    def __init__(self, gateway: Any, model: str = "") -> None:
        self._gateway = gateway
        self._model = model
        logger.info("GatewayStructuredClient initialized model=%s", model or "default")

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        temperature: float = 0.15,
    ) -> tuple[dict[str, Any], int]:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        return await self._generate(
            messages=messages,
            json_schema=json_schema,
            temperature=temperature,
        )

    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_text: str,
        image_b64: str,
        json_schema: dict[str, Any],
        temperature: float = 0.0,
        seed: int = 42,
    ) -> tuple[dict[str, Any], int]:
        media_type = "image/jpeg" if image_b64.startswith("/9j/") else "image/png"
        messages = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{media_type};base64,{image_b64}"},
                    },
                ],
            },
        ]
        return await self._generate(
            messages=messages,
            json_schema=json_schema,
            temperature=temperature,
            seed=seed,
        )

    async def _generate(
        self,
        *,
        messages: list[dict[str, Any]],
        json_schema: dict[str, Any],
        temperature: float,
        seed: int | None = None,
    ) -> tuple[dict[str, Any], int]:
        # Upstream fusion-mlx#2004: grammar-constrained decoding returns empty
        # content or hangs on complex schemas. Skip response_format entirely
        # and inject the schema into the prompt instead.
        schema_messages = _with_schema_reminder(messages, json_schema)
        # issue (integration acceptance 2026-12-26): researcher/deck role outputs
        # reliably exceed 4096 tokens and get truncated mid-JSON ("Unterminated
        # string"). Allow per-deployment override; default stays 4096.
        try:
            role_max_tokens = int(os.environ.get("FUSION_AGENT_STUDIO_ROLE_MAX_TOKENS", "4096"))
        except ValueError:
            role_max_tokens = 4096
        kwargs: dict[str, Any] = {
            "model": self._model,
            "temperature": temperature,
            "max_tokens": role_max_tokens,
        }
        if seed is not None:
            kwargs["seed"] = seed
        logger.info("Role structured generation started model=%s", self._model or "default")
        response = await self._gateway.chat(schema_messages, **kwargs)
        if getattr(response, "finish_reason", "") == "error":
            usage = getattr(response, "usage", {})
            message = usage.get("error", "Model generation failed") if isinstance(usage, dict) else "Model generation failed"
            logger.error("Role structured generation failed: %s", message)
            text = str(message)
            if "does not support image" in text or "does not support image, video, or audio" in text:
                raise RoleValidationError(
                    "MODEL_UNSUPPORTED_MODALITY",
                    "The configured role model does not accept image input; point visual-qa at a vision-capable model",
                )
            raise RoleValidationError("MODEL_TRANSPORT_ERROR", text)
        # Issue #965: finish_reason=length means the response was cut off
        # mid-JSON; resampling with the same max_tokens reproduces the
        # truncation (byte-identical output observed), so fail with a
        # distinct code instead of a confusing "not valid JSON".
        if getattr(response, "finish_reason", "") == "length":
            logger.error(
                "Role structured generation truncated (finish_reason=length, max_tokens=%d)",
                role_max_tokens,
            )
            raise RoleValidationError(
                "MODEL_OUTPUT_TRUNCATED",
                "Role output exceeded the token budget and was truncated mid-JSON; "
                "raise FUSION_AGENT_STUDIO_ROLE_MAX_TOKENS or shorten the prompt",
            )
        content = getattr(response, "content", "")
        try:
            result = _parse_object_json(content)
        except RoleValidationError as exc:
            logger.warning(
                "Role structured output invalid (%s) chars=%d tail=%r; resampling once without grammar",
                exc.code,
                len(content or ""),
                (content or "")[-120:],
            )
            response = await self._gateway.chat(schema_messages, **kwargs)
            if getattr(response, "finish_reason", "") == "error":
                usage = getattr(response, "usage", {})
                message = usage.get("error", "Model generation failed") if isinstance(usage, dict) else "Model generation failed"
                logger.error("Role structured resample failed: %s", message)
                raise RoleValidationError("MODEL_TRANSPORT_ERROR", str(message)) from exc
            if getattr(response, "finish_reason", "") == "length":
                logger.error("Role structured resample truncated (finish_reason=length)")
                raise RoleValidationError(
                    "MODEL_OUTPUT_TRUNCATED",
                    "Role output exceeded the token budget and was truncated mid-JSON; "
                    "raise FUSION_AGENT_STUDIO_ROLE_MAX_TOKENS or shorten the prompt",
                ) from exc
            result = _parse_object_json(getattr(response, "content", ""))
        tokens = _usage_total(getattr(response, "usage", {}))
        logger.info("Role structured generation completed tokens=%d", tokens)
        return result, tokens


def _with_schema_reminder(
    messages: list[dict[str, Any]],
    json_schema: dict[str, Any],
) -> list[dict[str, Any]]:
    required = sorted(json_schema.get("required", []))
    props = sorted((json_schema.get("properties") or {}).keys())
    reminder = (
        "Emit a single JSON object only, "
        "no markdown fences, no commentary. Required top-level keys: "
        + ", ".join(required)
        + ". Allowed top-level keys: "
        + ", ".join(props)
        + ". Honor every nested required field and enum value in this JSON Schema: "
        + json.dumps(json_schema, ensure_ascii=False)
    )
    new_messages: list[dict[str, Any]] = []
    inserted = False
    for msg in messages:
        if not inserted and msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                new_messages.append({"role": "user", "content": content + "\n\n" + reminder})
            else:
                new_messages.append(msg)
                new_messages.append({"role": "user", "content": reminder})
            inserted = True
            continue
        new_messages.append(msg)
    if not inserted:
        new_messages.append({"role": "user", "content": reminder})
    return new_messages


def _parse_object_json(content: Any) -> dict[str, Any]:
    if not isinstance(content, str):
        raise RoleValidationError("MODEL_OUTPUT_INVALID", "Model output must be a JSON object")
    text = content.strip()
    # Qwen3-class models emit reasoning blocks even under a strict JSON
    # response_format; strip them before the fenced-object extraction.
    text = re.sub(
        r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE
    ).strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1)
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        # Some models (observed with glm-5.3-flash, integration acceptance
        # 2026-12-26) emit near-JSON with stray escapes/unescaped quotes deep
        # in long citation labels; strict parsing fails, the resample returns
        # byte-identical output, and the whole role run dies. Try a repair
        # pass before giving up.
        try:
            import json_repair

            value = json_repair.loads(text)
        except Exception:
            logger.warning("Role model returned malformed JSON: %s content=%r", exc, text[:400])
            raise RoleValidationError("MODEL_OUTPUT_INVALID", "Model output is not valid JSON") from exc
        logger.warning("Role model JSON repaired via json_repair (%s)", exc)
    if not isinstance(value, dict):
        raise RoleValidationError("MODEL_OUTPUT_INVALID", "Model output must be a JSON object")
    return value


def _usage_total(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0
    total = usage.get("total_tokens")
    if isinstance(total, int) and not isinstance(total, bool):
        return max(0, total)
    values = [usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)]
    return sum(max(0, value) for value in values if isinstance(value, int) and not isinstance(value, bool))


class ArxivSearchTool:
    def __init__(self, client: Any = None) -> None:
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(20.0),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            # Loopback-hostile ambient proxies (macOS sysconf proxy) swallow
            # these requests; never route retrieval through trust_env.
            trust_env=False,
        )
        logger.info("ArxivSearchTool initialized")

    async def search_academic(self, query: str, max_results: int = 5) -> list[RawSearchHit]:
        return await self._search(query, max_results)

    async def search_web(self, query: str, max_results: int = 5) -> list[RawSearchHit]:
        return await self._search(query, max_results)

    async def _search(self, query: str, max_results: int) -> list[RawSearchHit]:
        normalized = query.strip()
        if not normalized:
            raise RoleValidationError("SEARCH_QUERY_INVALID", "Search query must not be empty", "query")
        limit = min(MAX_ARXIV_RESULTS, max(1, int(max_results)))
        params = {
            "search_query": f"all:{normalized}",
            "start": 0,
            "max_results": limit,
            "sortBy": "relevance",
            "sortOrder": "descending",
        }
        logger.info("Arxiv search started limit=%d", limit)
        try:
            response = await self._client.get(ARXIV_API_URL, params=params)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("Arxiv search transport failed: %s", exc)
            raise RoleValidationError("SEARCH_TRANSPORT_ERROR", "arXiv search request failed") from exc
        if len(response.content) > MAX_ARXIV_RESPONSE_BYTES:
            raise RoleValidationError("SEARCH_RESPONSE_INVALID", "arXiv response exceeds size limit")
        try:
            root = ET.fromstring(response.content)
            hits = _parse_arxiv_feed(root)
        except (ET.ParseError, ValueError, TypeError) as exc:
            logger.warning("Arxiv response parsing failed: %s", exc)
            raise RoleValidationError("SEARCH_RESPONSE_INVALID", "arXiv response is invalid") from exc
        logger.info("Arxiv search completed hits=%d", len(hits))
        return hits


class McpRetrievalSearch:
    # Issue #934: route researcher retrieval through cowork's
    # `fusion_retrieval_search` MCP tool (privacy fence enforced cowork-side:
    # tenant scope / internal_only / attachments force private-only with zero
    # outbound public HTTP). Attachment texts are passed in `attachments`,
    # never embedded in the query; `degraded_mode == "offline"` is surfaced
    # so gate consumers can pass private-source citations with the
    # degraded-quality flag.

    RETRIEVAL_TOOL = "fusion_retrieval_search"
    MAX_QUERY_CHARS = 2000
    MAX_ATTACHMENTS = 20

    def __init__(
        self,
        transport: Any,
        *,
        mode: str = "public",
        tenant_id: str | None = None,
        attachments: list[str] | None = None,
    ) -> None:
        if mode not in ("public", "private", "both"):
            raise RoleValidationError(
                "SEARCH_QUERY_INVALID", "retrieval mode must be public, private, or both", "mode"
            )
        self._transport = transport
        self._mode = mode
        self._tenant_id = (tenant_id or "").strip() or None
        self._attachments = [a for a in (attachments or []) if a][: self.MAX_ATTACHMENTS]
        self.last_degraded_mode = ""
        logger.info(
            "McpRetrievalSearch initialized mode=%s tenant=%s attachments=%d",
            mode,
            bool(self._tenant_id),
            len(self._attachments),
        )

    async def search_academic(self, query: str, max_results: int = 5) -> list[RawSearchHit]:
        return await self._search(query, max_results, source_kind="academic")

    async def search_web(self, query: str, max_results: int = 5) -> list[RawSearchHit]:
        return await self._search(query, max_results, source_kind="web")

    async def _search(self, query: str, max_results: int, *, source_kind: str) -> list[RawSearchHit]:
        normalized = query.strip()[: self.MAX_QUERY_CHARS]
        if not normalized:
            raise RoleValidationError("SEARCH_QUERY_INVALID", "Search query must not be empty", "query")
        arguments: dict[str, Any] = {"query": normalized, "mode": self._mode, "source_kind": source_kind}
        if self._tenant_id:
            arguments["tenant_id"] = self._tenant_id
        if self._attachments:
            arguments["attachments"] = self._attachments
        logger.info("MCP retrieval search started mode=%s source_kind=%s hits_cap=%d", self._mode, source_kind, max_results)
        try:
            response = await self._transport.call_tool(self.RETRIEVAL_TOOL, arguments)
        except Exception as exc:
            logger.warning("MCP retrieval search transport failed: %s", exc)
            raise RoleValidationError("SEARCH_TRANSPORT_ERROR", "retrieval MCP request failed") from exc
        err = response.get("error") if isinstance(response, dict) else None
        if err:
            logger.warning("MCP retrieval search server error: %s", err.get("message", "unknown"))
            raise RoleValidationError(
                "SEARCH_TRANSPORT_ERROR", f"retrieval MCP error: {err.get('message', 'unknown')}"
            )
        body = self._extract_result_text(response)
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, TypeError) as exc:
            logger.warning("MCP retrieval response parsing failed: %s", exc)
            raise RoleValidationError("SEARCH_RESPONSE_INVALID", "retrieval MCP response is invalid") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("hits"), list):
            raise RoleValidationError("SEARCH_RESPONSE_INVALID", "retrieval MCP response has no hits list")
        self.last_degraded_mode = str(payload.get("degraded_mode") or "")
        hits: list[RawSearchHit] = []
        for raw in payload["hits"][: max(1, int(max_results))]:
            if not isinstance(raw, dict):
                continue
            title = str(raw.get("title") or "").strip()
            url = str(raw.get("url") or "").strip()
            snippet = str(raw.get("snippet") or "").strip()
            if not title or not url or not snippet:
                continue
            hits.append(
                RawSearchHit(
                    title=title[:512],
                    authors=str(raw.get("authors") or "")[:512],
                    year=raw.get("year") if isinstance(raw.get("year"), int) else None,
                    venue=str(raw.get("venue") or "")[:256],
                    url=url[:1024],
                    snippet=snippet[:4096],
                    arxiv_id=str(raw.get("arxiv_id"))[:64] if raw.get("arxiv_id") else None,
                )
            )
        logger.info(
            "MCP retrieval search completed hits=%d degraded_mode=%s",
            len(hits),
            self.last_degraded_mode or "-",
        )
        return hits

    @staticmethod
    def _extract_result_text(response: Any) -> str:
        # Both studio transports return the full JSON-RPC envelope
        # {"jsonrpc", "id", "result": {"content": [...]}}; unwrap it before
        # looking for the tool's text content.
        envelope = response.get("result") if isinstance(response, dict) else None
        if not isinstance(envelope, dict):
            envelope = response if isinstance(response, dict) else {}
        content = envelope.get("content")
        if isinstance(content, list):
            parts = [
                item.get("text", "")
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            ]
            return "\n".join(p for p in parts if p)
        if isinstance(envelope.get("text"), str):
            return envelope["text"]
        return ""


def _parse_arxiv_feed(root: ET.Element) -> list[RawSearchHit]:
    hits: list[RawSearchHit] = []
    for entry in root.findall(f"{{{ATOM_NS}}}entry"):
        title = _clean_text(entry.findtext(f"{{{ATOM_NS}}}title"))
        summary = _clean_text(entry.findtext(f"{{{ATOM_NS}}}summary"))
        url = _clean_text(entry.findtext(f"{{{ATOM_NS}}}id"))
        # The feed serves http:// ids for many entries; normalize to the
        # canonical https scheme instead of dropping the hit.
        if url.startswith("http://arxiv.org/"):
            url = "https://arxiv.org/" + url[len("http://arxiv.org/"):]
        if not title or not summary or not url.startswith("https://arxiv.org/"):
            continue
        published = _clean_text(entry.findtext(f"{{{ATOM_NS}}}published"))
        try:
            year = int(published[:4]) if len(published) >= 4 else None
        except ValueError:
            year = None
        authors = ", ".join(
            name
            for name in (
                _clean_text(author.findtext(f"{{{ATOM_NS}}}name"))
                for author in entry.findall(f"{{{ATOM_NS}}}author")
            )
            if name
        )
        venue = _clean_text(entry.findtext(f"{{{ARXIV_NS}}}journal_ref"))
        arxiv_id = re.sub(r"v\d+$", "", urlparse(url).path.rsplit("/", 1)[-1])
        hits.append(
            RawSearchHit(
                title=title,
                authors=authors,
                year=year,
                venue=venue,
                url=url,
                snippet=summary,
                arxiv_id=arxiv_id or None,
            )
        )
    return hits


def _clean_text(value: str | None) -> str:
    return " ".join((value or "").split())
