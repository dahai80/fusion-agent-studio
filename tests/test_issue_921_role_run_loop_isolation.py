import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from starlette.testclient import TestClient

import agent_runtime.api_server as api_mod
import agent_runtime.role_http as role_http
from agent_runtime.apikey_manager import ApiKeyManager
from agent_runtime.llm_gateway import LLMGateway
from agent_runtime.paths import studio_home
from agent_runtime.role_adapters import GatewayStructuredClient
from agent_runtime.task_store import TaskStore
from server.fusion_mlx_client import FusionMLXClient


class _FakeDaemon:
    def __init__(self, store, gateway):
        self._store = store
        self._gateway = gateway

    def _get_task_store(self):
        return self._store


def _start_upstream():
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps(
                {
                    "id": "chatcmpl-test",
                    "object": "chat.completion",
                    "model": "m",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": json.dumps({"ok": True})},
                        }
                    ],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return None

    # ThreadingHTTPServer: HTTP/1.1 keep-alive connections must not block
    # the accept loop, or shutdown() waits forever under full-suite timing.
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}/v1"


@pytest.fixture()
def wired_app(tmp_path, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    upstream, base_url = _start_upstream()
    secret = ApiKeyManager(studio_home() / "apikeys").create("role-loop-tests")["key_secret"]
    store = TaskStore(db_path=tmp_path / "tasks.db")
    gateway = LLMGateway(default_model="test-model")
    client = FusionMLXClient(base_url=base_url, api_key="k")
    gateway.set_default_client(client)
    daemon = _FakeDaemon(store, gateway)
    role_http._ROLE_RUNNERS["editor"] = _editor_runner
    prev_daemon = api_mod._daemon
    api_mod.set_daemon(daemon)
    yield api_mod.app, secret, store
    api_mod.set_daemon(prev_daemon)
    role_http._ROLE_RUNNERS.pop("editor", None)
    upstream.shutdown()


async def _editor_runner(gateway, payload):
    result, total = await GatewayStructuredClient(
        gateway, getattr(gateway, "_default_model", "")
    ).generate_json(
        system_prompt="s",
        user_prompt="u",
        json_schema={"type": "object"},
        temperature=0.0,
    )
    return {"deck": result, "total_tokens": total}


def _post(app, base, secret, body):
    with TestClient(app) as client:
        return client.post(
            f"{base}/runs",
            json=body,
            headers={"x-api-key": secret, "x-trace-id": "loop-iso"},
        )


def _poll_terminal(app, run_id, secret, timeout=20.0):
    import time

    deadline = time.time() + timeout
    with TestClient(app) as client:
        while time.time() < deadline:
            resp = client.get(
                f"/v1/roles/runs/{run_id}/result", headers={"x-api-key": secret}
            )
            body = resp.json()
            if body.get("status") in ("completed", "failed"):
                return resp.status_code, body
            time.sleep(0.2)
    raise AssertionError("run not terminal")


def test_two_sequential_role_runs_isolated_event_loops(wired_app):
    app, secret, store = wired_app
    first = _post(app, "/v1/roles/editor", secret, {"prompt": "p1"})
    assert first.status_code == 202
    status, body = _poll_terminal(app, first.json()["run_id"], secret)
    assert status == 200 and body["status"] == "completed", body

    second = _post(app, "/v1/roles/editor", secret, {"prompt": "p2"})
    assert second.status_code == 202
    status, body = _poll_terminal(app, second.json()["run_id"], secret)
    assert status == 200 and body["status"] == "completed", body
