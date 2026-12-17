"""#921 proof: durable asynchronous role HTTP service contract.

Drives the registered /v1/roles routes through TestClient with a real
TaskStore (temp db), a minted API key (enabled auth), and controlled role
runners (gated on a flag so submit returns 202 before any model work).
Asserts: mandatory auth rejects missing/invalid keys with no task created,
202 submit echoes the trace id, polling reaches a terminal state with the
canonical role result shape, structured validation envelopes on bad input,
and model validation errors fail the run with structured details.

Runner: python tests/proof/prove_role_http.py
CI: pytest tests/proof/prove_role_http.py (exit 0 = pass)
"""

from __future__ import annotations

import asyncio
import base64
import sys
import tempfile
import time
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
warnings.filterwarnings("ignore", category=UserWarning)

PNG_B64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode("ascii")


def main() -> int:
    import os

    tmp = tempfile.mkdtemp(prefix="proof_role_http_")
    os.environ["HOME"] = tmp
    os.environ.pop("FUSION_AGENT_STUDIO_HOME", None)
    os.makedirs(os.path.join(tmp, ".fusion-agent-studio"), exist_ok=True)

    from fastapi.testclient import TestClient

    import agent_runtime.api_server as api_mod
    import agent_runtime.role_http as role_http
    from agent_runtime.apikey_manager import ApiKeyManager
    from agent_runtime.paths import studio_home
    from agent_runtime.role_adapters import RoleValidationError
    from agent_runtime.task_store import TaskStore

    secret = ApiKeyManager(studio_home() / "apikeys").create("proof-role-http")["key_secret"]
    store = TaskStore(db_path=str(Path(tmp) / "tasks.db"))

    class _FakeGateway:
        _default_model = "proof-model"

    class _FakeDaemon:
        _gateway = _FakeGateway()

        def _get_task_store(self) -> TaskStore:
            return store

    api_mod.set_daemon(_FakeDaemon())
    client = TestClient(api_mod.app)
    headers = {"x-api-key": secret, "x-trace-id": "proof-trace-921"}
    flag = {"go": False}
    original = dict(role_http._ROLE_RUNNERS)

    async def gated_runner(gateway, payload):
        while not flag["go"]:
            await asyncio.sleep(0.01)
        return {"dossier": {"sections": [], "citations": []}, "total_tokens": 123}

    try:
        role_http._ROLE_RUNNERS["researcher"] = gated_runner

        # P1: enabled auth is mandatory; a missing key creates no task.
        r = client.post("/v1/roles/researcher/runs", json={"prompt": "x"})
        assert r.status_code == 401, f"P1 expected 401, got {r.status_code}: {r.text}"
        assert "error" in r.json()["detail"], "P1 structured envelope missing"
        assert len(store.list()) == 0, "P1 rejected request must not create a task"
        print("PASS P1: missing key rejected with structured error, no task created")

        # P2: invalid key rejected as well.
        r = client.post(
            "/v1/roles/researcher/runs",
            json={"prompt": "x"},
            headers={"x-api-key": "fk-invalid"},
        )
        assert r.status_code == 401, f"P2 expected 401, got {r.status_code}"
        print("PASS P2: invalid key rejected")

        # P3: authenticated submit returns 202 before model work completes,
        # with a pre-claimed durable task and the trace id echoed.
        r = client.post(
            "/v1/roles/researcher/runs",
            json={"prompt": "survey MLX kernels", "gap_queries": ["quantization"]},
            headers=headers,
        )
        assert r.status_code == 202, f"P3 expected 202, got {r.status_code}: {r.text}"
        data = r.json()
        assert data["role"] == "researcher" and data["trace_id"] == "proof-trace-921"
        run_id = data["run_id"]
        task = store.get(run_id)
        assert task is not None and task.owner_agent == "role-http"
        assert task.status in ("pending", "running"), f"P3 unexpected status {task.status}"
        print(f"PASS P3: 202 submit run_id={run_id} status={task.status} trace echoed")

        # P4: request validation errors use the structured envelope.
        r = client.post("/v1/roles/researcher/runs", json={"gap_queries": ["x"]}, headers=headers)
        assert r.status_code == 422, f"P4 expected 422, got {r.status_code}"
        detail = r.json()["detail"]
        assert "error" in detail and detail.get("trace_id") == "proof-trace-921"
        print("PASS P4: structured validation envelope with trace id")

        # P5: polling yields the canonical researcher result with usage.
        flag["go"] = True
        deadline = time.time() + 10
        result = None
        while time.time() < deadline:
            r = client.get(f"/v1/roles/runs/{run_id}/result", headers=headers)
            body = r.json()
            if r.status_code == 200 and body.get("status") in ("completed", "failed"):
                result = body
                break
            time.sleep(0.05)
        assert result is not None, "P5 run never reached a terminal state"
        assert result["status"] == "completed", f"P5 unexpected status: {result}"
        assert result["role"] == "researcher"
        assert result["result"]["total_tokens"] == 123
        assert result["result"]["dossier"] == {"sections": [], "citations": []}
        print("PASS P5: canonical researcher result with total_tokens")

        # P6: visual-qa rejects duplicate slide ids with a structured error.
        role_http._ROLE_RUNNERS["visual-qa"] = gated_runner
        r = client.post(
            "/v1/roles/visual-qa/runs",
            json={
                "slides": [
                    {"slide_id": "s1", "image_b64": PNG_B64},
                    {"slide_id": "s1", "image_b64": PNG_B64},
                ]
            },
            headers=headers,
        )
        assert r.status_code == 422, f"P6 expected 422, got {r.status_code}: {r.text}"
        assert "error" in r.json()["detail"]
        print("PASS P6: duplicate slide ids rejected")

        # P7: unsupported image formats are rejected before any task is created.
        tasks_before = len(store.list())
        gif = base64.b64encode(b"GIF89a" + b"0" * 64).decode("ascii")
        r = client.post(
            "/v1/roles/visual-qa/runs",
            json={"slides": [{"slide_id": "s1", "image_b64": gif}]},
            headers=headers,
        )
        assert r.status_code == 422, f"P7 expected 422, got {r.status_code}"
        assert len(store.list()) == tasks_before, "P7 rejected input must not create a task"
        print("PASS P7: unsupported image format rejected, no task created")

        # P8: model validation errors fail the run with structured details.
        role_http._ROLE_RUNNERS["researcher"] = gated_runner

        async def failing_runner(gateway, payload):
            raise RoleValidationError(
                "MODEL_OUTPUT_INVALID",
                "Model output must be a JSON object",
                details=[{"path": "content", "issue": "not-json"}],
            )

        role_http._ROLE_RUNNERS["researcher"] = failing_runner
        r = client.post(
            "/v1/roles/researcher/runs", json={"prompt": "will fail"}, headers=headers
        )
        assert r.status_code == 202
        failed_id = r.json()["run_id"]
        deadline = time.time() + 10
        failed = None
        while time.time() < deadline:
            r = client.get(f"/v1/roles/runs/{failed_id}/result", headers=headers)
            body = r.json()
            if r.status_code == 200 and body.get("status") in ("completed", "failed"):
                failed = body
                break
            time.sleep(0.05)
        assert failed is not None and failed["status"] == "failed", f"P8: {failed}"
        assert failed["error"]["code"] == "MODEL_OUTPUT_INVALID"
        assert failed["error"]["details"] == [{"path": "content", "issue": "not-json"}]
        print("PASS P8: model validation error fails run with structured details")

        # P9: unknown run ids return structured 404s.
        r = client.get("/v1/roles/runs/no-such-run/result", headers=headers)
        assert r.status_code == 404, f"P9 expected 404, got {r.status_code}"
        assert "error" in r.json()["detail"]
        print("PASS P9: unknown run returns structured 404")

        print("PROOF OK: role HTTP service contract verified")
        return 0
    finally:
        role_http._ROLE_RUNNERS.clear()
        role_http._ROLE_RUNNERS.update(original)
        api_mod.set_daemon(None)


if __name__ == "__main__":
    sys.exit(main())
