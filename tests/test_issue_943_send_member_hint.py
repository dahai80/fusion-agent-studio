# Issue #943: teams.send rejects a sender that is not in definition.members
# (e.g. the lead identity). The dispatcher must return a structured
# member_unknown payload that names the valid members so callers can
# self-correct instead of guessing.
from __future__ import annotations

import pytest

from agent_runtime.daemon_server import DaemonServer
from agent_runtime.kernel_wiring import build_kernel_orchestrator
from tests.test_issue_341_subagent import _make_parent
from tools.registry import ToolRegistry


async def _run(daemon, method, params=None):
    handler = daemon._get_handler(method)
    assert handler is not None, f"No handler for {method}"
    out = handler(params or {})
    if hasattr(out, "__await__"):
        return await out
    return out


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    # teams.register restores persisted teams from studio_home()/teams-state
    # before handling the request; a stale global "pair" team (written by a
    # previous suite run or another test file) makes register a no-op via
    # "team already registered" and the send calls then hit the stale roster.
    # Isolate the studio home like test_issue_945 does.
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))
    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"),
        store_path=str(tmp_path / "store.db"),
    )


def _definition():
    return {
        "name": "pair",
        "namespace_key": "team:pair",
        "lead_budget_tokens": 100000,
        "members": [
            {"name": "worker-a", "role": "does A", "budget_tokens": 40000},
            {"name": "worker-b", "role": "does B", "budget_tokens": 30000},
        ],
    }


def _runtime():
    rt, client = _make_parent(responses=[], tools=ToolRegistry())
    rt.kernel = {"orchestrator": build_kernel_orchestrator(rt)}
    return rt, client


async def _active(daemon):
    rt, _client = _runtime()
    daemon._get_runtime = lambda: rt
    await _run(daemon, "teams.register", {"definition": _definition()})
    return rt


@pytest.mark.asyncio
async def test_send_unknown_recipient_names_valid_members(daemon):
    await _active(daemon)
    res = await _run(
        daemon, "teams.send", {"team": "pair", "from": "worker-a", "to": "ghost", "body": "x"}
    )
    assert res["status"] == "error"
    assert res["reason_code"] == "member_unknown"
    assert res["valid_members"] == ["worker-a", "worker-b"]


@pytest.mark.asyncio
async def test_send_unknown_sender_names_valid_members(daemon):
    await _active(daemon)
    res = await _run(
        daemon, "teams.send", {"team": "pair", "from": "lead", "to": "worker-b", "body": "x"}
    )
    assert res["status"] == "error"
    assert res["reason_code"] == "member_unknown"
    assert res["valid_members"] == ["worker-a", "worker-b"]


@pytest.mark.asyncio
async def test_send_known_members_still_delivers(daemon):
    await _active(daemon)
    res = await _run(
        daemon,
        "teams.send",
        {"team": "pair", "from": "worker-a", "to": "worker-b", "body": "handoff"},
    )
    assert res["status"] == "ok"
    assert res["delivered"] is True
