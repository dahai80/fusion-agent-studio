import asyncio
from types import SimpleNamespace

import httpx
import pytest

from agent_runtime import api_server, runtime
from agent_runtime.dispatchers.infra import InfraDispatcher
from agent_runtime.dispatchers.subagent import SubAgentDispatcher
from agent_runtime.dispatchers.teams import TeamsDispatcher
from agent_runtime.funnels import LifecycleBus
from agent_runtime.kernel_wiring import build_kernel_orchestrator
from agent_runtime.llm_gateway import LLMGateway, ModelConfig
from agent_runtime.teams_persistence import TeamsPersistence
from agent_runtime.trajectory_writer import TrajectoryWriter
from server.fusion_mlx_client import LLMResponse
from tools.registry import ToolRegistry

BASE = "/v1/team-executions"
BRIEF = {
    "objective": "Inspect the fixture",
    "output_format": "List missing entries",
    "tool_guidance": "Read the approved fixture only",
    "boundaries": "No writes or network",
    "token_budget": 2000,
    "concurrency": 1,
    "depth": 1,
}
PAYLOAD = {
    "schema": "team.execution.v1",
    "work_item_id": "wi-1",
    "workflow_run_id": "run-1",
    "stage_id": "check",
    "attempt_id": "a1",
    "idempotency_key": "original-key",
    "team": "alpha",
    "member": "reader",
    "task_id": "task-1",
    "title": "Inspect fixture",
    "detail": "Check recorded list",
    "brief": BRIEF,
}
CALLER = {"x-api-key": "synthetic-test-writer"}
OBSERVER = {"x-api-key": "synthetic-test-observer"}


class Daemon:
    def __init__(self, tmp_path, agent_fn):
        self.runtime = SimpleNamespace(
            kernel={"orchestrator": {"managed_agent_fn": agent_fn}}, lifecycle_bus=LifecycleBus()
        )
        self.teams = TeamsDispatcher(self)
        self.teams._teams_persistence = TeamsPersistence(tmp_path / "teams-state")
        self.apikeys = SimpleNamespace(list_keys=lambda: [{"id": "fixture-principal"}])
        self.handlers = {
            **self.teams.get_handlers(),
            **SubAgentDispatcher(self).get_handlers(),
            **InfraDispatcher(self).get_handlers(),
        }

    def _get_runtime(self):
        return self.runtime

    def _get_apikey_manager(self):
        return self.apikeys

    def _get_handler(self, method):
        return self.handlers.get(method)


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    calls = []
    running = asyncio.Event()
    release = asyncio.Event()

    async def run(spec, session):
        calls.append((spec, session))
        running.set()
        await release.wait()
        return "Fixture verified"

    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path))
    daemon = Daemon(tmp_path, run)
    monkeypatch.setattr(api_server, "_daemon", daemon)

    def auth(key, **kwargs):
        for headers, identity in ((CALLER, "writer"), (OBSERVER, "observer")):
            if key == headers["x-api-key"]:
                return {
                    "valid": True,
                    "key_id": identity,
                    "permissions": ["team:execute:org-1"],
                }
        if key == "synthetic-test-admin":
            return {
                "valid": True,
                "key_id": "static-env",
                "permissions": ["admin", "agent:execute"],
            }
        if key == "synthetic-test-key-manager":
            return {
                "valid": True,
                "key_id": "operator",
                "permissions": ["apikey:manage"],
            }
        if key == "synthetic-test-malformed-policy":
            return {"valid": True, "key_id": "malformed", "permissions": "apikey:manage"}
        return None

    monkeypatch.setattr(api_server, "_validate_key_result", auth)
    monkeypatch.setattr(api_server, "_auth_configured", lambda: True)
    config = {
        "name": "alpha",
        "members": [
            {
                "name": "reader",
                "role": "worker",
                "tool_allowlist": ["file_read"],
                "budget_tokens": 5000,
                "max_concurrency": 2,
            },
            {"name": "reviewer", "role": "reviewer", "tool_allowlist": ["file_read"]},
        ],
        "metadata": {
            "managed_execution": {
                "organization_id": "org-1",
                "workspace_id": "ws-1",
                "project_id": "p-1",
                "grants": {
                    "writer": {
                        "operations": ["submit", "query", "result", "cancel"],
                        "members": ["reader"],
                    },
                    "observer": {
                        "operations": ["query", "review"],
                        "members": ["reader"],
                        "reviewer": "reviewer",
                    },
                },
                "artifact_refs": ["fixture/list.text"],
            }
        },
    }
    assert (await daemon._get_handler("teams.register")({"definition": config}))["status"] == "ok"
    fixture = tmp_path / "artifact_channel" / "fixture" / "list.text"
    fixture.parent.mkdir(parents=True)
    fixture.write_text("fixture entry")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_server.app), base_url="http://test"
    ) as client:
        yield client, daemon, calls, running, release
    release.set()
    await asyncio.sleep(0)


async def _wait(client, path, status):
    async with asyncio.timeout(2):
        while True:
            response = await client.get(path, headers=CALLER)
            assert response.status_code == 200, response.text
            body = response.json()
            if body["status"] == status:
                return body
            await asyncio.sleep(0.01)


async def test_legacy_detail_and_metadata_survive_until_independent_review(setup):
    client, daemon, calls, _, release = setup
    team = daemon.teams._get("alpha")
    team.definition.metadata["managed_execution"]["requires_independent_review"] = True
    from fusion_harness.team_runtime import TeamStateError, TeamTask

    team.add_task(TeamTask(title="Prerequisite", id="previous", status="done"))
    payload = dict(PAYLOAD)
    payload["description"] = payload.pop("detail")
    payload.update(
        blocked_by=["previous"],
        artifact_refs=["fixture/list.text"],
        trace_context={"trace_id": "trace-9", "dispatch_id": "dispatch-2"},
        requires_independent_review=False,
    )
    response = await client.post(BASE, headers=CALLER, json=payload)
    assert response.status_code == 202, response.text
    run = response.json()
    release.set()
    await _wait(client, run["status_ref"], "awaiting_review")
    result = (await client.get(run["status_ref"] + "/result", headers=CALLER)).json()
    assert result["trace_context"] == payload["trace_context"]
    assert result["artifact_refs"] == payload["artifact_refs"]
    assert result["blocked_by"] == ["previous"]
    assert result["requires_independent_review"] is True
    assert result["usage"] is None
    task = team.task("task-1")
    assert task.detail == "Check recorded list"
    assert task.assignee == "reader"
    assert task.status != "done"
    assert calls[0][0].metadata["team_execution"]["trace_context"] == payload["trace_context"]
    with pytest.raises(TeamStateError, match="independence"):
        team.record_review(task.id, reviewer="reader", verdict="approved")
    review = run["status_ref"] + "/review"
    assert (await client.post(review, json={"verdict": "approved"})).status_code == 401
    assert (
        await client.post(review, headers=CALLER, json={"verdict": "approved"})
    ).status_code == 403
    assert (
        await client.post(
            review, headers=OBSERVER, json={"verdict": "approved", "reviewer": "reader"}
        )
    ).status_code == 422
    approved = await client.post(review, headers=OBSERVER, json={"verdict": "approved"})
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "completed"
    assert task.status == "done"
    assert task.review_state == "approved"
    repeated = await client.post(review, headers=OBSERVER, json={"verdict": "approved"})
    assert repeated.json()["sequence"] == approved.json()["sequence"]
    assert (
        "submitter_key_id"
        not in (await client.get(run["status_ref"] + "/result", headers=CALLER)).json()
    )


@pytest.mark.parametrize(
    "change",
    [
        {"description": "different details"},
        {"brief": "plain text"},
        {"brief": {**BRIEF, "depth": True}},
        {"brief": {**BRIEF, "concurrency": 0}},
        {"brief": {**BRIEF, "objective": "  "}},
        {"brief": {**BRIEF, "depth": 4}},
        {"organization_id": "other"},
        {"brief": {**BRIEF, "metadata": {"project_id": "other"}}},
    ],
)
async def test_invalid_payload_does_not_start_or_create_task(setup, change):
    client, daemon, calls, _, _ = setup
    response = await client.post(BASE, headers=CALLER, json={**PAYLOAD, **change})
    assert response.status_code == 422
    assert response.json()["detail"]["failure_category"] == "invalid_input"
    assert calls == []
    assert daemon.teams._get("alpha")._tasks == {}


async def test_atomic_duplicate_recovery_and_conflict(setup):
    client, _, calls, running, release = setup
    first, second = await asyncio.gather(
        *[client.post(BASE, headers=CALLER, json=PAYLOAD) for _ in range(2)]
    )
    assert first.status_code == second.status_code == 202
    run = first.json()
    assert run["execution_id"] == second.json()["execution_id"]
    for changed in (
        {"detail": "another"},
        {"idempotency_key": "other", "task_id": "other-task"},
    ):
        problem = await client.post(BASE, headers=CALLER, json={**PAYLOAD, **changed})
        assert problem.status_code == 409
        assert problem.json()["detail"]["failure_category"] == "conflict"
    found = await client.get(
        BASE + "/by-key",
        headers=CALLER,
        params={
            "team": "alpha",
            "idempotency_key": PAYLOAD["idempotency_key"],
        },
    )
    assert found.json()["execution_id"] == run["execution_id"]
    await asyncio.wait_for(running.wait(), 1)
    release.set()
    done = await _wait(client, run["status_ref"], "completed")
    repeated = await client.get(run["status_ref"], headers=CALLER)
    assert repeated.json()["sequence"] == done["sequence"]
    assert len(calls) == 1


async def test_each_operation_authenticates_and_authorizes(setup):
    client, _, calls, running, _ = setup
    absent = await client.post(BASE, json=PAYLOAD)
    assert absent.status_code == 401
    for headers in (OBSERVER, {"x-api-key": "synthetic-test-admin"}):
        denied = await client.post(BASE, headers=headers, json=PAYLOAD)
        assert denied.status_code == 403
    assert calls == []
    response = await client.post(BASE, headers=CALLER, json=PAYLOAD)
    assert response.status_code == 202
    path = response.json()["status_ref"]
    await asyncio.wait_for(running.wait(), 1)
    for method, url in (
        ("GET", path),
        ("GET", path + "/result"),
        ("POST", path + "/cancel"),
        ("GET", BASE + "/by-key?team=alpha&idempotency_key=original-key"),
    ):
        assert (await client.request(method, url)).status_code == 401
        assert (
            await client.request(method, url, headers={"x-api-key": "synthetic-test-admin"})
        ).status_code == 403
        observed = await client.request(method, url, headers=OBSERVER)
        assert observed.status_code == (
            200 if method == "GET" and not url.endswith("/result") else 403
        )
    await client.post(path + "/cancel", headers=CALLER)
    await _wait(client, path, "cancelled")


async def test_cancel_reaches_worker_and_is_repeatable(setup):
    client, _, calls, running, release = setup
    response = await client.post(BASE, headers=CALLER, json=PAYLOAD)
    assert response.status_code == 202
    path = response.json()["status_ref"]
    await asyncio.wait_for(running.wait(), 1)
    cancel = await client.post(path + "/cancel", headers=CALLER)
    assert cancel.status_code == 200
    terminal = await _wait(client, path, "cancelled")
    release.set()
    repeated = await client.post(path + "/cancel", headers=CALLER)
    assert repeated.json()["sequence"] == terminal["sequence"]
    result = (await client.get(path + "/result", headers=CALLER)).json()
    assert result["failure_category"] == "cancelled"
    assert len(calls) == 1


async def test_generic_web_status_omits_managed_tasks_but_keeps_ordinary_tasks(setup):
    from fusion_harness.team_runtime import TeamTask

    client, daemon, _, _, release = setup
    daemon.teams._get("alpha").add_task(
        TeamTask(title="Ordinary task", id="ordinary", detail="Public detail")
    )
    receipt = (await client.post(BASE, headers=CALLER, json=PAYLOAD)).json()
    release.set()
    await _wait(client, receipt["status_ref"], "completed")
    params = {"team": "alpha"}
    generic = await client.post(
        "/v1/rpc", headers=OBSERVER, json={"method": "teams.status", "params": params}
    )
    assert generic.status_code == 200
    tasks = generic.json()["tasks"]
    assert tasks["ordinary"]["detail"] == "Public detail"
    assert receipt["task_id"] not in tasks
    assert "Fixture verified" not in generic.text
    operator = await daemon._get_handler("teams.status")(params)
    assert operator["tasks"][receipt["task_id"]]["detail"] == PAYLOAD["detail"]
    result = await client.get(receipt["status_ref"] + "/result", headers=CALLER)
    assert result.json()["summary"] == "Fixture verified"
    assert (
        await client.get(receipt["status_ref"] + "/result", headers=OBSERVER)
    ).status_code == 403


async def test_managed_worker_records_stay_out_of_generic_subagent_and_session_stores(
    setup, tmp_path, monkeypatch
):
    client, daemon, _, _, _ = setup
    prompts = []

    async def chat(model, messages, **kwargs):
        prompts.append(messages)
        return LLMResponse(
            content="Fixture worker finished",
            finish_reason="stop",
            usage={"prompt_tokens": 13, "completion_tokens": 7},
        )

    gateway = LLMGateway()
    gateway.set_default_client(SimpleNamespace(chat=chat))
    gateway.register_model(ModelConfig(name="fixture-model", provider="local"))
    daemon.runtime.llm_gateway = gateway
    daemon.runtime.tools = ToolRegistry()
    monkeypatch.setenv("FUSION_SUBAGENT_DB", str(tmp_path / "subagents.db"))
    monkeypatch.setenv("FUSION_SESSION_EVENT_LOG_DIR", str(tmp_path / "session-events"))
    trajectories = TrajectoryWriter(tmp_path / "trajectories")
    monkeypatch.setattr(runtime, "get_trajectory_writer", lambda: trajectories)
    daemon.runtime.kernel["orchestrator"] = build_kernel_orchestrator(daemon.runtime)

    async def rpc(method, params):
        response = await client.post(
            "/v1/rpc", headers=OBSERVER, json={"method": method, "params": params}
        )
        assert response.status_code == 200, response.text
        return response.json()

    ordinary = await rpc("subagent.spawn", {"spec": {"name": "ordinary", "task": "Say hello"}})
    ordinary_id = ordinary["agent_id"]
    assert (await rpc("subagent.wait", {"agent_id": ordinary_id}))["report"]["ok"]
    assert (await rpc("subagent.transcript", {"agent_id": ordinary_id}))["status"] == "ok"
    assert len(trajectories.list_trajectories()) == 1
    original_logs = set((tmp_path / "session-events").glob("*"))
    assert original_logs
    lifecycle_events = []
    daemon.runtime.lifecycle_bus.subscribe(lifecycle_events.append)

    response = await client.post(BASE, headers=CALLER, json={**PAYLOAD, "tools": []})
    assert response.status_code == 202, response.text
    receipt = response.json()
    await _wait(client, receipt["status_ref"], "completed")
    result = await client.get(receipt["status_ref"] + "/result", headers=CALLER)
    assert result.json()["summary"] == "Fixture worker finished"
    assert len(prompts) == 2
    assert PAYLOAD["detail"] in str(prompts[1])

    tree = await rpc("subagent.tree", {})
    assert [node["agent_id"] for node in tree["nodes"]] == [ordinary_id]
    for method in ("subagent.transcript", "subagent.wait", "subagent.resume"):
        assert (await rpc(method, {"agent_id": receipt["execution_id"]}))["status"] == "error"
    assert not (await rpc("subagent.cancel", {"agent_id": receipt["execution_id"]}))["cancelled"]
    assert len(prompts) == 2
    assert len(trajectories.list_trajectories()) == 1
    assert set((tmp_path / "session-events").glob("*")) == original_logs
    assert lifecycle_events == []


@pytest.mark.parametrize("method", ["teams.runs_list", "teams.run_messages", "teams.run_usage"])
async def test_generic_team_replay_excludes_managed_attempts(setup, method):
    client, daemon, _, _, release = setup
    receipt = (await client.post(BASE, headers=CALLER, json=PAYLOAD)).json()
    release.set()
    await _wait(client, receipt["status_ref"], "completed")
    response = await daemon._get_handler(method)(
        {"team": "alpha", "task_id": PAYLOAD["task_id"], "attempt": 1}
    )
    assert response["status"] == "error"


async def test_generic_team_tools_cannot_read_or_dispatch_managed_team(setup):
    from tools.team_lead_tools import TeamBoardTool, TeamDispatchTool

    client, daemon, calls, _, release = setup
    receipt = (await client.post(BASE, headers=CALLER, json=PAYLOAD)).json()
    release.set()
    await _wait(client, receipt["status_ref"], "completed")
    board = TeamBoardTool(daemon.teams._registry)
    dispatch = TeamDispatchTool(daemon.teams._registry, lambda: daemon.teams._agent_fn(managed=True))
    assert (await board.execute(team="alpha")).startswith("Error:")
    assert (
        await dispatch.execute(team="alpha", member="reader", task_id=PAYLOAD["task_id"], brief=BRIEF)
    ).startswith("Error:")
    assert len(calls) == 1


async def test_pending_cancellation_closes_board_without_starting_a_worker(setup):
    from agent_runtime.team_execution_http import SubmitIn, TeamExecutions

    client, daemon, calls, _, _ = setup
    service = TeamExecutions(daemon.teams)
    daemon.teams._team_executions = service
    principal = {"valid": True, "key_id": "writer", "permissions": ["team:execute:org-1"]}
    receipt = service.submit(principal, SubmitIn.model_validate(PAYLOAD))
    assert receipt["status"] == "pending"
    assert service.cancel(receipt)["status"] == "cancelling"
    await _wait(client, receipt["status_ref"], "cancelled")
    assert daemon.teams._get("alpha").task(PAYLOAD["task_id"]).status == "cancelled"
    assert calls == []


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("transition", {"to": "done"}),
        ("claim_task", {"member": "reader"}),
        ("supplement", {"content": "fixture note"}),
        ("wakeup_create", {"kind": "every", "every": 60}),
    ],
)
async def test_generic_task_operations_do_not_change_running_managed_task(setup, method, params):
    client, daemon, _, running, release = setup
    receipt = (await client.post(BASE, headers=CALLER, json=PAYLOAD)).json()
    await asyncio.wait_for(running.wait(), 1)
    response = await daemon._get_handler(f"teams.{method}")(
        {"team": "alpha", "task_id": PAYLOAD["task_id"], **params}
    )
    assert response["status"] == "error"
    assert "team.execution.v1" in response["message"]
    assert daemon.teams._get("alpha").task(PAYLOAD["task_id"]).status == "in_progress"
    release.set()
    await _wait(client, receipt["status_ref"], "completed")


@pytest.mark.parametrize("method", ["list", "create", "revoke", "rotate", "update"])
async def test_web_key_management_requires_operator_permission(setup, method):
    client, daemon, _, _, _ = setup
    if method != "list":
        setattr(daemon.apikeys, method, lambda *args, **kwargs: {"status": "ok"})
    payload = {
        "method": "apikey." + method,
        "params": {"name": "fixture", "key_id": "fixture-principal"},
    }
    for credentials in (
        CALLER,
        OBSERVER,
        {"x-api-key": "synthetic-test-admin"},
        {"x-api-key": "synthetic-test-malformed-policy"},
    ):
        response = await client.post("/v1/rpc", headers=credentials, json=payload)
        assert response.status_code == 403
    assert (await client.post("/v1/rpc", json=payload)).status_code == 401
    allowed = await client.post(
        "/v1/rpc", headers={"x-api-key": "synthetic-test-key-manager"}, json=payload
    )
    assert allowed.status_code == 200, allowed.text
    if method == "list":
        assert allowed.json()["keys"] == [{"id": "fixture-principal"}]
    else:
        assert allowed.json()["status"] == "ok"


async def test_post_claim_pre_start_interruption_never_reexecutes(setup, tmp_path, monkeypatch):
    client, daemon, calls, _, _ = setup
    team = daemon.teams._get("alpha")

    def interrupt(task):
        raise asyncio.CancelledError()

    monkeypatch.setattr(team, "add_task", interrupt)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_server.app, raise_app_exceptions=False),
        base_url="http://test",
    ) as disconnected:
        assert (await disconnected.post(BASE, headers=CALLER, json=PAYLOAD)).status_code == 500
    assert calls == []
    restarted = Daemon(tmp_path, daemon.runtime.kernel["orchestrator"]["managed_agent_fn"])
    monkeypatch.setattr(api_server, "_daemon", restarted)
    # A different stage cannot bypass an orphaned claim, even with spare capacity.
    blocked = await client.post(
        BASE,
        headers=CALLER,
        json={
            **PAYLOAD,
            "stage_id": "other",
            "task_id": "other",
            "idempotency_key": "other",
        },
    )
    assert blocked.status_code == 409
    found = await client.get(
        BASE + "/by-key",
        headers=CALLER,
        params={
            "team": PAYLOAD["team"],
            "idempotency_key": PAYLOAD["idempotency_key"],
        },
    )
    assert found.status_code == 200
    receipt = found.json()
    assert receipt["status"] == "outcome_unknown"
    assert receipt["failure_category"] == "outcome_unknown"
    duplicate = await client.post(BASE, headers=CALLER, json=PAYLOAD)
    assert duplicate.status_code == 202
    assert duplicate.json() == receipt
    assert (await client.post(receipt["status_ref"] + "/cancel", headers=CALLER)).json() == receipt
    assert restarted.teams._get("alpha")._tasks == {}
    assert calls == []


async def test_late_success_after_cancel_is_not_reported_as_cancelled(setup):
    client, daemon, calls, running, release = setup
    interrupted = asyncio.Event()

    async def complete_after_cancel(spec, session):
        calls.append(spec)
        running.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            interrupted.set()
            await release.wait()
        return "Completed before cancellation settled"

    daemon.runtime.kernel["orchestrator"]["managed_agent_fn"] = complete_after_cancel
    receipt = (await client.post(BASE, headers=CALLER, json=PAYLOAD)).json()
    path = receipt["status_ref"]
    await asyncio.wait_for(running.wait(), 1)
    cancelling = (await client.post(path + "/cancel", headers=CALLER)).json()
    assert cancelling["status"] == "cancelling"
    await asyncio.wait_for(interrupted.wait(), 1)
    assert (await client.post(path + "/cancel", headers=CALLER)).json() == cancelling
    release.set()
    completed = await _wait(client, path, "completed")
    assert completed["sequence"] > cancelling["sequence"]
    result = (await client.get(path + "/result", headers=CALLER)).json()
    assert result["summary"] == "Completed before cancellation settled"
    assert result["failure_category"] is None
    assert len(calls) == 1
