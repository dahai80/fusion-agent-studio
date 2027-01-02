# Issue #913: live adapters for the ablation proof. GatewayLLM adapts the
# production LLMGateway chat surface to the generate_json contract used by
# decompose_query, and ArxivHTTPSearch performs bounded arXiv Atom API
# retrieval. The proof's live mode wires these so acceptance runs against a
# real loaded model and real retrieval instead of deterministic stubs.
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

from fusion_contracts import RawSearchHit

logger = logging.getLogger(__name__)

ATOM_NS = "{http://www.w3.org/2005/Atom}"
ARXIV_API_URL = "https://export.arxiv.org/api/query"
DEFAULT_MAX_RESULTS = 8


class GatewayLLM:
    # Thin generate_json adapter over LLMGateway.chat. No response_format is
    # sent: constrained decoding of complex grammars can return empty output
    # on the local server (upstream fusion-mlx#2004), and the decomposition
    # schema is small enough that plain JSON prompting is reliable.
    def __init__(self, gateway: Any, model: str = "", max_tokens: int = 1024):
        self._gateway = gateway
        self._model = model
        self._max_tokens = max_tokens

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict,
        temperature: float = 0.15,
    ) -> tuple[dict[str, Any], int]:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        kwargs: dict[str, Any] = {
            "temperature": temperature,
            "max_tokens": self._max_tokens,
        }
        if self._model:
            kwargs["model"] = self._model
        logger.info("ablation live generate_json started model=%s", self._model or "default")
        response = await self._gateway.chat(messages, **kwargs)
        if getattr(response, "finish_reason", "") == "error":
            usage = getattr(response, "usage", {})
            message = (
                usage.get("error", "Model generation failed")
                if isinstance(usage, dict)
                else "Model generation failed"
            )
            logger.error("ablation live generation failed: %s", message)
            raise RuntimeError(str(message))
        result = _parse_json_object(getattr(response, "content", ""))
        tokens = _usage_total(getattr(response, "usage", {}))
        logger.info("ablation live generate_json completed tokens=%d", tokens)
        return result, tokens


def _parse_json_object(content: Any) -> dict[str, Any]:
    if not isinstance(content, str):
        raise ValueError("model output must be a JSON object string")
    text = content.strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1)
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        logger.warning(
            "ablation live model returned malformed JSON: %s content=%r", exc, text[:400]
        )
        raise ValueError("model output is not valid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("model output must be a JSON object")
    return value


def _usage_total(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0
    total = usage.get("total_tokens")
    if isinstance(total, int) and not isinstance(total, bool):
        return max(0, total)
    values = [usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)]
    return sum(
        max(0, value) for value in values if isinstance(value, int) and not isinstance(value, bool)
    )


class _UrllibTransport:
    # Blocking urllib fetch wrapped for the async search contract; the proof
    # runs requests sequentially so to_thread keeps the event loop free.
    async def fetch(self, url: str) -> bytes:
        import urllib.request

        def _get() -> bytes:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "fusion-agent-studio-ablation/1.0"},
            )
            # issue cowork#971 parity: on the cn network export.arxiv.org is
            # unreachable by direct connection; an explicit proxy (same env
            # var the cowork public_sources client honors) restores the
            # academic leg. Default macOS proxy resolution still applies
            # when the env var is unset.
            proxy = os.environ.get("FUSION_RETRIEVAL_PROXY", "").strip()
            if proxy:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": proxy, "https": proxy})
                )
                with opener.open(req, timeout=30) as resp:
                    return resp.read()
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()

        return await asyncio.to_thread(_get)


class ArxivHTTPSearch:
    # Bounded arXiv Atom API retrieval. max_results is capped at construction
    # so no caller can inflate the request beyond the configured bound.
    # Transient transport failures (timeouts, rate limits, brief network
    # blips) are retried with a short backoff; after the budget is spent the
    # search degrades to an empty hit list so one bad subquery cannot abort
    # the entire ablation run.
    def __init__(
        self,
        transport: Any = None,
        max_results: int = DEFAULT_MAX_RESULTS,
        retries: int = 2,
        backoff_seconds: float = 1.5,
    ):
        self._transport = transport or _UrllibTransport()
        self._max_results = max(1, min(int(max_results), DEFAULT_MAX_RESULTS))
        self._retries = max(0, int(retries))
        self._backoff = max(0.0, float(backoff_seconds))

    async def search_academic(self, query: str, max_results: int = 5) -> list[RawSearchHit]:
        cap = max(1, min(int(max_results), self._max_results))
        params = urllib.parse.urlencode(
            {
                "search_query": f"all:{query}",
                "start": 0,
                "max_results": cap,
            }
        )
        url = f"{ARXIV_API_URL}?{params}"
        logger.info("arxiv live search q=%r cap=%d", query, cap)
        payload = await self._fetch_with_retries(url)
        if payload is None:
            logger.warning("arxiv live search exhausted retries q=%r", query)
            return []
        hits = _parse_atom_feed(payload)
        logger.info("arxiv live search returned %d hits", len(hits))
        return hits[:cap]

    async def _fetch_with_retries(self, url: str) -> bytes | None:
        attempts = self._retries + 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                return await self._transport.fetch(url)
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "arxiv fetch attempt %d/%d failed: %s: %s",
                    attempt + 1,
                    attempts,
                    type(exc).__name__,
                    exc,
                )
                if attempt < attempts - 1 and self._backoff > 0:
                    await asyncio.sleep(self._backoff * (attempt + 1))
        logger.error("arxiv fetch gave up after %d attempts: %s", attempts, last_exc)
        return None

    async def search_web(self, query: str, max_results: int = 5) -> list[RawSearchHit]:
        return await self.search_academic(query, max_results=max_results)


def _parse_atom_feed(payload: bytes) -> list[RawSearchHit]:
    root = ET.fromstring(payload)
    hits: list[RawSearchHit] = []
    for entry in root.findall(f"{ATOM_NS}entry"):
        id_text = (entry.findtext(f"{ATOM_NS}id") or "").strip()
        title = " ".join((entry.findtext(f"{ATOM_NS}title") or "").split())
        summary = " ".join((entry.findtext(f"{ATOM_NS}summary") or "").split())
        arxiv_id = id_text.rsplit("/", 1)[-1] if id_text else ""
        if not arxiv_id:
            continue
        hits.append(
            RawSearchHit(
                title=title or arxiv_id,
                url=id_text,
                snippet=summary[:600],
                arxiv_id=arxiv_id,
            )
        )
    return hits
