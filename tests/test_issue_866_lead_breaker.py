# Issue #866 follow-up: lead circuit breaker. A member that fails/caps
# without progress used to be re-dispatched immediately — a zero-progress
# attempt burned 410k tokens and the lead re-dispatched within seconds.
# Three consecutive non-completed dispatches stop the lead visibly; a
# completed dispatch resets the counter (interleaved progress = not a loop).
from __future__ import annotations

import json

import pytest

from agent_runtime.daemon_server import DaemonServer
from agent_runtime.team_lead import LeadError, TeamLead
from tests.test_issue_707_teams_dispatcher import _definition, _run, _runtime


@pytest.fixture
def daemon(tmp_path):
    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"), store_path=str(tmp_path / "store.db")
    )


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))


def _verdict():
    return {
        "is_request_satisfied": False,
        "is_in_loop": False,
        "is_progress_being_made": True,
        "next_speaker": "worker-a",
        "instruction_or_question": "continue",
        "reasons": {},
    }


class _LedgerClient:
    async def chat(self, model, messages, **kw):
        if not getattr(self, "seeded", False):
            self.seeded = True
            ledger = {
                "goal": "finish the goal",
                "facts": {"given": [], "to_look_up": [], "to_derive": [], "guesses": []},
                "plan": [{"step": "s1", "depends_on": []}, {"step": "s2", "depends_on": []}],
                "replan_count": 0,
            }
            return type("R", (), {"content": json.dumps(ledger), "usage": {}})()
        return type("R", (), {"content": json.dumps(_verdict()), "usage": {}})()


class _DispatchScript:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.count = 0

    async def __call__(self, member, task_id, brief, agent_fn):
        self.count += 1
        status = self.statuses.pop(0) if self.statuses else "failed"
        return type(
            "R",
            (),
            {
                "subagent_id": "s%d" % self.count,
                "name": member.name,
                "status": status,
                "summary": "ok" if status == "completed" else "",
                "error": "" if status == "completed" else "token budget exceeded",
                "turns": 1,
                "tokens_spent": 10,
            },
        )()


async def _lead_with(daemon, statuses):
    rt, _client = _runtime()
    daemon._get_runtime = lambda: rt
    await _run(daemon, "teams.register", {"definition": _definition()})
    team_rt = rt.teams_registry["pair"]
    dispatch = _DispatchScript(statuses)
    lead = TeamLead(team_rt, _LedgerClient(), agent_fn=None)
    team_rt.run_member = dispatch
    return lead, dispatch


class TestLeadCircuitBreaker:
    async def test_three_consecutive_failures_stop_lead(self, daemon):
        lead, dispatch = await _lead_with(daemon, ["failed", "capped", "failed"])
        with pytest.raises(LeadError) as exc:
            await lead.run("finish the goal")
        assert "circuit breaker" in str(exc.value)
        assert dispatch.count == 3, "stop at the third failure, no fourth burn"

    async def test_interleaved_completion_resets_counter(self, daemon):
        lead, dispatch = await _lead_with(
            daemon, ["failed", "capped", "completed", "failed", "capped", "failed"]
        )
        with pytest.raises(LeadError):
            await lead.run("finish the goal")
        assert dispatch.count == 6, "completions reset the counter — no early stop"

    async def test_all_completed_never_trips(self, daemon):
        lead, dispatch = await _lead_with(daemon, ["completed", "completed"])
        # Completed dispatches satisfy the board — the lead finishes normally
        # (no LeadError). Counter stays 0 throughout.
        await lead.run("finish the goal")
        assert lead.failed_dispatches == 0
        assert dispatch.count >= 1
