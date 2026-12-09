"""Issue #884: eval.listDatasets 500 on the /v1/rpc bridge.

Root cause: _handle_eval_list was the only sync RPC handler; both transports
await handler(params) unconditionally, so the web bridge raised
"object dict can't be used in 'await' expression" -> bare HTTP 500 and the
evals page rendered empty.

Contract after the fix:
- eval.listDatasets (real dispatcher) returns {"datasets": [...]} with 200.
- A sync handler on the bridge still works (api_server._rpc tolerates
  non-awaitable returns).
- An unexpected handler exception returns a structured error envelope with
  a server-side traceback log, not a bare 500 text body.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from tests.test_issue_330_rpc_bridge import STATIC_KEY, _client


class _SyncStubDaemon:
    def _get_handler(self, method):
        if method == "eval.listDatasets":
            return self._handle_list_sync
        return None

    def _handle_list_sync(self, params):
        return {"datasets": [], "via": "sync"}


class _ExplodingStubDaemon:
    def _get_handler(self, method):
        return self._handle_boom

    def _handle_boom(self, params):
        raise RuntimeError("handler exploded-884")


@pytest.fixture
def sync_daemon(monkeypatch, tmp_path):
    from agent_runtime import api_server

    monkeypatch.setenv("FUSION_AGENT_STUDIO_API_KEY", STATIC_KEY)
    fake_home = tmp_path / "home" / ".fusion-agent-studio"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(fake_home))
    daemon = _SyncStubDaemon()
    api_server.set_daemon(daemon)
    yield daemon
    api_server.set_daemon(None)


@pytest.fixture
def exploding_daemon(monkeypatch, tmp_path):
    from agent_runtime import api_server

    monkeypatch.setenv("FUSION_AGENT_STUDIO_API_KEY", STATIC_KEY)
    fake_home = tmp_path / "home" / ".fusion-agent-studio"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(fake_home))
    daemon = _ExplodingStubDaemon()
    api_server.set_daemon(daemon)
    yield daemon
    api_server.set_daemon(None)


class TestIssue884:
    def test_sync_handler_still_dispatches(self, sync_daemon):
        resp = _client().post(
            "/v1/rpc",
            json={"method": "eval.listDatasets", "params": {}},
            headers={"x-api-key": STATIC_KEY},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["datasets"] == []
        assert body["via"] == "sync"

    def test_real_eval_dispatcher_async_contract(self, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient

        from agent_runtime import api_server
        from agent_runtime.dispatchers.eval import EvalDispatcher

        monkeypatch.setenv("FUSION_AGENT_STUDIO_API_KEY", STATIC_KEY)
        fake_home = tmp_path / "home" / ".fusion-agent-studio"
        fake_home.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(fake_home))

        class _BareDaemon:
            pass

        daemon = _BareDaemon()
        api_server.set_daemon(daemon)
        try:
            dispatcher = EvalDispatcher(daemon)
            monkeypatch.setattr("agent_runtime.eval_runner.evals_dir", lambda: tmp_path)
            handler = dispatcher.get_handlers()["eval.listDatasets"]
            result = asyncio.run(handler({}))
            assert result == {"datasets": []}

            daemon._get_handler = lambda method: dispatcher.get_handlers().get(method)
            client = TestClient(api_server.app)
            resp = client.post(
                "/v1/rpc",
                json={"method": "eval.listDatasets", "params": {}},
                headers={"x-api-key": STATIC_KEY},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json() == {"datasets": []}
        finally:
            api_server.set_daemon(None)

    def test_handler_exception_returns_error_envelope(self, exploding_daemon, caplog):
        with caplog.at_level(logging.ERROR, logger="agent_runtime.rpc_bridge"):
            resp = _client().post(
                "/v1/rpc",
                json={"method": "eval.listDatasets", "params": {}},
                headers={"x-api-key": STATIC_KEY},
            )
        assert resp.status_code == 500
        body = resp.json()
        # structured envelope, not the bare "Internal Server Error" text
        assert "exploded-884" in str(body), body
        assert "handler exploded-884" in caplog.text
