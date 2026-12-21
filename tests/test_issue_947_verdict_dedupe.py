# Issue #947: lead verdict loop re-creates the same plan steps every
# round. Before this fix, _create_tasks_from_plan() unconditionally
# called team_rt.add_task() for every step in the verdict's plan, so a
# re-stated remaining plan produced fresh task ids and the board grew
# without bound (observed 16 -> 43 -> 65 in one chain).
#
# Fix is deterministic: fingerprint each step's (normalized text,
# assignee_hint) and match against existing non-done tasks. Reused ids
# are returned so depends_on edges stay stable; only genuinely new
# steps insert.
from __future__ import annotations

import json

import pytest

from agent_runtime.daemon_server import DaemonServer
from agent_runtime.team_lead import TeamLead
from tests.test_issue_707_teams_dispatcher import _definition, _runtime


class FakeResp:
    def __init__(self, content, usage=None):
        self.content = content
        self.usage = usage or {}


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def chat(self, model="", messages=None, **kwargs):
        self.calls.append((messages or [{}])[0].get("content", ""))
        if self.replies:
            r = self.replies.pop(0)
            return r if isinstance(r, FakeResp) else FakeResp(r)
        return FakeResp("{}")


def _ledger(steps, replan_count=0):
    return json.dumps(
        {
            "goal": "produce the pair report",
            "facts": {"given": [], "to_look_up": [], "to_derive": [], "guesses": []},
            "plan": steps,
            "replan_count": replan_count,
        }
    )


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))


@pytest.fixture
def daemon(tmp_path):
    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"), store_path=str(tmp_path / "store.db")
    )


async def _lead(daemon, replies=None):
    from tests.test_issue_707_teams_dispatcher import _run as _run_rpc

    rt, _client = _runtime()
    daemon._get_runtime = lambda: rt
    await _run_rpc(daemon, "teams.register", {"definition": _definition()})
    team_rt = rt.teams_registry["pair"]

    async def agent_fn(spec, session):
        return "member did the work"

    lead = TeamLead(team_rt, FakeClient(replies or []), agent_fn, playbook_store=None)
    return rt, team_rt, lead


async def test_repeat_plan_does_not_duplicate_tasks(daemon):
    # Same plan applied twice -> board keeps the original ids, no growth.
    steps = [
        {"step": "collect sources", "assignee_hint": "worker-a", "depends_on": []},
        {"step": "write summary", "assignee_hint": "worker-b", "depends_on": [0]},
    ]
    _rt, team_rt, lead = await _lead(daemon)
    ledger = json.loads(_ledger(steps))
    first = lead._create_tasks_from_plan(ledger)
    assert len(team_rt._tasks) == 2
    second = lead._create_tasks_from_plan(ledger)
    assert len(team_rt._tasks) == 2, "re-stating the plan must not add rows"
    assert second == first, "ids must be reused so depends_on stays stable"
    assert team_rt._tasks[second[1]].blocked_by == [second[0]]


async def test_partial_overlap_only_inserts_new_steps(daemon):
    _rt, team_rt, lead = await _lead(daemon)
    steps_a = [
        {"step": "collect sources", "assignee_hint": "worker-a", "depends_on": []},
        {"step": "write summary", "assignee_hint": "worker-b", "depends_on": [0]},
    ]
    lead._create_tasks_from_plan(json.loads(_ledger(steps_a)))
    assert len(team_rt._tasks) == 2
    steps_b = [
        {"step": "collect sources", "assignee_hint": "worker-a", "depends_on": []},
        {"step": "write summary", "assignee_hint": "worker-b", "depends_on": [0]},
        {"step": "publish", "assignee_hint": "worker-b", "depends_on": [1]},
    ]
    ids = lead._create_tasks_from_plan(json.loads(_ledger(steps_b)))
    assert len(team_rt._tasks) == 3, "only the new step is inserted"
    assert len(ids) == 3
    assert team_rt._tasks[ids[2]].title == "publish"
    assert team_rt._tasks[ids[2]].blocked_by == [ids[1]]


async def test_whitespace_and_case_variations_dedupe(daemon):
    _rt, team_rt, lead = await _lead(daemon)
    steps_a = [{"step": "Collect Sources", "assignee_hint": "worker-a", "depends_on": []}]
    lead._create_tasks_from_plan(json.loads(_ledger(steps_a)))
    steps_b = [{"step": "  collect   sources  ", "assignee_hint": "worker-a", "depends_on": []}]
    ids = lead._create_tasks_from_plan(json.loads(_ledger(steps_b)))
    assert len(team_rt._tasks) == 1
    assert len(ids) == 1


async def test_done_tasks_do_not_block_new_work(daemon):
    # A finished step with the same text as a future step must not be
    # matched — the lead may legitimately need to redo the work.
    _rt, team_rt, lead = await _lead(daemon)
    steps = [{"step": "run smoke", "assignee_hint": "worker-a", "depends_on": []}]
    first = lead._create_tasks_from_plan(json.loads(_ledger(steps)))
    team_rt._tasks[first[0]].status = "done"
    second = lead._create_tasks_from_plan(json.loads(_ledger(steps)))
    assert len(team_rt._tasks) == 2, "done tasks are not dedupe targets"
    assert second[0] != first[0]


async def test_distinct_assignee_hint_creates_distinct_task(daemon):
    # Same text routed to a different member is genuinely different work
    # (the assignee_hint is part of the fingerprint).
    _rt, team_rt, lead = await _lead(daemon)
    steps_a = [{"step": "review", "assignee_hint": "worker-a", "depends_on": []}]
    lead._create_tasks_from_plan(json.loads(_ledger(steps_a)))
    steps_b = [{"step": "review", "assignee_hint": "worker-b", "depends_on": []}]
    ids = lead._create_tasks_from_plan(json.loads(_ledger(steps_b)))
    assert len(team_rt._tasks) == 2
    assert team_rt._tasks[ids[0]].assignee == "worker-b"


async def test_blocked_by_edges_repoint_to_reused_ids(daemon):
    # If round 1 created A->B and round 2 re-states the same plan, B's
    # blocked_by must still point at the (reused) A id, not a fresh row.
    _rt, team_rt, lead = await _lead(daemon)
    steps = [
        {"step": "stage 1", "assignee_hint": "worker-a", "depends_on": []},
        {"step": "stage 2", "assignee_hint": "worker-b", "depends_on": [0]},
    ]
    lead._create_tasks_from_plan(json.loads(_ledger(steps)))
    ids2 = lead._create_tasks_from_plan(json.loads(_ledger(steps)))
    assert team_rt._tasks[ids2[1]].blocked_by == [ids2[0]]
