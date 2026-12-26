"""#921: durable asynchronous role HTTP service contract.

Exercises POST /v1/roles/{researcher,editor,patch,visual-qa}/runs (202 +
pre-claimed TaskStore records + background execution) and the mandatory-auth
status/result polling routes. Role model work is gated via monkeypatched
runners so submissions return before any model call finishes; canonical role
result shapes and structured error envelopes are asserted verbatim.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time

import pytest
from fastapi.testclient import TestClient

import agent_runtime.api_server as api_mod
import agent_runtime.role_http as role_http
from agent_runtime.role_adapters import RoleValidationError
from agent_runtime.task_store import TaskStore

_SECRET = ""

PNG_B64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode("ascii")
JPEG_B64 = base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 64).decode("ascii")


class _FakeGateway:
    _default_model = "test-model"


class _FakeDaemon:
    def __init__(self, store: TaskStore):
        self._store = store
        self._gateway = _FakeGateway()

    def _get_task_store(self) -> TaskStore:
        return self._store


def _make_flag_runner(result: dict, flag: dict):
    async def runner(gateway, payload):
        while not flag.get("go"):
            await asyncio.sleep(0.01)
        return result

    return runner


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".fusion-agent-studio").mkdir()
    from agent_runtime.apikey_manager import ApiKeyManager
    from agent_runtime.paths import studio_home

    # conftest pins FUSION_AGENT_STUDIO_HOME — keys must live there or
    # _validate_key_result resolves a different index than this fixture.
    home = studio_home()
    home.mkdir(parents=True, exist_ok=True)
    mgr = ApiKeyManager(home / "apikeys")
    secret = mgr.create("role-http-tests")["key_secret"]
    store = TaskStore(db_path=str(tmp_path / "tasks.db"))
    api_mod.set_daemon(_FakeDaemon(store))
    flag: dict = {"go": False}
    original = dict(role_http._ROLE_RUNNERS)
    global _SECRET
    _SECRET = secret
    yield store, flag, secret
    role_http._ROLE_RUNNERS.clear()
    role_http._ROLE_RUNNERS.update(original)
    api_mod.set_daemon(None)


def _client() -> TestClient:
    return TestClient(api_mod.app)


def _headers(trace: str = "trace-abc-123") -> dict:
    return {"x-api-key": _SECRET, "x-trace-id": trace}


def _wait_terminal(client: TestClient, run_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f"/v1/roles/runs/{run_id}/result", headers=_headers())
        if resp.status_code == 200 and resp.json().get("status") in ("completed", "failed"):
            return resp.json()
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not reach terminal state in {timeout}s")


def test_researcher_submit_202_then_canonical_result(env):
    store, flag, _secret = env
    role_http._ROLE_RUNNERS["researcher"] = _make_flag_runner(
        {"dossier": {"sections": [], "citations": []}, "total_tokens": 42}, flag
    )
    c = _client()
    resp = c.post(
        "/v1/roles/researcher/runs",
        json={"prompt": "survey MLX kernels", "gap_queries": ["quantization"]},
        headers=_headers(),
    )
    assert resp.status_code == 202, resp.text
    data = resp.json()
    assert data["role"] == "researcher"
    assert data["status"] in ("pending", "running")
    assert data["trace_id"] == "trace-abc-123"
    run_id = data["run_id"]
    assert run_id
    assert len(store.list()) == 1
    task = store.get(run_id)
    assert task.owner_agent == "role-http"
    flag["go"] = True
    result = _wait_terminal(c, run_id)
    assert result["status"] == "completed"
    assert result["role"] == "researcher"
    assert result["trace_id"] == "trace-abc-123"
    assert result["result"]["dossier"] == {"sections": [], "citations": []}
    assert result["result"]["total_tokens"] == 42


def test_editor_submit_202_then_deck_result(env):
    store, flag, _secret = env
    role_http._ROLE_RUNNERS["editor"] = _make_flag_runner(
        {"deck": {"meta": {}, "slides": []}, "total_tokens": 7}, flag
    )
    c = _client()
    resp = c.post(
        "/v1/roles/editor/runs",
        json={"prompt": "build deck", "schema": {"layout_budgets": {}}, "dossier": {}},
        headers=_headers(),
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["role"] == "editor"
    flag["go"] = True
    result = _wait_terminal(c, resp.json()["run_id"])
    assert result["result"]["deck"] == {"meta": {}, "slides": []}
    assert result["result"]["total_tokens"] == 7


def test_patch_submit_202_then_operations_result(env):
    store, flag, _secret = env
    role_http._ROLE_RUNNERS["patch"] = _make_flag_runner(
        {"operations": [{"op": "patch_slide", "slide_id": "s1"}], "total_tokens": 9}, flag
    )
    c = _client()
    resp = c.post(
        "/v1/roles/patch/runs",
        json={
            "schema": {"layout_budgets": {}},
            "current_ast": {"slides": [{"slide_id": "s1"}]},
            "dirty_slide_ids": ["s1"],
            "gate_findings": [{"slide_id": "s1", "issues": ["overflow"]}],
            "patch_instructions": {"s1": "shrink body"},
        },
        headers=_headers(),
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["role"] == "patch"
    flag["go"] = True
    result = _wait_terminal(c, resp.json()["run_id"])
    assert result["result"]["operations"][0]["slide_id"] == "s1"
    assert result["result"]["total_tokens"] == 9


def test_visual_qa_submit_202_then_keyed_assessments(env):
    store, flag, _secret = env
    role_http._ROLE_RUNNERS["visual-qa"] = _make_flag_runner(
        {
            "slide_assessments": {"s1": {"verdict": "pass"}},
            "total_tokens": 5,
        },
        flag,
    )
    c = _client()
    resp = c.post(
        "/v1/roles/visual-qa/runs",
        json={"slides": [{"slide_id": "s1", "image_b64": PNG_B64}]},
        headers=_headers(),
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["role"] == "visual-qa"
    flag["go"] = True
    result = _wait_terminal(c, resp.json()["run_id"])
    assert result["result"]["slide_assessments"] == {"s1": {"verdict": "pass"}}
    assert result["result"]["total_tokens"] == 5


def test_missing_auth_creates_no_task(env):
    store, _flag, _secret = env
    c = _client()
    resp = c.post("/v1/roles/researcher/runs", json={"prompt": "no key"})
    assert resp.status_code in (401, 403), resp.text
    error = resp.json()["detail"]["error"]
    assert error["code"]
    assert len(store.list()) == 0
    status = c.get("/v1/roles/runs/whatever")
    assert status.status_code in (401, 403)


def test_invalid_auth_rejected(env):
    store, _flag, _secret = env
    c = _client()
    resp = c.post(
        "/v1/roles/researcher/runs", json={"prompt": "bad key"}, headers={"x-api-key": "wrong"}
    )
    assert resp.status_code in (401, 403), resp.text
    assert "error" in resp.json()["detail"]
    assert len(store.list()) == 0


def test_unknown_run_404_structured(env):
    _store, _flag, _secret = env
    c = _client()
    resp = c.get("/v1/roles/runs/no-such-run", headers=_headers())
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"]["error"]["code"]
    result = c.get("/v1/roles/runs/no-such-run/result", headers=_headers())
    assert result.status_code == 404


def test_request_validation_error_structured_envelope(env):
    _store, _flag, _secret = env
    c = _client()
    resp = c.post("/v1/roles/researcher/runs", json={"gap_queries": ["x"]}, headers=_headers())
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "error" in detail
    assert detail["error"]["code"]
    assert detail.get("trace_id") == "trace-abc-123"


def test_visual_qa_duplicate_slide_ids_rejected(env):
    _store, _flag, _secret = env
    c = _client()
    resp = c.post(
        "/v1/roles/visual-qa/runs",
        json={
            "slides": [
                {"slide_id": "s1", "image_b64": PNG_B64},
                {"slide_id": "s1", "image_b64": JPEG_B64},
            ]
        },
        headers=_headers(),
    )
    assert resp.status_code == 422, resp.text
    assert "error" in resp.json()["detail"]


def test_visual_qa_missing_image_rejected(env):
    _store, _flag, _secret = env
    c = _client()
    resp = c.post(
        "/v1/roles/visual-qa/runs",
        json={"slides": [{"slide_id": "s1"}]},
        headers=_headers(),
    )
    assert resp.status_code == 422, resp.text
    assert "error" in resp.json()["detail"]


def test_visual_qa_oversized_image_rejected(env):
    _store, _flag, _secret = env
    c = _client()
    big = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * (role_http.MAX_IMAGE_BYTES + 1024)).decode(
        "ascii"
    )
    resp = c.post(
        "/v1/roles/visual-qa/runs",
        json={"slides": [{"slide_id": "s1", "image_b64": big}]},
        headers=_headers(),
    )
    assert resp.status_code == 413, resp.text
    assert "error" in resp.json()["detail"]


def test_visual_qa_unsupported_image_rejected(env):
    _store, _flag, _secret = env
    c = _client()
    gif = base64.b64encode(b"GIF89a" + b"0" * 64).decode("ascii")
    resp = c.post(
        "/v1/roles/visual-qa/runs",
        json={"slides": [{"slide_id": "s1", "image_b64": gif}]},
        headers=_headers(),
    )
    assert resp.status_code == 422, resp.text
    assert "error" in resp.json()["detail"]


def test_model_validation_error_fails_run_with_details(env):
    store, _flag, _secret = env

    async def failing_runner(gateway, payload):
        raise RoleValidationError(
            "MODEL_OUTPUT_INVALID",
            "Model output must be a JSON object",
            details=[{"path": "content", "issue": "not-json"}],
        )

    role_http._ROLE_RUNNERS["researcher"] = failing_runner
    c = _client()
    resp = c.post("/v1/roles/researcher/runs", json={"prompt": "will fail"}, headers=_headers())
    assert resp.status_code == 202
    run_id = resp.json()["run_id"]
    result = _wait_terminal(c, run_id)
    assert result["status"] == "failed"
    error = result["error"]
    assert error["code"] == "MODEL_OUTPUT_INVALID"
    assert error["details"] == [{"path": "content", "issue": "not-json"}]
    task = store.get(run_id)
    assert task.status == "failed"
    assert json.loads(task.last_error)["code"] == "MODEL_OUTPUT_INVALID"


def test_status_endpoint_reports_lifecycle_and_trace(env):
    _store, flag, _secret = env
    role_http._ROLE_RUNNERS["researcher"] = _make_flag_runner(
        {"dossier": {}, "total_tokens": 1}, flag
    )
    c = _client()
    resp = c.post("/v1/roles/researcher/runs", json={"prompt": "status check"}, headers=_headers())
    run_id = resp.json()["run_id"]
    status = c.get(f"/v1/roles/runs/{run_id}", headers=_headers("trace-xyz"))
    assert status.status_code == 200
    data = status.json()
    assert data["run_id"] == run_id
    assert data["role"] == "researcher"
    assert data["status"] in ("pending", "running", "completed")
    assert data["trace_id"] == "trace-abc-123"
    flag["go"] = True
    _wait_terminal(c, run_id)
    done = c.get(f"/v1/roles/runs/{run_id}", headers=_headers()).json()
    assert done["status"] == "completed"


def test_build_run_gateway_applies_role_model_override(monkeypatch):
    from types import SimpleNamespace

    base = SimpleNamespace(_default_model="text-model", _default_client=None)
    monkeypatch.setenv("FUSION_ROLE_VQA_MODEL", "vision-model")

    vqa = role_http._build_run_gateway(base, _role_model_override="vision-model")
    assert getattr(vqa, "_default_model", "") == "vision-model"

    plain = role_http._build_run_gateway(base, _role_model_override="")
    assert getattr(plain, "_default_model", "") == "text-model"


def test_visual_qa_run_uses_vision_model_override(env, monkeypatch):
    store, flag, _secret = env
    captured: dict = {}

    async def runner(gateway, payload):
        captured["model"] = str(getattr(gateway, "_default_model", ""))
        return {"slide_assessments": {}, "total_tokens": 1}

    role_http._ROLE_RUNNERS["visual-qa"] = runner
    monkeypatch.setenv("FUSION_ROLE_VQA_MODEL", "vision-model")
    c = _client()
    resp = c.post(
        "/v1/roles/visual-qa/runs",
        json={"slides": [{"slide_id": "s1", "image_b64": PNG_B64}]},
        headers=_headers(),
    )
    assert resp.status_code == 202, resp.text
    result = _wait_terminal(c, resp.json()["run_id"])
    assert result["status"] == "completed"
    assert captured["model"] == "vision-model"


def test_visual_qa_run_without_override_keeps_default_model(env, monkeypatch):
    store, flag, _secret = env
    monkeypatch.delenv("FUSION_ROLE_VQA_MODEL", raising=False)
    captured: dict = {}

    async def runner(gateway, payload):
        captured["model"] = str(getattr(gateway, "_default_model", ""))
        return {"slide_assessments": {}, "total_tokens": 1}

    role_http._ROLE_RUNNERS["visual-qa"] = runner
    c = _client()
    resp = c.post(
        "/v1/roles/visual-qa/runs",
        json={"slides": [{"slide_id": "s1", "image_b64": PNG_B64}]},
        headers=_headers(),
    )
    assert resp.status_code == 202, resp.text
    result = _wait_terminal(c, resp.json()["run_id"])
    assert result["status"] == "completed"
    assert captured["model"] == "test-model"


def test_cancel_pending_run_marks_cancelled(env):
    store, flag, _secret = env
    role_http._ROLE_RUNNERS["researcher"] = _make_flag_runner(
        {"dossier": {}, "total_tokens": 1}, flag
    )
    c = _client()
    resp = c.post(
        "/v1/roles/researcher/runs",
        json={"prompt": "cancel me", "gap_queries": []},
        headers=_headers(),
    )
    run_id = resp.json()["run_id"]
    cancel = c.post(f"/v1/roles/runs/{run_id}/cancel", headers=_headers())
    assert cancel.status_code == 200, cancel.text
    body = cancel.json()
    assert body["cancelled"] is True
    assert body["status"] == "cancelled"
    status = c.get(f"/v1/roles/runs/{run_id}", headers=_headers())
    assert status.json()["status"] == "cancelled"
    # late worker completion must not resurrect the cancelled run
    flag["go"] = True
    time.sleep(0.3)
    result = c.get(f"/v1/roles/runs/{run_id}/result", headers=_headers())
    assert result.json()["status"] == "cancelled"
    assert result.json()["result"] is None


def test_cancel_terminal_run_is_idempotent_false(env):
    store, flag, _secret = env
    role_http._ROLE_RUNNERS["researcher"] = _make_flag_runner(
        {"dossier": {"done": True}, "total_tokens": 3}, flag
    )
    c = _client()
    resp = c.post(
        "/v1/roles/researcher/runs",
        json={"prompt": "finish first", "gap_queries": []},
        headers=_headers(),
    )
    run_id = resp.json()["run_id"]
    flag["go"] = True
    _wait_terminal(c, run_id)
    cancel = c.post(f"/v1/roles/runs/{run_id}/cancel", headers=_headers())
    assert cancel.status_code == 200, cancel.text
    body = cancel.json()
    assert body["cancelled"] is False
    assert body["status"] == "completed"


def test_cancel_unknown_run_404(env):
    env
    c = _client()
    resp = c.post("/v1/roles/runs/nope/cancel", headers=_headers())
    assert resp.status_code == 404
