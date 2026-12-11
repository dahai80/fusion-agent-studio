"""Issue #887: budget-exhausted member runs stay actionable.

Gap 1: a TOKEN_BUDGET_EXCEEDED stop used to return ok=True with
report_len=0 — the harness classified the dispatch as "capped", the lead
learned only "it failed", and partial work stayed invisible. A budget stop
now recovers a checkpoint report (reserve report turn, else a fixed
skeleton) and marks the run partial with a budget warning.

Gap 2: members at/over their budget_tokens are excluded from the lead's
verdict roster — a dispatch there is a guaranteed #859 gate rejection that
burns a verdict round and feeds the circuit breaker.
"""

from __future__ import annotations

import json

import pytest

from agent_runtime.context import AgentEventType
from agent_runtime.llm_gateway import LLMGateway, ModelConfig
from agent_runtime.runtime import AgentRuntime
from agent_runtime.subagent import SubAgentRunner, SubAgentSpec
from agent_runtime.team_lead import LeadError, TeamLead
from server.fusion_mlx_client import LLMResponse
from tests.test_issue_341_subagent import _make_parent
from tests.test_issue_707_teams_dispatcher import _definition, _run, _runtime
from tests.test_issue_866_lead_breaker import _LedgerClient, _verdict


def _heavy(content=""):
    return LLMResponse(
        content=content,
        tool_calls=[],
        usage={"prompt_tokens": 300, "completion_tokens": 100},
        finish_reason="stop",
    )


def _kernel_has_member_ledger() -> bool:
    # CI pins fusion-harness >=0.35.0,<0.42; TeamRuntime._member_spent (the
    # harness-side spend ledger the lead roster reads) only exists on newer
    # kernels. The product code feature-detects; these tests skip on 0.41.
    from fusion_harness.team_runtime import TeamRuntime

    return hasattr(TeamRuntime, "_member_spent")


_requires_member_ledger = pytest.mark.skipif(
    not _kernel_has_member_ledger(),
    reason="fusion-harness TeamRuntime lacks _member_spent (pre-0.42 pin)",
)


@pytest.fixture
def daemon(tmp_path):
    from agent_runtime.daemon_server import DaemonServer

    return DaemonServer(
        socket_path=str(tmp_path / "test.sock"), store_path=str(tmp_path / "store.db")
    )


class _DyingClient:
    # Serves one response, then fails — the reserve report turn cannot
    # recover, forcing the checkpoint skeleton path.
    def __init__(self, response):
        self._response = response
        self.calls = 0

    async def chat(self, model, messages, **kw):
        self.calls += 1
        if self.calls == 1:
            return self._response
        raise RuntimeError("gateway gone")


def _runner_parent(client):
    gw = LLMGateway()
    gw.set_default_client(client)
    gw.register_model(ModelConfig(name="test-model", provider="local", context_length=4096))
    from tools.registry import ToolRegistry

    return AgentRuntime(llm_gateway=gw, tool_registry=ToolRegistry())


class TestBudgetStopReport:
    @pytest.mark.asyncio
    async def test_budget_stop_reserve_turn_recovers_report(self):
        # Budget trips after the first (empty-text) turn; the reserve report
        # turn ("done" from the exhausted-responses stub) becomes the report.
        rt, _ = _make_parent([_heavy(content="")])
        runner = SubAgentRunner(rt)
        report = await runner.run(SubAgentSpec(name="b", task="t", budget_tokens=5))
        assert report.ok is True
        assert report.report.strip(), "budget stop must not return an empty report"
        assert report.partial is True
        assert "token budget" in report.warning
        exceeded = [e for e in runner.last_events if e.type == AgentEventType.TOKEN_BUDGET_EXCEEDED]
        assert exceeded

    @pytest.mark.asyncio
    async def test_budget_stop_skeleton_when_reserve_turn_fails(self):
        client = _DyingClient(_heavy(content=""))
        rt = _runner_parent(client)
        runner = SubAgentRunner(rt)
        report = await runner.run(SubAgentSpec(name="b", task="t", budget_tokens=5))
        assert report.ok is True
        assert report.report.startswith("[checkpoint] stopped by token budget")
        assert "0/5 tokens" in report.report
        assert report.partial is True
        assert report.turns >= 1

    @pytest.mark.asyncio
    async def test_clean_budget_stop_with_report_unchanged(self):
        # Budget trips after a final report was produced — report text is
        # kept as-is (existing #341 behavior, now with the budget warning).
        rt, _ = _make_parent([_heavy(content="final")])
        runner = SubAgentRunner(rt)
        report = await runner.run(SubAgentSpec(name="b", task="t", budget_tokens=5))
        assert report.ok is True
        assert report.report == "final"


def _ledger_client(prompts, verdict=None):
    verdict = verdict or _verdict()

    class _Capture:
        async def chat(self, model, messages, **kw):
            content = messages[0]["content"]
            prompts.append(content)
            if "Produce a task ledger" in content:
                ledger = {
                    "goal": "finish the goal",
                    "facts": {"given": [], "to_look_up": [], "to_derive": [], "guesses": []},
                    "plan": [{"step": "s1", "depends_on": []}],
                    "replan_count": 0,
                }
                return type("R", (), {"content": json.dumps(ledger), "usage": {}})()
            return type("R", (), {"content": json.dumps(verdict), "usage": {}})()

    return _Capture()


async def _lead_setup(daemon, spent):
    rt, _client = _runtime()
    daemon._get_runtime = lambda: rt
    await _run(daemon, "teams.register", {"definition": _definition()})
    team_rt = rt.teams_registry["pair"]
    for name, tokens in spent.items():
        team_rt._member_spent[name] = tokens
    return rt, team_rt


@_requires_member_ledger
class TestLeadRosterExcludesCapped:
    @pytest.mark.asyncio
    async def test_all_members_capped_stops_before_dispatch(self, daemon, tmp_path, monkeypatch):
        monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))
        rt, team_rt = await _lead_setup(daemon, {"worker-a": 40000, "worker-b": 30000})
        dispatch_calls = []

        async def agent_fn(*a, **kw):
            dispatch_calls.append(a)
            return None

        lead = TeamLead(team_rt, _LedgerClient(), agent_fn=agent_fn)
        with pytest.raises(LeadError) as exc:
            await lead.run("finish the goal")
        assert "at/over" in str(exc.value)
        assert not dispatch_calls, "no dispatch when every member is capped"
        board = {t.status for t in team_rt._tasks.values()}
        assert board == {"blocked"}

    @pytest.mark.asyncio
    async def test_capped_member_absent_from_verdict_roster(self, daemon, tmp_path, monkeypatch):
        monkeypatch.setenv("FUSION_AGENT_STUDIO_HOME", str(tmp_path / "home"))
        rt, team_rt = await _lead_setup(daemon, {"worker-a": 40000})
        prompts: list[str] = []
        completed = []

        async def agent_fn(member, task_id, brief, fn):
            completed.append(member.name)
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

        verdict = dict(_verdict(), next_speaker="worker-b")
        lead = TeamLead(team_rt, _ledger_client(prompts, verdict), agent_fn=agent_fn)
        team_rt.run_member = agent_fn
        await lead.run("finish the goal")
        verdict_prompts = [p for p in prompts if "next_speaker" in p]
        assert verdict_prompts, "progress verdict must have been called"
        assert "worker-b" in verdict_prompts[0]
        assert "worker-a" not in verdict_prompts[0].split("Member roles")[0], (
            "capped member must not appear in the roster line"
        )
        assert "worker-a: does A" not in verdict_prompts[0], (
            "capped member must not appear in the roles line"
        )
        assert completed and completed[0] == "worker-b"
