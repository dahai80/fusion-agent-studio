# Issue #859: member budget_tokens is a cumulative per-member dispatch
# ceiling across ALL runs, not a per-run cap. The dispatcher keeps a spend
# ledger, rejects dispatches at/over the cap with the typed budget_exhausted
# reason, reports budget_spent/budget_remaining in the payload, and resets
# the ledger on disband/re-register.
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_runtime.daemon_server import DaemonServer
from agent_runtime.reason_codes import classify_error
from tests.test_issue_707_teams_dispatcher import _brief, _definition, _run, _runtime


@pytest.fixture
def daemon(tmp_path):
    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"), store_path=str(tmp_path / "store.db")
    )


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))


def _fake_result(tokens: int) -> SimpleNamespace:
    return SimpleNamespace(
        subagent_id="s-1",
        name="worker-a",
        status="completed",
        summary="worker report",
        error="",
        turns=2,
        tokens_spent=tokens,
    )


async def _setup(daemon):
    rt, _client = _runtime()
    daemon._get_runtime = lambda: rt
    await _run(daemon, "teams.register", {"definition": _definition()})
    team_rt = rt.teams_registry["pair"]
    team_rt.run_member = lambda member, task_id, brief, agent_fn: _fake_result_coro(
        int(getattr(member, "_charge", 0) or 0)
    )
    return rt, team_rt


async def _fake_result_coro(tokens: int):
    return _fake_result(tokens)


class TestBudgetLedger:
    async def test_at_cap_dispatch_rejected_budget_exhausted(self, daemon):
        _, team_rt = await _setup(daemon)
        dispatcher = daemon._get_handler("teams.run_member").__self__
        dispatcher._spend_ledger()[("pair", "worker-a")] = 40000
        res = await _run(
            daemon,
            "teams.run_member",
            {"team": "pair", "member": "worker-a", "brief": _brief()},
        )
        assert res["status"] == "error"
        assert res["reason_code"] == "budget_exhausted"
        assert "re-register" in res["message"]

    async def test_over_cap_dispatch_rejected(self, daemon):
        _, team_rt = await _setup(daemon)
        dispatcher = daemon._get_handler("teams.run_member").__self__
        dispatcher._spend_ledger()[("pair", "worker-a")] = 40001
        res = await _run(
            daemon,
            "teams.run_member",
            {"team": "pair", "member": "worker-a", "brief": _brief()},
        )
        assert res["reason_code"] == "budget_exhausted"

    async def test_under_cap_dispatch_still_allowed(self, daemon):
        _, team_rt = await _setup(daemon)
        dispatcher = daemon._get_handler("teams.run_member").__self__
        dispatcher._spend_ledger()[("pair", "worker-a")] = 39999
        res = await _run(
            daemon,
            "teams.run_member",
            {"team": "pair", "member": "worker-a", "brief": _brief()},
        )
        assert res["status"] == "ok", res

    async def test_ledger_accumulates_across_dispatches(self, daemon):
        _, team_rt = await _setup(daemon)
        team_rt.run_member = lambda member, task_id, brief, agent_fn: _fake_result_coro(12000)
        first = await _run(
            daemon,
            "teams.run_member",
            {"team": "pair", "member": "worker-a", "brief": _brief()},
        )
        assert first["status"] == "ok", first
        assert first["result"]["budget_spent"] == 12000
        assert first["result"]["budget_remaining"] == 28000
        second = await _run(
            daemon,
            "teams.run_member",
            {"team": "pair", "member": "worker-a", "brief": _brief()},
        )
        assert second["result"]["budget_spent"] == 24000
        assert second["result"]["budget_remaining"] == 16000

    async def test_member_budget_floor_is_kernel_enforced(self):
        # budget_tokens=0 is unreachable by design: the kernel TeamMember
        # rejects non-positive budgets at construction, so the dispatcher's
        # `budget_tokens > 0` guard never sees a zero-budget member.
        import pytest as _pytest
        from fusion_harness.team import TeamDefError
        from fusion_harness.team_runtime import TeamMember

        with _pytest.raises(TeamDefError):
            TeamMember(name="x", role="r", budget_tokens=0)

    async def test_failed_run_charges_zero_not_crash(self, daemon):
        _, team_rt = await _setup(daemon)
        fail = _fake_result(0)
        fail.status = "failed"
        fail.error = "llm down"

        async def _fail(member, task_id, brief, agent_fn):
            return fail

        team_rt.run_member = _fail
        res = await _run(
            daemon,
            "teams.run_member",
            {"team": "pair", "member": "worker-a", "brief": _brief()},
        )
        assert res["status"] == "ok", res
        assert res["result"]["budget_spent"] == 0


class TestLedgerReset:
    async def test_disband_then_re_register_resets_spend(self, daemon):
        _, team_rt = await _setup(daemon)
        dispatcher = daemon._get_handler("teams.run_member").__self__
        dispatcher._spend_ledger()[("pair", "worker-a")] = 40000
        res = await _run(daemon, "teams.disband", {"team": "pair"})
        assert res["status"] == "ok", res
        assert dispatcher._spend_ledger() == {}
        rt2 = daemon._get_runtime()
        await _run(daemon, "teams.register", {"definition": _definition()})
        assert rt2.teams_registry["pair"].definition.name == "pair"
        team_rt2 = rt2.teams_registry["pair"]
        team_rt2.run_member = lambda member, task_id, brief, agent_fn: _fake_result_coro(1000)
        run = await _run(
            daemon,
            "teams.run_member",
            {"team": "pair", "member": "worker-a", "brief": _brief()},
        )
        assert run["status"] == "ok", run
        assert run["result"]["budget_spent"] == 1000, "spend must be reset, not carried over"


class TestReasonCodeMapping:
    def test_member_budget_exhausted_maps_to_budget_exhausted(self):
        from agent_runtime.dispatchers.teams import MemberBudgetExhausted

        assert classify_error(MemberBudgetExhausted("cap")) == "budget_exhausted"
