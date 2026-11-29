"""teams.run_member token accounting (issue #826).

Tests: make_studio_agent_fn charges the harness SubagentSession with the
studio SubAgentReport.tokens_used so SubagentResult.tokens_spent reflects
real spend; SubAgentReport carries prompt/completion breakdown.
"""

import os
import sys
from dataclasses import dataclass, field

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fusion_harness.subagent import SubagentRunner, SubagentSession, SubagentSpec

from agent_runtime.kernel_wiring import make_studio_agent_fn
from agent_runtime.subagent import SubAgentReport


@dataclass
class _FakeSpec:
    name: str = "member-1"
    prompt: str = "do work"
    tool_allowlist: list = field(default_factory=list)
    permission_mode: str = "default"
    max_turns: int = 8
    budget_tokens: int = 5000
    metadata: dict = field(default_factory=dict)


class _FakeStudioRunner:
    def __init__(self, report):
        self.report = report
        self.ran = False

    async def run(self, sspec):
        self.ran = True
        return self.report


class _FakeRuntime:
    def __init__(self, runner):
        self.subagent_runner = runner


def _session(spec):
    return SubagentSession(
        subagent_id="sub-1",
        spec=spec,
        allowed_tools=frozenset(),
        permission_mode=spec.permission_mode,
        budget_tokens=spec.budget_tokens,
        max_turns=spec.max_turns,
    )


def _report(tokens=123, prompt=100, completion=23):
    return SubAgentReport(
        name="member-1",
        ok=True,
        report="done",
        turns=2,
        tokens_used=tokens,
        prompt_tokens=prompt,
        completion_tokens=completion,
    )


class TestAgentFnCharge:
    async def test_session_charged_with_report_tokens(self):
        runner = _FakeStudioRunner(_report(tokens=123))
        agent_fn = make_studio_agent_fn(_FakeRuntime(runner))
        kspec = SubagentSpec(name="member-1", prompt="do work")
        session = _session(kspec)
        out = await agent_fn(kspec, session)
        assert out == "done"
        assert session.tokens_spent == 123

    async def test_zero_tokens_no_charge_no_turn(self):
        runner = _FakeStudioRunner(_report(tokens=0))
        agent_fn = make_studio_agent_fn(_FakeRuntime(runner))
        kspec = SubagentSpec(name="member-1", prompt="do work")
        session = _session(kspec)
        await agent_fn(kspec, session)
        assert session.tokens_spent == 0
        assert session.turns == 0

    async def test_budget_cap_binds_after_charge(self):
        runner = _FakeStudioRunner(_report(tokens=9999))
        agent_fn = make_studio_agent_fn(_FakeRuntime(runner))
        kspec = SubagentSpec(name="member-1", prompt="do work", budget_tokens=100)
        session = _session(kspec)
        await agent_fn(kspec, session)
        assert session.tokens_spent == 9999
        assert "budget_exceeded" in session.violations


class TestHarnessResultTokens:
    async def test_run_result_tokens_spent_positive(self):
        # Regression per issue #826: result.tokens_spent > 0 after a member
        # run whose studio report carried nonzero tokens_used.
        runner = _FakeStudioRunner(_report(tokens=321))
        agent_fn = make_studio_agent_fn(_FakeRuntime(runner))
        kspec = SubagentSpec(name="member-1", prompt="do work")
        result = await SubagentRunner().run(kspec, agent_fn)
        assert result.tokens_spent == 321
        assert result.status == "completed"


class TestReportUsageBreakdown:
    def test_to_dict_carries_breakdown(self):
        d = _report().to_dict()
        assert d["prompt_tokens"] == 100
        assert d["completion_tokens"] == 23

    def test_from_dict_roundtrip(self):
        d = _report().to_dict()
        r = SubAgentReport.from_dict(d)
        assert r.tokens_used == 123
        assert r.prompt_tokens == 100
        assert r.completion_tokens == 23
