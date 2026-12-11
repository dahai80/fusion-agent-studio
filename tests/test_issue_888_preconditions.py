"""Issue #888: deterministic task preconditions gate dispatches.

Task-brief branches like "if the host is busy, defer" are enforced by
nothing — the member model burns its whole budget polling a busy host. The
probe decision (port_free) is deterministic, so the harness evaluates it
before the member ever sees the prompt; a failed precondition defers the
dispatch (no run, no charge, optional wakeup rule) on both the RPC path
(teams.run_member) and the lead path (task.metadata preconditions).
"""

from __future__ import annotations

import json
import socket
import time

import pytest

from agent_runtime.daemon_server import DaemonServer
from agent_runtime.team_lead import TeamLead
from tests.test_issue_707_teams_dispatcher import _brief, _definition, _run, _runtime


@pytest.fixture
def daemon(tmp_path):
    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"), store_path=str(tmp_path / "store.db")
    )


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def busy_port():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    yield srv.getsockname()[1]
    srv.close()


def _preconditions(port):
    return [{"kind": "port_free", "port": port, "on_fail": "defer"}]


async def _setup(daemon):
    rt, _client = _runtime()
    daemon._get_runtime = lambda: rt
    await _run(daemon, "teams.register", {"definition": _definition()})
    return rt


class TestDispatcherPreconditions:
    @pytest.mark.asyncio
    async def test_busy_port_defers_without_dispatch_or_charge(self, daemon, busy_port):
        rt = await _setup(daemon)
        team_rt = rt.teams_registry["pair"]
        task_id = await _run(
            daemon, "teams.add_task", {"team": "pair", "title": "validate"}
        )
        task_id = task_id["task_id"]
        res = await _run(
            daemon,
            "teams.run_member",
            {
                "team": "pair",
                "member": "worker-a",
                "task_id": task_id,
                "brief": {"objective": "validate", "token_budget": 1000},
                "preconditions": _preconditions(busy_port),
            },
        )
        assert res["status"] == "deferred"
        assert res["reason_code"] == "precondition_failed"
        assert str(busy_port) in res["detail"]
        assert res["wakeup"] is None
        # Version-independent not-charged check: the dispatcher ledger is
        # what run_member charges; harness member_spend() only exists on
        # kernels newer than the 0.41 PyPI pin.
        dispatcher = daemon._get_handler("teams.spend").__self__
        assert dispatcher._spend_ledger().get(("pair", "worker-a"), 0) == 0, (
            "deferred dispatch must not charge"
        )
        if hasattr(team_rt, "member_spend"):
            assert team_rt.member_spend().get("worker-a", 0) == 0, (
                "deferred dispatch must not charge"
            )
        task = team_rt._tasks[task_id]
        assert task.status == "todo", "deferred task stays pickable"

    @pytest.mark.asyncio
    async def test_defer_schedules_wakeup_rule(self, daemon, busy_port):
        rt = await _setup(daemon)
        team_rt = rt.teams_registry["pair"]
        task_id = (await _run(daemon, "teams.add_task", {"team": "pair", "title": "t"}))["task_id"]
        rule = {"kind": "at", "at": time.time() + 3600}
        res = await _run(
            daemon,
            "teams.run_member",
            {
                "team": "pair",
                "member": "worker-a",
                "task_id": task_id,
                "brief": {"objective": "validate", "token_budget": 1000},
                "preconditions": _preconditions(busy_port),
                "wakeup": rule,
            },
        )
        assert res["status"] == "deferred"
        assert res["wakeup"] and res["wakeup"]["wake_id"]
        stored = team_rt._tasks[task_id].metadata["wakeups"]
        assert stored and stored[0]["kind"] == "at"

    @pytest.mark.asyncio
    async def test_wakeup_without_task_id_fails_visibly(self, daemon, busy_port):
        await _setup(daemon)
        res = await _run(
            daemon,
            "teams.run_member",
            {
                "team": "pair",
                "member": "worker-a",
                "brief": {"objective": "validate", "token_budget": 1000},
                "preconditions": _preconditions(busy_port),
                "wakeup": {"kind": "at", "at": time.time() + 60},
            },
        )
        assert res["status"] == "error"

    @pytest.mark.asyncio
    async def test_free_port_dispatches_normally(self, daemon):
        await _setup(daemon)
        task_id = (await _run(daemon, "teams.add_task", {"team": "pair", "title": "t"}))["task_id"]
        brief = _brief(objective="say done", token_budget=1000)
        res = await _run(
            daemon,
            "teams.run_member",
            {
                "team": "pair",
                "member": "worker-b",
                "task_id": task_id,
                "brief": brief,
                "preconditions": _preconditions(_free_port()),
            },
        )
        assert res["status"] == "ok", res
        assert res["result"]["status"] in ("completed", "capped", "failed")

    @pytest.mark.asyncio
    async def test_unknown_kind_fails_visibly(self, daemon):
        await _setup(daemon)
        res = await _run(
            daemon,
            "teams.run_member",
            {
                "team": "pair",
                "member": "worker-a",
                "brief": {"objective": "validate", "token_budget": 1000},
                "preconditions": [{"kind": "crystal_ball"}],
            },
        )
        assert res["status"] == "error"
        assert "crystal_ball" in res.get("message", "")

    @pytest.mark.asyncio
    async def test_unsupported_on_fail_fails_visibly(self, daemon):
        await _setup(daemon)
        res = await _run(
            daemon,
            "teams.run_member",
            {
                "team": "pair",
                "member": "worker-a",
                "brief": {"objective": "validate", "token_budget": 1000},
                "preconditions": [
                    {"kind": "port_free", "port": _free_port(), "on_fail": "explode"}
                ],
            },
        )
        assert res["status"] == "error"
        assert "explode" in res.get("message", "")


class TestLeadPreconditions:
    @pytest.mark.asyncio
    async def test_busy_task_precondition_defers_dispatch(self, daemon, tmp_path, monkeypatch, busy_port):
        monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))
        rt, _client = _runtime()
        daemon._get_runtime = lambda: rt
        await _run(daemon, "teams.register", {"definition": _definition()})
        team_rt = rt.teams_registry["pair"]
        dispatch_calls = []

        async def run_member(member, task_id, brief, agent_fn):
            dispatch_calls.append(member.name)
            return type(
                "R",
                (),
                {
                    "subagent_id": "s1",
                    "name": member.name,
                    "status": "completed",
                    "summary": "did it",
                    "error": "",
                    "turns": 1,
                    "tokens_spent": 10,
                },
            )()

        team_rt.run_member = run_member
        from fusion_harness.team_runtime import TeamTask

        task = TeamTask(
            title="quiet-window validation",
            detail="lead plan step",
            assignee="worker-a",
            metadata={"preconditions": _preconditions(busy_port)},
        )
        team_rt.add_task(task)
        prompts: list[str] = []

        class _Client:
            async def chat(self, model, messages, **kw):
                prompts.append(messages[0]["content"])
                if "Produce a task ledger" in messages[0]["content"]:
                    ledger = {
                        "goal": "finish the goal",
                        "facts": {"given": [], "to_look_up": [], "to_derive": [], "guesses": []},
                        "plan": [
                            {
                                "step": "extra plan step",
                                "assignee_hint": "worker-a",
                                "depends_on": [],
                            }
                        ],
                        "replan_count": 0,
                    }
                    return type("R", (), {"content": json.dumps(ledger), "usage": {}})()
                verdict = {
                    "is_request_satisfied": False,
                    "is_in_loop": False,
                    "is_progress_being_made": True,
                    "next_speaker": "worker-a",
                    "instruction_or_question": "continue",
                    "reasons": {},
                }
                return type("R", (), {"content": json.dumps(verdict), "usage": {}})()

        lead = TeamLead(team_rt, _Client(), agent_fn=None)
        with pytest.raises(Exception) as exc:
            await lead.run("finish the goal", max_rounds=1)
        assert "max_rounds" in str(exc.value)
        assert not dispatch_calls, "deferred precondition must never reach run_member"
        assert task.status == "todo", "deferred task stays pickable"
        deferred = [
            row for row in lead.vlog.tail(20) if row["kind"] == "dispatch_deferred"
        ]
        assert deferred, "deferral must be visible in the verdict log"
        assert str(busy_port) in deferred[-1]["payload"]["detail"]
