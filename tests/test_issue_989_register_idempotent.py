# Issue #989: teams.register must be idempotent (declare-once). Re-registering
# the same definition returns ok without resetting durable team state; a changed
# definition surfaces a field-level diff instead of silently keeping or
# replacing the live team.
from __future__ import annotations

import pytest

from agent_runtime.daemon_server import DaemonServer
from tests.test_issue_707_teams_dispatcher import _definition, _run


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))


def _daemon(tmp_path, name):
    return DaemonServer(
        socket_path=str(tmp_path / f"{name}.sock"), store_path=str(tmp_path / f"{name}.db")
    )


class TestIdempotentRegister:
    async def test_same_definition_re_register_is_ok(self, tmp_path):
        daemon = _daemon(tmp_path, "a")
        first = await _run(daemon, "teams.register", {"definition": _definition()})
        assert first["status"] == "ok", first
        second = await _run(daemon, "teams.register", {"definition": _definition()})
        assert second["status"] == "ok", second
        assert second["name"] == "pair"
        assert second.get("reregistered") is True
        assert second["state_dir"] == first["state_dir"]

    async def test_re_register_does_not_reset_spend_or_tasks(self, tmp_path):
        daemon = _daemon(tmp_path, "a")
        await _run(daemon, "teams.register", {"definition": _definition()})
        dispatcher = daemon._get_handler("teams.spend").__self__
        ledger = dispatcher._spend_ledger()
        ledger[("pair", "worker-a")] = 4321
        task = await _run(daemon, "teams.add_task", {"team": "pair", "title": "keep me"})
        await _run(daemon, "teams.register", {"definition": _definition()})
        assert dispatcher._spend_ledger()[("pair", "worker-a")] == 4321
        res = await _run(daemon, "teams.status", {"team": "pair"})
        assert res["status"] == "ok", res
        team_rt = daemon._get_runtime().teams_registry["pair"]
        assert task["task_id"] in team_rt._tasks

    async def test_re_register_with_reordered_members_is_idempotent(self, tmp_path):
        daemon = _daemon(tmp_path, "a")
        await _run(daemon, "teams.register", {"definition": _definition()})
        flipped = _definition()
        flipped["members"] = list(reversed(flipped["members"]))
        res = await _run(daemon, "teams.register", {"definition": flipped})
        assert res["status"] == "ok", res
        assert res.get("reregistered") is True


class TestDefinitionDrift:
    async def test_changed_definition_surfaces_diff_and_keeps_live_team(self, tmp_path):
        daemon = _daemon(tmp_path, "a")
        await _run(daemon, "teams.register", {"definition": _definition()})
        changed = _definition()
        changed["lead_budget_tokens"] = 55555
        changed["members"] = changed["members"] + [
            {"name": "worker-c", "role": "does C", "budget_tokens": 10000}
        ]
        res = await _run(daemon, "teams.register", {"definition": changed})
        assert res["status"] == "error", res
        assert res["reason_code"] == "teams_definition_changed", res
        fields = {entry.split(":", 1)[0] for entry in res["diff"]}
        assert "lead_budget_tokens" in fields, res["diff"]
        assert "members" in fields, res["diff"]
        team_rt = daemon._get_runtime().teams_registry["pair"]
        assert [m.name for m in team_rt.definition.members] == ["worker-a", "worker-b"]
        assert team_rt.definition.lead_budget_tokens == 100000

    async def test_drift_does_not_touch_persisted_snapshot(self, tmp_path):
        import json

        from agent_runtime.paths import studio_home

        daemon = _daemon(tmp_path, "a")
        await _run(daemon, "teams.register", {"definition": _definition()})
        changed = _definition()
        changed["max_depth"] = 3
        res = await _run(daemon, "teams.register", {"definition": changed})
        assert res["status"] == "error", res

        saved = json.loads(
            (studio_home() / "teams-state" / "pair" / "definition.json").read_text()
        )
        assert saved.get("max_depth") in (None, 0, 1)


class TestRestartDeclareOnce:
    async def test_register_after_restart_is_idempotent(self, tmp_path):
        daemon = _daemon(tmp_path, "a")
        first = await _run(daemon, "teams.register", {"definition": _definition()})
        assert first["status"] == "ok", first
        fresh = _daemon(tmp_path, "b")
        res = await _run(fresh, "teams.register", {"definition": _definition()})
        assert res["status"] == "ok", res
        assert res.get("reregistered") is True
        assert res["name"] == "pair"
