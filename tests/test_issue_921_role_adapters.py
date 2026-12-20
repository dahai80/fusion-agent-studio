import json

import httpx
import pytest

from agent_runtime.llm_gateway import GatewayResponse
from agent_runtime.role_adapters import (
    ArxivSearchTool,
    GatewayStructuredClient,
    RoleValidationError,
)


class RecordingGateway:
    def __init__(self, content='{"ok": true}', usage=None):
        self.content = content
        self.usage = usage or {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12}
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        return GatewayResponse(content=self.content, usage=self.usage)


@pytest.mark.asyncio
async def test_gateway_generate_json_sends_schema_and_counts_usage():
    gateway = RecordingGateway()
    client = GatewayStructuredClient(gateway, model="role-model")
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}

    result, tokens = await client.generate_json(
        system_prompt="system contract",
        user_prompt="user evidence",
        json_schema=schema,
        temperature=0.2,
    )

    assert result == {"ok": True}
    assert tokens == 12
    call = gateway.calls[0]
    assert call["model"] == "role-model"
    assert call["temperature"] == 0.2
    assert "response_format" not in call
    assert call["messages"][0] == {"role": "system", "content": "system contract"}
    user_content = call["messages"][1]["content"]
    assert user_content.startswith("user evidence")
    assert json.dumps(schema, ensure_ascii=False) in user_content


@pytest.mark.asyncio
async def test_gateway_generate_structured_embeds_png_and_sums_partial_usage():
    gateway = RecordingGateway(
        content='{"slide_id": "s1"}',
        usage={"prompt_tokens": 11, "completion_tokens": 13},
    )
    client = GatewayStructuredClient(gateway)
    png_b64 = "iVBORw0KGgoAAAANSUhEUg=="

    result, tokens = await client.generate_structured(
        system_prompt="vision contract",
        user_text="inspect slide",
        image_b64=png_b64,
        json_schema={"type": "object"},
    )

    assert result == {"slide_id": "s1"}
    assert tokens == 24
    content = gateway.calls[0]["messages"][1]["content"]
    assert content[0] == {"type": "text", "text": "inspect slide"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"] == f"data:image/png;base64,{png_b64}"
    assert gateway.calls[0]["seed"] == 42


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["not-json", "[]", "null"])
async def test_gateway_rejects_malformed_or_non_object_json(content):
    client = GatewayStructuredClient(RecordingGateway(content=content))

    with pytest.raises(RoleValidationError) as exc_info:
        await client.generate_json(
            system_prompt="system",
            user_prompt="user",
            json_schema={"type": "object"},
        )

    assert exc_info.value.code == "MODEL_OUTPUT_INVALID"
    assert exc_info.value.to_dict()["message"]


ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>https://arxiv.org/abs/2401.12345v2</id>
    <updated>2024-02-01T00:00:00Z</updated>
    <published>2024-01-20T00:00:00Z</published>
    <title>Grounded Agent Research</title>
    <summary>Measured agents improve evidence grounding.</summary>
    <author><name>Ada Example</name></author>
    <author><name>Lin Example</name></author>
    <arxiv:journal_ref>TestConf 2024</arxiv:journal_ref>
  </entry>
</feed>
"""


class RecordingHttpClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    async def get(self, url, *, params):
        self.calls.append({"url": url, "params": params})
        if self.error:
            raise self.error
        return self.response


@pytest.mark.asyncio
async def test_arxiv_search_bounds_query_and_parses_canonical_hits():
    request = httpx.Request("GET", "https://export.arxiv.org/api/query")
    response = httpx.Response(200, text=ATOM, request=request)
    http = RecordingHttpClient(response=response)
    search = ArxivSearchTool(client=http)

    hits = await search.search_academic("grounded agents", max_results=99)

    assert len(hits) == 1
    assert hits[0].arxiv_id == "2401.12345"
    assert hits[0].title == "Grounded Agent Research"
    assert hits[0].authors == "Ada Example, Lin Example"
    assert hits[0].year == 2024
    assert hits[0].venue == "TestConf 2024"
    assert hits[0].url == "https://arxiv.org/abs/2401.12345v2"
    assert http.calls[0]["params"]["max_results"] == 10
    assert http.calls[0]["params"]["start"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        "<think>reasoning here</think>{\"ok\": true}",
        "<think>reasoning</think>```json\n{\"ok\": true}\n```",
        "{\"ok\": true}",
    ],
)
async def test_gateway_parses_json_inside_thinking_blocks(content):
    client = GatewayStructuredClient(RecordingGateway(content=content))

    result, total = await client.generate_json(
        system_prompt="system",
        user_prompt="user",
        json_schema={"type": "object"},
    )

    assert result == {"ok": True}
    assert total > 0


@pytest.mark.asyncio
async def test_arxiv_http_entry_ids_normalized_to_canonical_https():
    # arXiv's Atom feed serves <id>http://arxiv.org/abs/...</id> for many
    # entries; the parser must normalize the scheme, not drop the hit.
    feed = ATOM.replace("https://arxiv.org/abs/2401.12345v2", "http://arxiv.org/abs/2401.12345v2")
    request = httpx.Request("GET", "https://export.arxiv.org/api/query")
    response = httpx.Response(200, text=feed, request=request)
    http = RecordingHttpClient(response=response)
    search = ArxivSearchTool(client=http)

    hits = await search.search_academic("grounded agents", max_results=5)

    assert len(hits) == 1
    assert hits[0].url == "https://arxiv.org/abs/2401.12345v2"
    assert hits[0].arxiv_id == "2401.12345"


@pytest.mark.asyncio
async def test_arxiv_web_search_uses_same_verified_source_transport():
    request = httpx.Request("GET", "https://export.arxiv.org/api/query")
    http = RecordingHttpClient(response=httpx.Response(200, text=ATOM, request=request))
    search = ArxivSearchTool(client=http)

    hits = await search.search_web("agent risks", max_results=1)

    assert len(hits) == 1
    assert http.calls[0]["params"]["max_results"] == 1


@pytest.mark.asyncio
async def test_arxiv_transport_failure_is_explicit():
    search = ArxivSearchTool(client=RecordingHttpClient(error=httpx.ConnectError("offline")))

    with pytest.raises(RoleValidationError) as exc_info:
        await search.search_academic("agents")

    assert exc_info.value.code == "SEARCH_TRANSPORT_ERROR"


class _SchemaSensitiveGateway:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def chat(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        if "response_format" in kwargs:
            return GatewayResponse(
                content="",
                usage={"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10},
            )
        return GatewayResponse(
            content='{"ok": true}',
            usage={"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
        )


@pytest.mark.asyncio
async def test_gateway_retries_without_response_format_when_constrained_output_empty():
    # Upstream fusion-mlx#2004: grammar-constrained decoding can return zero
    # tokens or hang on complex schemas. The client must never send
    # response_format and must inject the schema into the prompt instead.
    gateway = _SchemaSensitiveGateway()
    client = GatewayStructuredClient(gateway, model="role-model")

    result, tokens = await client.generate_json(
        system_prompt="system",
        user_prompt="user",
        json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
    )

    assert result == {"ok": True}
    assert tokens == 30
    assert len(gateway.calls) == 1
    assert "response_format" not in gateway.calls[0]
    assert json.dumps({"type": "object", "properties": {"ok": {"type": "boolean"}}}, ensure_ascii=False) in gateway.calls[0]["messages"][1]["content"]


@pytest.mark.asyncio
async def test_gateway_retry_exhaustion_raises_model_output_invalid():
    gateway = RecordingGateway(content="not json at all")
    client = GatewayStructuredClient(gateway)

    with pytest.raises(RoleValidationError) as exc_info:
        await client.generate_json(
            system_prompt="system",
            user_prompt="user",
            json_schema={"type": "object"},
        )

    assert exc_info.value.code == "MODEL_OUTPUT_INVALID"
    assert len(gateway.calls) == 2


@pytest.mark.asyncio
async def test_gateway_maps_unsupported_modality_transport_error():
    class ModalityErrorGateway:
        async def chat(self, messages, **kwargs):
            return GatewayResponse(
                content="",
                usage={"error": "Model 'text-only' does not support image, video, or audio inputs."},
                finish_reason="error",
            )

    client = GatewayStructuredClient(ModalityErrorGateway())

    with pytest.raises(RoleValidationError) as exc_info:
        await client.generate_structured(
            system_prompt="vision contract",
            user_text="inspect slide",
            image_b64="iVBORw0KGgoAAAANSUhEUg==",
            json_schema={"type": "object"},
        )

    assert exc_info.value.code == "MODEL_UNSUPPORTED_MODALITY"
