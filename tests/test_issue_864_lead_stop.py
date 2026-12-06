# Issue #864: teams.lead_stop vs a lead wedged on an in-flight member
# dispatch. Three fixes: the lead checks stop_requested right after a member
# run (no extra full member burn), lead_start accepts force=true to cancel a
# stuck lead, and lead_stop accepts force=true to cancel outright.
from __future__ import annotations

import asyncio
import json

import pytest

from agent_runtime.daemon_server import DaemonServer
from agent_runtime.team_lead import LeadStoppedError, TeamLead
from tests.test_issue_707_teams_dispatcher import _definition, _run, _runtime


@pytest.fixture
def daemon(tmp_path):
    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"), store_path=str(tmp_path / "store.db")
    )


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))


def _verdict(next_speaker="worker-a"):
    return {
        "is_request_satisfied": False,
        "is_in_loop": False,
        "is_progress_being_made": True,
        "next_speaker": next_speaker,
        "instruction_or_question": "continue",
        "reasons": {},
    }


class _StopAwareClient:
    # task ledger then verdicts; the hook flips stop_requested after the
    # first member dispatch, like an operator's teams.lead_stop mid-run.
    def __init__(self, hook):
        self.hook = hook
        self.calls = 0

    async def chat(self, model, messages, **kw):
        self.calls += 1
        if self.calls == 1:
            ledger = {
                "goal": "g",
                "facts": {"given": [], "to_look_up": [], "to_derive": [], "guesses": []},
                "plan": [{"step": "s1", "depends_on": []}],
                "replan_count": 0,
            }
            return type("R", (), {"content": json.dumps(ledger), "usage": {}})()
        return type("R", (), {"content": json.dumps(_verdict()), "usage": {}})()


class TestStopAfterMemberRun:
    async def test_no_second_dispatch_after_stop(self, daemon):
        rt, _client = _runtime()
        daemon._get_runtime = lambda: rt
        await _run(daemon, "teams.register", {"definition": _definition()})
        team_rt = rt.teams_registry["pair"]
        dispatches = []

        async def _member_run(member, task_id, brief, agent_fn):
            dispatches.append(member.name)
            if len(dispatches) == 1:
                lead = team_rt_lead[0]
                lead.stop_requested = True
            return type(
                "R",
                (),
                {
                    "subagent_id": "s",
                    "name": member.name,
                    "status": "completed",
                    "summary": "done",
                    "error": "",
                    "turns": 1,
                    "tokens_spent": 10,
                },
            )()

        team_rt_lead = []
        lead = TeamLead(team_rt, _StopAwareClient(None), agent_fn=None)
        team_rt_lead.append(lead)
        team_rt.run_member = _member_run
        with pytest.raises(LeadStoppedError):
            await lead.run("finish the goal")
        assert dispatches == ["worker-a"], "stop must prevent the next member burn"


class _BlockClient:
    async def chat(self, model, messages, **kw):
        await asyncio.sleep(3600)


class TestForceStartAndStop:
    async def _register(self, daemon):
        rt, _client = _runtime()
        daemon._get_runtime = lambda: rt
        daemon.mlx_client = _BlockClient()
        await _run(daemon, "teams.register", {"definition": _definition()})
        return rt

    async def test_lead_start_force_replaces_wedged_lead(self, daemon):
        await self._register(daemon)
        first = await _run(daemon, "teams.lead_start", {"team": "pair", "goal": "g"})
        assert first["status"] == "ok"
        again = await _run(daemon, "teams.lead_start", {"team": "pair", "goal": "g"})
        assert again["status"] == "error"
        assert "force" in again["message"]
        forced = await _run(
            daemon, "teams.lead_start", {"team": "pair", "goal": "g", "force": True}
        )
        assert forced["status"] == "ok", forced
        assert forced["lead_id"] != first["lead_id"]
        await asyncio.sleep(0.1)
        st = await _run(daemon, "teams.lead_status", {"team": "pair"})
        assert st["running"] is True
        assert st["lead_id"] == forced["lead_id"]
        await _run(daemon, "teams.lead_stop", {"team": "pair", "force": True})

    async def test_lead_stop_force_cancels_wedged_lead(self, daemon):
        await self._register(daemon)
        await _run(daemon, "teams.lead_start", {"team": "pair", "goal": "g"})
        stopped = await _run(daemon, "teams.lead_stop", {"team": "pair", "force": True})
        assert stopped["status"] == "ok"
        await asyncio.sleep(0.1)
        st = await _run(daemon, "teams.lead_status", {"team": "pair"})
        assert st["running"] is False, "cancelled lead must clear running"
        start = await _run(daemon, "teams.lead_start", {"team": "pair", "goal": "g"})
        assert start["status"] == "ok", "no daemon restart needed after forced stop"
        await _run(daemon, "teams.lead_stop", {"team": "pair", "force": True})
