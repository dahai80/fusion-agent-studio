"""FusionMLX HTTP client — Agent Studio's only interface to fusion-mlx.

This module is the sole bridge between Agent Studio and fusion-mlx.
It communicates exclusively through HTTP — no direct imports of
fusion-mlx's engine, pool, or MLX code.

Layering (#753): this client owns ALL transport concerns — HTTP deadline,
transient-error retry, SSE streaming, secret masking. The routing layer
(agent_runtime/llm_gateway.LLMGateway) owns model routing — fallback chain,
circuit breaker, stats, concurrency semaphore — and delegates every HTTP
call to FusionMLXClient. There is exactly one HTTP client implementation;
LLMGateway is a routing wrapper, not a second client.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import httpx

# #509: single-point key resolution per config-conventions (fusion-core).
from fusion_core.config import client_key

# #13: retry policy type owned by the fusion-harness kernel (spec
# verification-infra-1108 §3.4) — this module projects env config onto it.
from fusion_harness import RetryPolicy

logger = logging.getLogger(__name__)


def default_base_url() -> str:
    # #753: single source for the default local LLM endpoint. Read at call
    # time (not import time) so env hot-swaps are honored on re-attach.
    return os.environ.get(
        "FUSION_GATEWAY_URL", f"http://localhost:{os.environ.get('FUSION_MLX_PORT', '11432')}/v1"
    )


@dataclass
class LLMResponse:
    """Structured response from an LLM call."""

    content: str
    tool_calls: list[dict] = field(default_factory=list)
    finish_reason: str = "stop"
    usage: dict = field(
        default_factory=lambda: {
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }
    )
    reasoning: str = ""


@dataclass
class StreamChunk:
    """A single chunk from a streaming LLM response."""

    delta_content: str = ""
    delta_tool_calls: list[dict] = field(default_factory=list)
    finish_reason: str | None = None
    usage: dict | None = None
    delta_reasoning: str = ""


def _reasoning_delta(delta: dict) -> str:
    # N9 (#348): thinking channel — servers expose reasoning under different
    # keys (vLLM/DeepSeek `reasoning_content`, mlx-lm `reasoning`, some
    # OpenAI-compatible shims `thinking`). Accept all, deterministic order.
    for key in ("reasoning_content", "reasoning", "thinking"):
        value = delta.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _normalize_usage(usage: dict) -> dict:
    # #483: reasoning-token split — meter downstream reads a single flat
    # `reasoning_tokens` key. Servers either report it flat (mlx-lm/gateway)
    # or nested OpenAI-style (`completion_tokens_details.reasoning_tokens`).
    # Total (prompt+completion) stays untouched: servers already embed
    # reasoning inside completion_tokens.
    if not isinstance(usage, dict):
        return {}
    out = dict(usage)
    if not out.get("reasoning_tokens"):
        details = out.get("completion_tokens_details")
        if isinstance(details, dict) and details.get("reasoning_tokens"):
            out["reasoning_tokens"] = details["reasoning_tokens"]
    return out


def _llm_deadline_seconds() -> float:
    # #13/as#615: the LLM deadline is declared once at this caller layer
    # (FUSION_LLM_DEADLINE_S) instead of hardcoded per call site — no callee
    # may add a private wrapper timeout on top. #664: fallback order is
    # FUSION_LLM_DEADLINE_S > FUSION_LLM_TIMEOUT > 900s — the inner HTTP
    # deadline must never undercut the outer per-call wait (previously 120s
    # default killed seat-agent long-document calls before the 600s env
    # override on the outer wait could take effect).
    for name in ("FUSION_LLM_DEADLINE_S", "FUSION_LLM_TIMEOUT"):
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        try:
            return float(raw)
        except ValueError:
            logger.warning("invalid %s=%r, ignoring", name, raw)
    return 900.0


def _llm_first_byte_seconds() -> float:
    # Issue #992: a fully-stalled upstream (no first byte, no error) is a
    # distinct failure mode from slow generation — in non-streaming mode
    # nothing is sent until completion, so the two are indistinguishable
    # without streaming. FUSION_LLM_FIRST_BYTE_S (default 0 = disabled)
    # opts a deployment into a per-read stall budget: the stalled attempt
    # fails early, the #649 retry ladder lands inside the caller's outer
    # wait instead of at its boundary. Only enable it when legitimate
    # non-streaming generations always start producing bytes within the
    # budget (streaming/first-token upstreams), otherwise slow generations
    # would be cut off.
    raw = os.environ.get("FUSION_LLM_FIRST_BYTE_S", "").strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
        return value if value > 0 else 0.0
    except ValueError:
        logger.warning("invalid FUSION_LLM_FIRST_BYTE_S=%r, ignoring", raw)
        return 0.0


def _llm_retry_config() -> RetryPolicy:
    # #649: transient 5xx / connection resets used to kill pipeline nodes
    # on a single 503 even though the backend recovered seconds later.
    # Kernel-owned RetryPolicy (#13): FUSION_LLM_RETRY_MAX = total attempts
    # (default 3), FUSION_LLM_RETRY_BACKOFF = base seconds (default 2.0);
    # delay = base * multiplier**attempt (2s/8s/32s), capped at max_backoff.
    # The classifier stays local (httpx types are not stdlib — kernel
    # accepts a custom retryable callable by design).
    try:
        attempts = int(os.environ.get("FUSION_LLM_RETRY_MAX", "3"))
    except ValueError:
        attempts = 3
    try:
        base = float(os.environ.get("FUSION_LLM_RETRY_BACKOFF", "2.0"))
    except ValueError:
        base = 2.0
    return RetryPolicy(
        attempts=max(1, attempts),
        base_backoff=max(0.0, base),
        multiplier=4.0,
        max_backoff=32.0,
    )


def _is_retryable_llm_error(exc: Exception) -> bool:
    # 4xx (auth/validation) fails fast — retrying can never succeed.
    # 5xx and transport errors (connection reset/timeout) are transient.
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]{8,}"
    r"|(?i:(api[_-]?key|authorization|access[_-]?token)[\"']?\s*[:=]\s*[\"']?[^\"',\s}]+))"
)


def _mask_secrets(text: str) -> str:
    # #657: log bodies must never carry credential-looking substrings.
    return _SECRET_RE.sub("<masked>", text)


def _llm_err_detail(exc: Exception) -> str:
    # #657: err= empty string made failures undiagnosable (F4 fake-honesty).
    # str(TimeoutError()) and some httpx timeouts are "" — always fall back
    # to repr, then <unknown>. HTTP errors carry status + body head so the
    # gateway auth_error body ("Missing API key") lands in the log.
    if isinstance(exc, httpx.HTTPStatusError):
        body = ""
        try:
            body = exc.response.text[:200]
        except Exception:
            body = "<body unreadable>"
        detail = f"HTTP {exc.response.status_code} body={body}"
    else:
        detail = str(exc) or repr(exc)
    detail = _mask_secrets(detail).replace("\n", " ").strip()
    return detail or "<unknown>"


@dataclass
class MCPTool:
    """An MCP tool definition discovered from a server."""

    name: str
    description: str
    input_schema: dict = field(default_factory=dict)


@dataclass
class MCPResource:
    """An MCP resource discovered from a server."""

    uri: str
    name: str
    description: str = ""
    mime_type: str = ""


class FusionMLXClient:
    """HTTP client for fusion-mlx's OpenAI-compatible API.

    All LLM interactions go through this class. It never imports
    any fusion-mlx internal module — only communicates via HTTP.
    """

    def __init__(
        self,
        base_url: str = "",
        api_key: str | None = None,
        timeout: float | None = None,
        default_model: str = "",
    ):
        # #753: default endpoint resolved via default_base_url() at call time
        # (single source, import-time freeze removed).
        if not base_url:
            base_url = default_base_url()
        if not base_url.rstrip("/").endswith("/v1"):
            base_url = base_url.rstrip("/") + "/v1"
        self.base_url = base_url.rstrip("/")
        # issue #856: model used when a caller passes an empty model id — on the
        # gateway path an empty model makes the gateway resolve its own default,
        # which can 404; the daemon's resolved default (incl. the env override)
        # must win instead.
        self.default_model = default_model
        # #509: key resolution is consolidated into fusion_core.config client_key()
        # (FUSION_CLIENT_KEY > deprecated alias warning > dev anonymous fallback
        # "local", prod fail-fast).
        # Explicit "" means anonymous (skips resolution); only None/missing goes
        # through the single resolution path.
        if api_key is None:
            api_key = client_key() or "local"
        self.api_key = api_key
        # #13: deadline declared once — default from FUSION_LLM_DEADLINE_S
        self.timeout = timeout if timeout is not None else _llm_deadline_seconds()
        self._client: httpx.AsyncClient | None = None

    def _request_timeout(self) -> float | httpx.Timeout:
        # Issue #992: when the stall budget is enabled, keep the total
        # deadline on connect/write/pool and cap only the per-read wait —
        # for non-streaming calls every byte (headers then body) arrives
        # from the stalled socket, so read timeout is the first-byte guard.
        first_byte = _llm_first_byte_seconds()
        # getattr: partially initialized instances (tests build clients via
        # __new__) may not carry the __init__ deadline; fall back to env.
        timeout = getattr(self, "timeout", None) or _llm_deadline_seconds()
        if first_byte <= 0:
            return timeout
        return httpx.Timeout(
            timeout,
            read=first_byte,
            write=timeout,
            connect=timeout,
            pool=timeout,
        )

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            # trust_env=False: the gateway/mlx endpoint is loopback; never route
            # LLM calls through ambient system proxies (macOS sysconf proxy
            # silently swallows 127.0.0.1 POSTs, 2026-12-27 editor-role hang).
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
                headers={"Authorization": f"Bearer {self.api_key}"},
                trust_env=False,
            )
        return self._client

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None

    async def chat(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        stream: bool = False,
        *,
        require_completion: bool = False,
        **kwargs,
    ) -> LLMResponse:
        """Call fusion-mlx's /v1/chat/completions endpoint.

        Args:
            model: Model name (e.g., "qwen3.5-9b").
            messages: Conversation messages in OpenAI format.
            tools: Optional tool definitions for function calling.
            temperature: Sampling temperature.
            max_tokens: Maximum tokens to generate.
            stream: Enable streaming (not yet implemented).
            **kwargs: Additional parameters to pass to the API.

        Returns:
            LLMResponse with content, tool_calls, and usage.
        """
        # issue #856: empty model resolves to the client default (gateway path).
        if not model:
            model = self.default_model or model
        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = tools
        payload.update(kwargs)

        # #649: retry transient 5xx / transport errors with exponential
        # backoff; 4xx fails fast. Policy type owned by the kernel (#13) —
        # the loop is async-local because the harness executor is sync.
        # Every retry is logged with attempt count + upstream so failures
        # stay diagnosable.
        policy = _llm_retry_config()
        for attempt in range(policy.attempts):
            try:
                resp = await self.client.post(
                    "/chat/completions", json=payload, timeout=self._request_timeout()
                )
                resp.raise_for_status()
                break
            except Exception as e:
                if not _is_retryable_llm_error(e) or attempt == policy.attempts - 1:
                    # #657: log on every final failure (4xx fail-fast too) —
                    # a silent raise hid the gateway auth_error body.
                    logger.error(
                        "LLM call failed after %d attempts upstream=%s err=%s",
                        attempt + 1,
                        self.base_url,
                        _llm_err_detail(e),
                    )
                    raise
                delay = min(
                    policy.base_backoff * (policy.multiplier**attempt),
                    policy.max_backoff,
                )
                logger.warning(
                    "LLM call retry attempt=%d/%d upstream=%s err=%s next_in=%.1fs",
                    attempt + 1,
                    policy.attempts,
                    self.base_url,
                    _llm_err_detail(e),
                    delay,
                )
                await asyncio.sleep(delay)
        data = resp.json()

        # Gateway/mlx can return 200 with an error envelope or "choices": null
        # (e.g. degraded backend) — subscripting None raised TypeError
        # ('NoneType' object is not subscriptable) and killed the whole
        # graph.execute. Surface a readable error instead.
        choices = data.get("choices") or []
        if require_completion and (
            data.get("error") or not choices or not choices[0].get("finish_reason")
        ):
            logger.error("Missing or invalid research completion receipt")
            return LLMResponse(content="", finish_reason="error", usage=_normalize_usage(data.get("usage")))
        if not choices:
            err = data.get("error") or data
            raise RuntimeError(f"chat/completions returned no choices: {str(err)[:300]}")
        choice = choices[0]
        message = choice.get("message") or {}

        # Gateway may serialize absent fields as explicit nulls — dict.get
        # defaults only fire on MISSING keys, so nulls leaked through as None
        # and blew up downstream ('NoneType' object is not subscriptable).
        return LLMResponse(
            content=message.get("content") or "",
            tool_calls=message.get("tool_calls") or [],
            finish_reason=choice.get("finish_reason") or "stop",
            usage=_normalize_usage(data.get("usage") or {}),
            reasoning=_reasoning_delta(message),
        )

    async def list_models(self) -> list[dict[str, Any]]:
        """List available models from fusion-mlx."""
        resp = await self.client.get("/models")
        resp.raise_for_status()
        data = resp.json()
        return data.get("data", [])

    async def unload_model(self, model_id: str) -> dict[str, Any]:
        """Unload a model from fusion-mlx's engine pool.

        Proxies to POST /v1/models/{model_id}/unload. Requires the client's
        api_key to satisfy fusion-mlx's admin auth (Bearer matches configured
        key); local loopback deployments pass source-check in dev mode.
        Returns the raw response dict on success.

        Non-fatal by design: callers (workflow runtime per-node unload) must
        treat failure as a warning, not an error, so a transient 401/404 from
        an already-evicted model never aborts the workflow.
        """
        resp = await self.client.post(f"/models/{model_id}/unload")
        resp.raise_for_status()
        return resp.json()

    async def health(self) -> bool:
        """Check if fusion-mlx is healthy and reachable."""
        try:
            resp = await self.client.get("/models", timeout=2.0)
            return resp.status_code == 200
        except Exception:
            return False

    async def get_server_stats(self) -> dict[str, Any]:
        """Get server statistics from fusion-mlx."""
        try:
            resp = await self.client.get("/stats", timeout=5.0)
            resp.raise_for_status()
            return resp.json()
        except Exception:
            return {}

    async def create_agent_session(
        self,
        model: str,
        system_prompt: str = "",
        tools: list[dict] | None = None,
    ) -> dict[str, Any]:
        """Create an agent session via OpenClaw protocol."""
        payload = {"model": model, "system_prompt": system_prompt}
        if tools:
            payload["tools"] = tools
        resp = await self.client.post("/openclaw/agent/sessions", json=payload)
        resp.raise_for_status()
        return resp.json()

    async def submit_tool_result(
        self, session_id: str, tool_call_id: str, result: str
    ) -> dict[str, Any]:
        """Submit a tool execution result back to the agent session."""
        payload = {
            "session_id": session_id,
            "tool_call_id": tool_call_id,
            "result": result,
        }
        resp = await self.client.post("/openclaw/agent/tool-results", json=payload)
        resp.raise_for_status()
        return resp.json()

    async def chat_stream(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        *,
        require_completion: bool = False,
        **kwargs,
    ) -> AsyncIterator[StreamChunk]:
        """Stream chat completions from fusion-mlx.

        Yields StreamChunk objects as tokens arrive.
        """
        # issue #856: empty model resolves to the client default (gateway path).
        if not model:
            model = self.default_model or model
        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
        payload.update(kwargs)
        payload.setdefault("stream_options", {"include_usage": True})

        # #649: retry the stream-open only (before the first chunk) —
        # once tokens flow, a retry would duplicate output. Kernel-owned
        # policy type (#13).
        policy = _llm_retry_config()
        for attempt in range(policy.attempts):
            try:
                stream_cm = self.client.stream(
    "POST", "/chat/completions", json=payload, timeout=self._request_timeout()
)
                response = await stream_cm.__aenter__()
                response.raise_for_status()
                break
            except Exception as e:
                if not _is_retryable_llm_error(e) or attempt == policy.attempts - 1:
                    logger.error(
                        "LLM stream open failed after %d attempts upstream=%s err=%s",
                        attempt + 1,
                        self.base_url,
                        _llm_err_detail(e),
                    )
                    raise
                delay = min(
                    policy.base_backoff * (policy.multiplier**attempt),
                    policy.max_backoff,
                )
                logger.warning(
                    "LLM stream open retry attempt=%d/%d upstream=%s err=%s next_in=%.1fs",
                    attempt + 1,
                    policy.attempts,
                    self.base_url,
                    _llm_err_detail(e),
                    delay,
                )
                await asyncio.sleep(delay)

        finished = False
        pending = None
        try:
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    if require_completion and pending is not None:
                        raise RuntimeError("Multiple data lines in research stream frame")
                    pending = line[5:].lstrip()
                elif line:
                    continue
                if pending is None or (require_completion and line):
                    continue
                data_str, pending = pending, None
                if data_str.strip() == "[DONE]":
                    return
                try:
                    data = json.loads(data_str)
                except json.JSONDecodeError as exc:
                    if require_completion:
                        raise RuntimeError("Malformed research stream frame") from exc
                    logger.warning("Failed to parse SSE chunk: %s", data_str[:100])
                    continue

                if data.get("error"):
                    raise RuntimeError("Upstream chat stream returned an error")
                choices = data.get("choices") or [{}]
                choice = choices[0]
                delta = choice.get("delta") or {}
                finish_reason = choice.get("finish_reason")
                usage = data.get("usage")
                if require_completion and finished and (delta or finish_reason):
                    raise RuntimeError("Unexpected generation after research finish")
                finished = finished or bool(finish_reason)

                chunk = StreamChunk(
                    delta_content=delta.get("content") or "",
                    delta_tool_calls=delta.get("tool_calls") or [],
                    finish_reason=finish_reason,
                    usage=_normalize_usage(usage or {}),
                    delta_reasoning=_reasoning_delta(delta),
                )
                yield chunk
            if require_completion:
                raise RuntimeError("Research stream ended before [DONE]")
        finally:
            await stream_cm.__aexit__(None, None, None)

    async def get_agent_session(self, session_id: str) -> dict[str, Any]:
        """Get an existing agent session's state via OpenClaw protocol."""
        resp = await self.client.get(f"/openclaw/agent/sessions/{session_id}")
        resp.raise_for_status()
        return resp.json()

    async def list_agent_sessions(self) -> list[dict[str, Any]]:
        """List all active agent sessions."""
        resp = await self.client.get("/openclaw/agent/sessions")
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else data.get("sessions", [])

    async def poll_agent_session(
        self, session_id: str, timeout: float = 30.0, interval: float = 1.0
    ) -> dict[str, Any]:
        """Poll an agent session until it reaches a terminal state.

        Args:
            session_id: The session to poll.
            timeout: Maximum seconds to wait.
            interval: Seconds between polls.

        Returns:
            Final session state dict.
        """
        import asyncio

        terminal_states = {"completed", "failed", "cancelled"}
        elapsed = 0.0

        while elapsed < timeout:
            session = await self.get_agent_session(session_id)
            status = session.get("status", "")
            if status in terminal_states:
                return session
            await asyncio.sleep(interval)
            elapsed += interval

        logger.warning("Session %s polling timed out after %.1fs", session_id, timeout)
        return await self.get_agent_session(session_id)

    async def mcp_list_tools(self, server_name: str = "") -> list[MCPTool]:
        """List available tools from an MCP server via fusion-mlx.

        Args:
            server_name: Optional MCP server name. If empty, lists from all.
        """
        path = "/mcp/tools"
        params = {}
        if server_name:
            params["server"] = server_name

        resp = await self.client.get(path, params=params)
        resp.raise_for_status()
        data = resp.json()

        tools = []
        tool_list = data if isinstance(data, list) else data.get("tools", [])
        for t in tool_list:
            tools.append(
                MCPTool(
                    name=t.get("name", ""),
                    description=t.get("description", ""),
                    input_schema=t.get("input_schema", t.get("parameters", {})),
                )
            )
        return tools

    async def mcp_call_tool(
        self, tool_name: str, arguments: dict[str, Any], server_name: str = ""
    ) -> dict[str, Any]:
        """Call an MCP tool through fusion-mlx.

        Args:
            tool_name: The tool to invoke.
            arguments: Tool input arguments.
            server_name: Optional MCP server name.
        """
        payload = {
            "tool_name": tool_name,
            "arguments": arguments,
        }
        if server_name:
            payload["server"] = server_name

        resp = await self.client.post("/mcp/tools/call", json=payload)
        resp.raise_for_status()
        return resp.json()

    async def embeddings(
        self,
        model: str,
        input: str | list[str],
        **kwargs,
    ) -> list[list[float]]:
        """Call fusion-mlx's /v1/embeddings endpoint.

        Args:
            model: Embedding model name.
            input: Text or list of texts to embed.
            **kwargs: Additional parameters.

        Returns:
            List of embedding vectors.
        """
        payload = {"model": model, "input": input}
        payload.update(kwargs)

        resp = await self.client.post("/embeddings", json=payload)
        resp.raise_for_status()
        data = resp.json()

        embeddings = []
        for item in data.get("data", []):
            embeddings.append(item.get("embedding", []))
        return embeddings

    async def mcp_list_resources(self, server_name: str = "") -> list[MCPResource]:
        """List available resources from an MCP server via fusion-mlx."""
        path = "/mcp/resources"
        params = {}
        if server_name:
            params["server"] = server_name

        resp = await self.client.get(path, params=params)
        resp.raise_for_status()
        data = resp.json()

        resources = []
        res_list = data if isinstance(data, list) else data.get("resources", [])
        for r in res_list:
            resources.append(
                MCPResource(
                    uri=r.get("uri", ""),
                    name=r.get("name", ""),
                    description=r.get("description", ""),
                    mime_type=r.get("mime_type", ""),
                )
            )
        return resources

    async def mcp_read_resource(self, uri: str, server_name: str = "") -> dict[str, Any]:
        """Read an MCP resource through fusion-mlx.

        Args:
            uri: The resource URI to read.
            server_name: Optional MCP server name.
        """
        payload = {"uri": uri}
        if server_name:
            payload["server"] = server_name

        resp = await self.client.post("/mcp/resources/read", json=payload)
        resp.raise_for_status()
        return resp.json()
