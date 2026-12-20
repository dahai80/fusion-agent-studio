# Issue #945: operator identities registered via team.roster_register must
# be addressable through teams.* (inbox, inbox_typed, inbox_respond, send)
# even though they are not definition.members. Repo-side overlay: the
# roster capability set decides operator-ness; delivery uses the same
# kernel mailbox storage so messages persist and survive restarts.
from __future__ import annotations

import pytest

from agent_runtime.daemon_server import DaemonServer
from tests.test_issue_707_teams_dispatcher import _definition, _run


async def _call(daemon, method, params=None):
    return await _run(daemon, method, params or {})


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))


@pytest.fixture
def daemon(tmp_path):
    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"), store_path=str(tmp_path / "store.db")
    )


async def _active(daemon):
    from tests.test_issue_707_teams_dispatcher import _runtime

    rt, _client = _runtime()
    daemon._get_runtime = lambda: rt
    await _call(daemon, "teams.register", {"definition": _definition()})
    return rt


async def _register_operator(daemon, agent_id="console"):
    res = await _call(
        daemon,
        "team.roster_register",
        {"agent_id": agent_id, "name": agent_id, "team": "pair", "capabilities": ["operator"]},
    )
    return res


async def test_operator_inbox_readable_after_roster_register(daemon):
    await _active(daemon)
    res = await _register_operator(daemon)
    assert res.get("ok") or res.get("status") == "ok", res
    inbox = await _call(daemon, "teams.inbox", {"team": "pair", "member": "console"})
    assert inbox["status"] == "ok", inbox
    assert inbox["messages"] == []


async def test_member_to_operator_send_and_inbox(daemon):
    await _active(daemon)
    await _register_operator(daemon)
    sent = await _call(
        daemon,
        "teams.send",
        {"team": "pair", "from": "worker-a", "to": "console", "body": "plan approval"},
    )
    assert sent["status"] == "ok", sent
    assert sent["delivered"] is True
    inbox = await _call(daemon, "teams.inbox", {"team": "pair", "member": "console"})
    assert inbox["status"] == "ok", inbox
    assert len(inbox["messages"]) == 1
    assert inbox["messages"][0]["body"] == "plan approval"


async def test_operator_to_member_send(daemon):
    await _active(daemon)
    await _register_operator(daemon)
    sent = await _call(
        daemon,
        "teams.send",
        {"team": "pair", "from": "console", "to": "worker-a", "body": "operator note"},
    )
    assert sent["status"] == "ok", sent
    inbox = await _call(daemon, "teams.inbox", {"team": "pair", "member": "worker-a"})
    assert inbox["status"] == "ok", inbox
    assert any(m["body"] == "operator note" for m in inbox["messages"])


async def test_operator_typed_inbox_and_respond(daemon):
    await _active(daemon)
    await _register_operator(daemon)
    sent = await _call(
        daemon,
        "teams.send",
        {
            "team": "pair",
            "from": "worker-a",
            "to": "console",
            "type": "plan_approval",
            "body": "approve the plan?",
        },
    )
    assert sent["status"] == "ok", sent
    msg_id = sent["msg_id"]
    typed = await _call(
        daemon, "teams.inbox_typed", {"team": "pair", "member": "console"}
    )
    assert typed["status"] == "ok", typed
    assert len(typed["messages"]) == 1
    assert typed["messages"][0]["kind"] == "plan_approval"
    assert typed["messages"][0]["answered"] is False
    res = await _call(
        daemon,
        "teams.inbox_respond",
        {"team": "pair", "member": "console", "message_id": msg_id, "decision": "approve"},
    )
    assert res["status"] == "ok", res
    sender_inbox = await _call(
        daemon, "teams.inbox", {"team": "pair", "member": "worker-a"}
    )
    assert any(
        m.get("reply_to") == msg_id and m.get("body") == "approved"
        for m in sender_inbox["messages"]
    )


async def test_unknown_identity_still_rejected(daemon):
    await _active(daemon)
    inbox = await _call(daemon, "teams.inbox", {"team": "pair", "member": "ghost"})
    assert inbox["status"] == "error"
    assert inbox["reason_code"] == "member_unknown"


async def test_non_operator_roster_identity_not_addressable(daemon):
    await _active(daemon)
    await _call(
        daemon,
        "team.roster_register",
        {"agent_id": "helper", "name": "helper", "team": "pair", "capabilities": ["code"]},
    )
    inbox = await _call(daemon, "teams.inbox", {"team": "pair", "member": "helper"})
    assert inbox["status"] == "error"
    assert inbox["reason_code"] == "member_unknown"


async def test_operator_inbox_survives_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))
    from tests.test_issue_707_teams_dispatcher import _runtime

    daemon = DaemonServer(
        socket_path=str(tmp_path / "a.sock"), store_path=str(tmp_path / "a.db")
    )
    rt, _c = _runtime()
    daemon._get_runtime = lambda: rt
    await _call(daemon, "teams.register", {"definition": _definition()})
    await _register_operator(daemon)
    sent = await _call(
        daemon,
        "teams.send",
        {"team": "pair", "from": "worker-a", "to": "console", "body": "persisted"},
    )
    assert sent["status"] == "ok", sent

    fresh = DaemonServer(
        socket_path=str(tmp_path / "b.sock"), store_path=str(tmp_path / "b.db")
    )
    rt2, _c2 = _runtime()
    fresh._get_runtime = lambda: rt2
    await _call(fresh, "teams.list", {})
    await _register_operator(fresh)
    inbox = await _call(fresh, "teams.inbox", {"team": "pair", "member": "console"})
    assert inbox["status"] == "ok", inbox
    assert any(m["body"] == "persisted" for m in inbox["messages"])
