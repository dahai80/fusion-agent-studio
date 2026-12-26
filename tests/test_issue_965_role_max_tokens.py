from __future__ import annotations

import pytest

from agent_runtime.role_adapters import GatewayStructuredClient, RoleValidationError
from tests.test_issue_921_schema_retry import _FakeGateway, _FakeResponse, _schema


def _client(gateway: _FakeGateway) -> GatewayStructuredClient:
    return GatewayStructuredClient(gateway)


async def test_finish_reason_length_raises_truncated_without_resample(monkeypatch):
    monkeypatch.delenv("FUSION_AGENT_STUDIO_ROLE_MAX_TOKENS", raising=False)
    gateway = _FakeGateway(
        [
            _FakeResponse(
                content='{"topic": "t", "sections": [{"section_id": "s1", "fa',
                finish_reason="length",
            )
        ]
    )
    with pytest.raises(RoleValidationError) as exc_info:
        await _client(gateway).generate_json(
            system_prompt="sys",
            user_prompt="plan",
            json_schema=_schema(),
            temperature=0.2,
        )
    assert exc_info.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert len(gateway.calls) == 1


async def test_resample_finish_reason_length_raises_truncated(monkeypatch):
    monkeypatch.delenv("FUSION_AGENT_STUDIO_ROLE_MAX_TOKENS", raising=False)
    gateway = _FakeGateway(
        [
            _FakeResponse(content="not json at all", finish_reason="stop"),
            _FakeResponse(content='{"topic": "t", "sec', finish_reason="length"),
        ]
    )
    with pytest.raises(RoleValidationError) as exc_info:
        await _client(gateway).generate_json(
            system_prompt="sys",
            user_prompt="plan",
            json_schema=_schema(),
            temperature=0.2,
        )
    assert exc_info.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert len(gateway.calls) == 2


async def test_env_knob_overrides_max_tokens(monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_ROLE_MAX_TOKENS", "16384")
    gateway = _FakeGateway(
        [
            _FakeResponse(
                content='{"topic": "t", "sections": []}',
                finish_reason="stop",
                usage={"total_tokens": 10},
            )
        ]
    )
    result, tokens = await _client(gateway).generate_json(
        system_prompt="sys",
        user_prompt="plan",
        json_schema=_schema(),
        temperature=0.2,
    )
    assert result == {"topic": "t", "sections": []}
    assert gateway.calls[0][1]["max_tokens"] == 16384
    assert tokens == 10


async def test_env_knob_default_4096(monkeypatch):
    monkeypatch.delenv("FUSION_AGENT_STUDIO_ROLE_MAX_TOKENS", raising=False)
    gateway = _FakeGateway(
        [
            _FakeResponse(
                content='{"topic": "t", "sections": []}',
                finish_reason="stop",
                usage={"total_tokens": 1},
            )
        ]
    )
    await _client(gateway).generate_json(
        system_prompt="sys",
        user_prompt="plan",
        json_schema=_schema(),
        temperature=0.2,
    )
    assert gateway.calls[0][1]["max_tokens"] == 4096


async def test_env_knob_invalid_value_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_ROLE_MAX_TOKENS", "not-a-number")
    gateway = _FakeGateway(
        [
            _FakeResponse(
                content='{"topic": "t", "sections": []}',
                finish_reason="stop",
                usage={"total_tokens": 1},
            )
        ]
    )
    await _client(gateway).generate_json(
        system_prompt="sys",
        user_prompt="plan",
        json_schema=_schema(),
        temperature=0.2,
    )
    assert gateway.calls[0][1]["max_tokens"] == 4096
