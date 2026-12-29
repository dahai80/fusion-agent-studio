# Issue #992: a fully-stalled upstream consumed the whole non-streaming
# deadline, so the built-in retry ladder started exactly when the caller's
# outer wait expired — the retry could never succeed. A first-byte stall
# budget (FUSION_LLM_FIRST_BYTE_S, opt-in) fails the stalled attempt early
# so the retry lands inside the outer wait.
from __future__ import annotations

import time

import httpx
import pytest

from server.fusion_mlx_client import FusionMLXClient


@pytest.fixture(autouse=True)
def _fast_backoff(monkeypatch):
    monkeypatch.setenv("FUSION_LLM_RETRY_BACKOFF", "0")


def _ok_body():
    return {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }


def _client(handler) -> FusionMLXClient:
    c = FusionMLXClient(base_url="http://test:11432/v1", api_key="k")
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=c.base_url)
    return c


class TestStallBudgetConfig:
    def test_disabled_by_default_keeps_total_deadline(self, monkeypatch):
        monkeypatch.delenv("FUSION_LLM_FIRST_BYTE_S", raising=False)
        c = FusionMLXClient(timeout=900.0)
        assert c._request_timeout() == 900.0

    def test_env_enables_read_stall_budget(self, monkeypatch):
        monkeypatch.setenv("FUSION_LLM_FIRST_BYTE_S", "42")
        c = FusionMLXClient(timeout=900.0)
        t = c._request_timeout()
        assert isinstance(t, httpx.Timeout)
        assert t.read == 42.0
        assert t.write == 900.0
        assert t.pool == 900.0
        assert t.connect == 900.0

    def test_invalid_env_falls_back_to_disabled(self, monkeypatch):
        monkeypatch.setenv("FUSION_LLM_FIRST_BYTE_S", "not-a-number")
        c = FusionMLXClient(timeout=900.0)
        assert c._request_timeout() == 900.0


class TestStallRetryInsideOuterWait:
    async def test_stalled_first_attempt_retries_and_recovers(self, monkeypatch):
        monkeypatch.setenv("FUSION_LLM_FIRST_BYTE_S", "0.05")
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                # Simulate the gateway holding the connection with no bytes:
                # the real transport raises ReadTimeout from the per-read
                # stall budget instead of waiting out the whole deadline.
                raise httpx.ReadTimeout("stalled upstream", request=request)
            return httpx.Response(200, json=_ok_body())

        c = _client(handler)
        start = time.monotonic()
        resp = await c.chat(model="m", messages=[{"role": "user", "content": "hi"}])
        elapsed = time.monotonic() - start
        assert resp.content == "ok"
        assert calls["n"] == 2
        assert elapsed < 10.0

    async def test_stream_share_stall_budget(self, monkeypatch):
        monkeypatch.setenv("FUSION_LLM_FIRST_BYTE_S", "7")
        c = FusionMLXClient(timeout=900.0)
        t = c._request_timeout()
        assert t.read == 7.0
