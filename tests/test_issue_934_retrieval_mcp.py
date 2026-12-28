import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from agent_runtime.role_adapters import McpRetrievalSearch, RoleValidationError


class _FakeTransport:
    def __init__(self, payload=None):
        self.payload = payload or {}
        self.calls = []

    async def call_tool(self, name, arguments):
        self.calls.append({"name": name, "arguments": arguments})
        body = json.dumps(self.payload, ensure_ascii=False)
        return {"content": [{"type": "text", "text": body}]}


def _hits_payload():
    return {
        "query": "q",
        "mode": "public",
        "effective_mode": "public",
        "degraded_mode": "",
        "hits": [
            {
                "title": "Paper A",
                "url": "https://arxiv.org/abs/2401.00001",
                "snippet": "snippet a",
                "authors": "X Y",
                "year": 2024,
                "venue": "arXiv",
                "arxiv_id": "2401.00001",
                "source_tier": "public",
            },
            {
                "title": "Doc B",
                "url": "https://internal/doc-b",
                "snippet": "snippet b",
                "source_tier": "private",
            },
        ],
        "count": 2,
    }


@pytest.mark.asyncio
async def test_jsonrpc_envelope_is_unwrapped_and_error_surfaced():
    # The real transports return the full JSON-RPC envelope
    # {"jsonrpc", "id", "result": {"content": [...]}}; a server-side error
    # comes back as {"error": {...}}. The search adapter must unwrap the
    # former and surface the latter (cn production E2E: every call 422ed as
    # "response is invalid" because the envelope was never unwrapped).
    payload = _hits_payload()
    envelope_transport = _FakeTransport(payload)
    orig_call_tool = envelope_transport.call_tool

    async def wrapped(name, arguments):
        resp = await orig_call_tool(name, arguments)
        return {"jsonrpc": "2.0", "id": 1, "result": resp}

    envelope_transport.call_tool = wrapped
    search = McpRetrievalSearch(envelope_transport)
    hits = await search.search_web("q", max_results=2)
    assert len(hits) == 2
    assert hits[0].title == "Paper A"

    err_transport = _FakeTransport(payload)

    async def errored(name, arguments):
        return {"jsonrpc": "2.0", "id": 1, "error": {"code": -32002, "message": "Server not initialized"}}

    err_transport.call_tool = errored
    search_err = McpRetrievalSearch(err_transport)
    with pytest.raises(RoleValidationError) as exc_info:
        await search_err.search_web("q")
    assert "Server not initialized" in str(exc_info.value)


@pytest.mark.asyncio
async def test_http_transport_performs_initialize_handshake_before_tools_call():
    # Cowork's HTTP channel gates tools/* behind a completed initialize
    # handshake and answers bare tools/call with -32002. The transport must
    # run initialize + initialized once before the first RPC.
    from tools.mcp_tool import HTTPMCPTransport

    seen_methods: list[str] = []

    class _RecordingPost:
        async def __call__(self, payload):
            seen_methods.append(payload["method"])
            return {}

    transport = HTTPMCPTransport("http://127.0.0.1:9/mcp")
    transport._post = _RecordingPost()
    await transport._rpc("tools/call", {"name": "fusion_retrieval_search", "arguments": {"query": "q"}})
    assert seen_methods[0] == "initialize"
    assert seen_methods[1] == "initialized"
    assert seen_methods[-1] == "tools/call"
    await transport._rpc("tools/list")
    assert seen_methods.count("initialize") == 1


@pytest.mark.asyncio
async def test_search_academic_calls_fusion_retrieval_search_public():
    transport = _FakeTransport(_hits_payload())
    search = McpRetrievalSearch(transport)
    hits = await search.search_academic("attention kernels", max_results=5)
    assert len(hits) == 2
    assert hits[0].title == "Paper A"
    assert hits[0].url == "https://arxiv.org/abs/2401.00001"
    assert hits[1].title == "Doc B"
    call = transport.calls[0]
    assert call["name"] == "fusion_retrieval_search"
    assert call["arguments"]["query"] == "attention kernels"
    assert call["arguments"]["mode"] == "public"
    assert call["arguments"]["source_kind"] == "academic"
    assert "tenant_id" not in call["arguments"]
    assert "attachments" not in call["arguments"]
    assert search.last_degraded_mode == ""


@pytest.mark.asyncio
async def test_private_scope_passes_tenant_and_attachments():
    transport = _FakeTransport(_hits_payload())
    search = McpRetrievalSearch(
        transport, mode="private", tenant_id="t-1", attachments=["attach text one"]
    )
    hits = await search.search_web("internal spec", max_results=3)
    assert len(hits) == 2
    call = transport.calls[0]
    assert call["arguments"]["mode"] == "private"
    assert call["arguments"]["tenant_id"] == "t-1"
    assert call["arguments"]["attachments"] == ["attach text one"]
    assert call["arguments"]["source_kind"] == "web"
    assert "attach text one" not in call["arguments"]["query"]


@pytest.mark.asyncio
async def test_offline_degraded_mode_is_surfaced():
    payload = _hits_payload()
    payload["degraded_mode"] = "offline"
    payload["hits"] = [payload["hits"][1]]
    transport = _FakeTransport(payload)
    search = McpRetrievalSearch(transport, mode="private", tenant_id="t-1")
    hits = await search.search_academic("internal only")
    assert len(hits) == 1
    assert search.last_degraded_mode == "offline"


@pytest.mark.asyncio
async def test_transport_error_raises_search_transport_error():
    class _BrokenTransport:
        async def call_tool(self, name, arguments):
            raise RuntimeError("connection refused")

    search = McpRetrievalSearch(_BrokenTransport())
    with pytest.raises(Exception) as exc_info:
        await search.search_academic("q")
    assert getattr(exc_info.value, "code", "") == "SEARCH_TRANSPORT_ERROR"


def test_build_research_search_default_arxiv(monkeypatch, tmp_path):
    from agent_runtime.role_adapters import ArxivSearchTool
    from agent_runtime.role_http import _build_research_search

    monkeypatch.delenv("FUSION_RETRIEVAL_MCP_URL", raising=False)
    assert isinstance(_build_research_search({}), ArxivSearchTool)


def test_build_research_search_env_selects_mcp(monkeypatch):
    from agent_runtime.role_adapters import McpRetrievalSearch
    from agent_runtime.role_http import _build_research_search

    monkeypatch.setenv("FUSION_RETRIEVAL_MCP_URL", "http://127.0.0.1:11438/mcp")
    search = _build_research_search(
        {"tenant_id": "t-9", "attachments": ["a" * 9000, "", "ok"]}
    )
    assert isinstance(search, McpRetrievalSearch)
    assert search._mode == "private"
    assert search._tenant_id == "t-9"
    assert search._attachments == ["a" * 8000, "ok"]


def test_build_research_search_passes_mcp_bearer_token(monkeypatch):
    # issue #935: cowork MCP auth (config mcp.auth_token) — the transport must
    # carry the Bearer token from FUSION_RETRIEVAL_MCP_TOKEN.
    from agent_runtime.role_http import _build_research_search

    monkeypatch.setenv("FUSION_RETRIEVAL_MCP_URL", "http://127.0.0.1:11438/mcp")
    monkeypatch.setenv("FUSION_RETRIEVAL_MCP_TOKEN", "tok-935")
    search = _build_research_search({})
    assert search._transport._headers == {"Authorization": "Bearer tok-935"}


def test_arxiv_search_tool_bypasses_ambient_proxy():
    from agent_runtime.role_adapters import ArxivSearchTool

    tool = ArxivSearchTool()
    assert tool._client.trust_env is False


def test_offline_degradation_annotates_dossier():
    from agent_runtime.role_adapters import McpRetrievalSearch
    from agent_runtime.role_http import _annotate_offline_degradation

    class _StaticTransport:
        async def call_tool(self, name, arguments):
            body = json.dumps(
                {
                    "query": arguments["query"],
                    "mode": arguments["mode"],
                    "effective_mode": "private",
                    "degraded_mode": "offline",
                    "hits": [
                        {
                            "title": "Private doc",
                            "url": "https://internal/x",
                            "snippet": "s",
                            "source_tier": "private",
                        }
                    ],
                    "count": 1,
                }
            )
            return {"content": [{"type": "text", "text": body}]}

    search = McpRetrievalSearch(_StaticTransport(), mode="private", tenant_id="t")
    dossier: dict = {"topic": "t", "sections": [], "citations": []}

    async def _run():
        return await search.search_academic("internal knowledge")

    import asyncio as _asyncio

    hits = _asyncio.run(_run())
    assert len(hits) == 1
    assert search.last_degraded_mode == "offline"

    _annotate_offline_degradation(dossier, search)
    assert dossier["degraded"] is True
    assert dossier["degraded_mode"] == "offline"

    clean: dict = {"topic": "t"}
    online_search = McpRetrievalSearch(_StaticTransport())
    _annotate_offline_degradation(clean, online_search)
    assert "degraded" not in clean
