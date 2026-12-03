# Per-member model pin: a member spec may carry "model"; teams.register keeps
# it in definition.metadata["member_models"] and teams.run_member runs that
# member's subagent on it (spec.metadata["model"] -> studio agent_fn). No pin
# keeps the gateway default.
from __future__ import annotations

import pytest

from agent_runtime.daemon_server import DaemonServer
from tests.test_issue_341_subagent import _llm_response
from tests.test_issue_707_teams_dispatcher import _brief, _definition, _run, _runtime


@pytest.fixture
def daemon(tmp_path):
    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"), store_path=str(tmp_path / "store.db")
    )


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))


async def _run_member(daemon, definition):
    rt, client = _runtime(responses=[_llm_response(content="member final report")])
    seen: list[str] = []
    orig = client.chat

    async def chat(model, messages, tools=None, **kw):
        seen.append(model)
        return await orig(model, messages, tools=tools, **kw)

    client.chat = chat
    daemon._get_runtime = lambda: rt
    reg = await _run(daemon, "teams.register", {"definition": definition})
    assert reg["status"] == "ok", reg
    tid = (await _run(daemon, "teams.add_task", {"team": "pair", "title": "do"}))["task_id"]
    out = await _run(
        daemon,
        "teams.run_member",
        {"team": "pair", "member": "worker-a", "task_id": tid, "brief": _brief()},
    )
    return rt, out, seen


async def test_pinned_model_reaches_the_llm_call(daemon):
    d = _definition()
    d["members"][0]["model"] = "gpt-6.2-sol"
    rt, out, seen = await _run_member(daemon, d)
    assert out["status"] == "ok" and out["result"]["status"] == "completed", out
    assert out["result"]["model"] == "gpt-6.2-sol"
    assert seen and set(seen) == {"gpt-6.2-sol"}
    assert rt.teams_registry["pair"].definition.metadata["member_models"] == {
        "worker-a": "gpt-6.2-sol"
    }


async def test_no_pin_keeps_gateway_default(daemon):
    rt, out, seen = await _run_member(daemon, _definition())
    assert out["result"]["status"] == "completed", out
    assert out["result"]["model"] == ""
    assert "gpt-6.2-sol" not in seen
    assert "member_models" not in rt.teams_registry["pair"].definition.metadata


async def test_invalid_model_rejected_before_register(daemon):
    rt, _ = _runtime()
    daemon._get_runtime = lambda: rt
    d = _definition()
    d["members"][0]["model"] = "bad model"
    out = await _run(daemon, "teams.register", {"definition": d})
    assert out["status"] == "error" and "invalid model" in out["message"]
    assert "pair" not in rt.teams_registry
