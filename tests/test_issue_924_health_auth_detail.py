# Issue #924: with a gateway path and a missing/invalid gateway client key,
# /models returns 401 and health collapsed that into the same "degraded" as
# an unreachable server. Health must distinguish auth rejection and point the
# operator at the gateway client key remediation.
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

import agent_runtime.api_server as api_mod
from agent_runtime.daemon_server import DaemonServer


class _FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


class _FakeAsyncClient:
    def __init__(self, status_code, **kwargs):
        self._status = status_code

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None):
        return _FakeResponse(self._status)


@pytest.fixture
def daemon(tmp_path):
    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"),
        store_path=str(tmp_path / "store.db"),
    )


@pytest.mark.asyncio
async def test_health_detail_401_reports_auth_rejected(daemon, monkeypatch):
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeAsyncClient(401))

    ok, reason = await daemon._check_mlx_health_detail()

    assert ok is False
    assert reason == "auth_rejected"


@pytest.mark.asyncio
async def test_health_detail_200_ok(daemon, monkeypatch):
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeAsyncClient(200))

    ok, reason = await daemon._check_mlx_health_detail()

    assert ok is True
    assert reason == "ok"


@pytest.mark.asyncio
async def test_health_detail_unreachable(daemon, monkeypatch):
    class _Down:
        async def __aenter__(self):
            raise httpx.ConnectError("refused")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _Down())

    ok, reason = await daemon._check_mlx_health_detail()

    assert ok is False
    assert reason == "unreachable"


def test_health_route_degraded_carries_auth_hint(monkeypatch):
    class _StubDaemon:
        async def _check_mlx_health_detail(self):
            return False, "auth_rejected"

    monkeypatch.setattr(api_mod, "_daemon", _StubDaemon())
    client = TestClient(api_mod.app)

    resp = client.get("/health")

    body = resp.json()
    assert body["status"] == "degraded"
    assert body["mlx_reachable"] is False
    assert body["detail"] == "auth_rejected"
    assert "FUSION_GATEWAY_API_KEY" in body["remediation"]


def test_health_route_ok_has_no_remediation(monkeypatch):
    class _StubDaemon:
        async def _check_mlx_health_detail(self):
            return True, "ok"

    monkeypatch.setattr(api_mod, "_daemon", _StubDaemon())
    client = TestClient(api_mod.app)

    body = client.get("/health").json()

    assert body["status"] == "ok"
    assert "remediation" not in body
