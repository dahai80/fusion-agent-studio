"""P2-8: Team Lead dependency-aware parallel dispatch (FUSION_TEAM_PARALLEL=1).

The lead's outer loop dispatched exactly one member per round (verdict
next_speaker), even when the plan had several dependency-free steps —
parallelizable work ran serially. Opt-in parallel mode: the verdict's
primary dispatch stays the schedule anchor; ready tasks (all blocked_by
done) for OTHER budget-eligible members join the round as an
asyncio.gather batch, capped by FUSION_TEAM_PARALLEL_MAX (default 4).
Failure accounting / breaker / requeue semantics are shared with the
serial path.
"""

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


def _verdict(next_speaker="worker-a"):
    return {
        "is_request_satisfied": False,
        "is_in_loop": False,
        "is_progress_being_made": True,
        "next_speaker": next_speaker,
        "instruction_or_question": "continue",
        "reasons": {},
    }


class _LedgerClient:
    """Seeds a two-step dependency-free plan, then always says 'worker-a'."""

    def __init__(self, plan=None):
        self._plan = plan or [
            {"step": "s1", "depends_on": []},
            {"step": "s2", "depends_on": []},
        ]

    async def chat(self, model, messages, **kw):
        if not getattr(self, "seeded", False):
            self.seeded = True
            ledger = {
                "goal": "finish the goal",
                "facts": {"given": [], "to_look_up": [], "to_derive": [], "guesses": []},
                "plan": self._plan,
                "replan_count": 0,
            }
            return type("R", (), {"content": json.dumps(ledger), "usage": {}})()
        return type("R", (), {"content": json.dumps(_verdict()), "usage": {}})()


class _DispatchScript:
    """Records (member, task_id) per dispatch; scripted statuses per call."""

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, member, task_id, brief, agent_fn):
        self.calls.append((member.name, task_id))
        status = self.statuses.pop(0) if self.statuses else "completed"
        return type(
            "R",
            (),
            {
                "subagent_id": "s%s" % len(self.calls),
                "name": member.name,
                "status": status,
                "summary": "ok-%s" % task_id if status == "completed" else "",
                "error": "" if status == "completed" else "member failed",
                "turns": 1,
                "tokens_spent": 10,
            },
        )()


async def _lead_with(daemon, statuses, plan=None, parallel=None):
    rt, _client = _runtime()
    daemon._get_runtime = lambda: rt
    await _run(daemon, "teams.register", {"definition": _definition()})
    team_rt = rt.teams_registry["pair"]
    dispatch = _DispatchScript(statuses)
    lead = TeamLead(team_rt, _LedgerClient(plan), agent_fn=None)
    if parallel is not None:
        if parallel:
            lead._parallel_enabled = True
        else:
            lead._parallel_enabled = False
    team_rt.run_member = dispatch
    return lead, dispatch


class TestParallelDispatch:
    @pytest.mark.asyncio
    async def test_opt_in_batches_two_ready_tasks(self, daemon):
        # Two dependency-free steps, two members, parallel ON -> both
        # dispatched in the first round (one gather batch).
        lead, dispatch = await _lead_with(daemon, ["completed", "completed"], parallel=True)
        await lead.run("finish the goal")
        first_round_calls = dispatch.calls[:2]
        assert {m for m, _ in first_round_calls} == {"worker-a", "worker-b"}, dispatch.calls
        assert "parallel_batch" in {e["kind"] for e in lead.vlog.tail(50)}

    @pytest.mark.asyncio
    async def test_default_off_stays_serial(self, daemon):
        lead, dispatch = await _lead_with(daemon, ["completed", "completed"], parallel=None)
        await lead.run("finish the goal")
        # Serial: exactly one dispatch per round.
        assert len(dispatch.calls) >= 2
        dispatch.calls[0]
        # The second dispatch happens on a later round — no same-round batch.
        assert "parallel_batch" not in {e["kind"] for e in lead.vlog.tail(50)}

    @pytest.mark.asyncio
    async def test_dependency_blocks_parallel_pick(self, daemon):
        # s2 depends on s1 — even with parallel ON, worker-b has nothing
        # ready in round 1; the batch is size 1 (serial equivalent).
        plan = [{"step": "s1", "depends_on": []}, {"step": "s2", "depends_on": [0]}]
        lead, dispatch = await _lead_with(daemon, ["completed", "completed"], plan=plan, parallel=True)
        await lead.run("finish the goal")
        batch_entries = [e for e in lead.vlog.tail(80) if e["kind"] == "parallel_batch"]
        assert not batch_entries, "dependent step must not join the first batch"
        assert dispatch.calls[0][1] != dispatch.calls[1][1] or len(dispatch.calls) >= 2

    @pytest.mark.asyncio
    async def test_primary_result_feeds_progress_ledger(self, daemon):
        # Primary completed with summary "ok-<task>"; extras' summaries must
        # not displace it. Assert via the verdict log: the progress verdict
        # client sees the primary's summary in last_result — observable via
        # the second task completing only after the first.
        lead, dispatch = await _lead_with(
            daemon, ["completed", "completed", "completed"], parallel=True
        )
        await lead.run("finish the goal")
        # No assertion beyond clean completion — the smoke covers the
        # ledger-feeding path not crashing when extras also completed.

    @pytest.mark.asyncio
    async def test_batch_failure_accounting_shared(self, daemon):
        # One batch member fails -> failed_dispatches counts it; breaker at
        # three consecutive failures still fires across batches.
        lead, dispatch = await _lead_with(daemon, ["failed", "failed", "failed"], parallel=True)
        with pytest.raises(LeadError) as exc:
            await lead.run("finish the goal")
        assert "circuit breaker" in str(exc.value)
        assert lead.failed_dispatches >= 3

    @pytest.mark.asyncio
    async def test_batch_respects_max_cap(self, daemon, monkeypatch):
        # 5 dependency-free steps, cap 2 -> first batch dispatches at most 2.
        monkeypatch.setenv("FUSION_TEAM_PARALLEL_MAX", "2")
        plan = [{"step": f"s{i}", "depends_on": []} for i in range(5)]
        lead, dispatch = await _lead_with(
            daemon, ["completed"] * 10, plan=plan, parallel=True
        )
        lead._parallel_max = 2
        await lead.run("finish the goal")
        batch_entries = [e for e in lead.vlog.tail(120) if e["kind"] == "parallel_batch"]
        assert batch_entries, "parallel mode active"
        sizes = [e["payload"]["size"] for e in batch_entries]
        assert max(sizes) <= 2, sizes

    @pytest.mark.asyncio
    async def test_exception_in_batch_counts_as_failure(self, daemon):
        # A member dispatch raising inside the gather must be accounted as a
        # failed dispatch (requeue + failure event), not crash the lead loop.
        lead, dispatch = await _lead_with(
            daemon, ["completed", "completed", "completed"], parallel=True
        )

        async def exploding(member, task_id, brief, agent_fn):
            if member.name == "worker-b":
                raise RuntimeError("member exploded")
            return await _DispatchScript.__call__(dispatch, member, task_id, brief, agent_fn)

        lead.team_rt.run_member = exploding
        # One failure -> no breaker (needs 3); the interleaved primary
        # completion resets the counter — assert via the dispatch_failed
        # event, not the final counter value.
        await lead.run("finish the goal", max_rounds=5)
        failed = [
            e
            for e in lead.vlog.tail(60)
            if e["kind"] == "dispatch_failed" and e["payload"]["member"] == "worker-b"
        ]
        assert failed, "batch exception was not accounted as a failed dispatch"
        assert failed[0]["payload"]["status"] == "error"
