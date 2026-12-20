from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from agent_runtime.role_adapters import (
    GatewayStructuredClient,
    RoleValidationError,
    _with_schema_reminder,
)


@dataclass
class _FakeResponse:
    content: str
    finish_reason: str = "stop"
    usage: dict[str, int] | None = None


class _FakeGateway:
    def __init__(self, responses: list[_FakeResponse]):
        self._responses = list(responses)
        self.calls: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> _FakeResponse:
        self.calls.append((list(messages), dict(kwargs)))
        return self._responses.pop(0)


def _schema() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["topic", "sections"],
        "properties": {
            "topic": {"type": "string"},
            "sections": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["section_id", "facet", "title"],
                    "properties": {
                        "section_id": {"type": "string"},
                        "facet": {"type": "string", "enum": ["papers", "risks"]},
                        "title": {"type": "string"},
                    },
                },
            },
        },
    }


def test_schema_reminder_appends_required_keys_to_user_message():
    schema = _schema()
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "original"},
    ]
    new = _with_schema_reminder(messages, schema)
    assert new[0] == {"role": "system", "content": "sys"}
    user = new[1]
    assert user["role"] == "user"
    assert user["content"].startswith("original")
    assert "topic" in user["content"]
    assert "sections" in user["content"]
    assert json.dumps(schema, ensure_ascii=False) in user["content"]


def test_schema_reminder_handles_multimodal_user_content():
    schema = _schema()
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
    ]
    new = _with_schema_reminder(messages, schema)
    assert new[1]["content"] == [{"type": "text", "text": "hi"}]
    assert new[2]["role"] == "user"
    assert "topic" in new[2]["content"]


def test_schema_injected_without_response_format():
    schema = _schema()
    gateway = _FakeGateway(
        [_FakeResponse(content=json.dumps({"topic": "t", "sections": []}))]
    )
    client = GatewayStructuredClient(gateway, model="m")

    async def _run():
        return await client.generate_json(
            system_prompt="sys",
            user_prompt="prompt",
            json_schema=schema,
        )

    result, _tokens = asyncio.run(_run())
    assert result == {"topic": "t", "sections": []}
    assert len(gateway.calls) == 1
    messages, kwargs = gateway.calls[0]
    assert "response_format" not in kwargs
    assert "prompt" in messages[1]["content"]
    assert json.dumps(schema, ensure_ascii=False) in messages[1]["content"]


def test_invalid_first_call_resamples_without_grammar():
    schema = _schema()
    gateway = _FakeGateway(
        [
            _FakeResponse(content="not json at all"),
            _FakeResponse(content=json.dumps({"topic": "t", "sections": []})),
        ]
    )
    client = GatewayStructuredClient(gateway, model="m")

    async def _run():
        return await client.generate_json(
            system_prompt="sys",
            user_prompt="prompt",
            json_schema=schema,
        )

    result, _tokens = asyncio.run(_run())
    assert result == {"topic": "t", "sections": []}
    assert len(gateway.calls) == 2
    for _messages, kwargs in gateway.calls:
        assert "response_format" not in kwargs
    first_messages, _ = gateway.calls[0]
    second_messages, _ = gateway.calls[1]
    assert json.dumps(schema, ensure_ascii=False) in first_messages[1]["content"]
    assert json.dumps(schema, ensure_ascii=False) in second_messages[1]["content"]


def test_invalid_after_resample_raises():
    schema = _schema()
    gateway = _FakeGateway(
        [
            _FakeResponse(content="garbage one"),
            _FakeResponse(content="garbage two"),
        ]
    )
    client = GatewayStructuredClient(gateway, model="m")

    async def _run():
        return await client.generate_json(
            system_prompt="sys",
            user_prompt="prompt",
            json_schema=schema,
        )

    try:
        asyncio.run(_run())
        raise AssertionError("expected RoleValidationError")
    except RoleValidationError as exc:
        assert exc.code == "MODEL_OUTPUT_INVALID"
    assert len(gateway.calls) == 2
