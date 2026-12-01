"""teams.run_member failure attribution (issue #835).

Tests: make_studio_agent_fn raises when the studio SubAgentReport.ok is
false, so the kernel SubagentRunner marks the attempt status="failed" and
teams.run_member surfaces the failure instead of returning the error text
as a completed-run summary.
"""

import os
import sys
from dataclasses import dataclass, field

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import logging

import pytest
from fusion_harness.subagent import SubagentRunner, SubagentSession, SubagentSpec

from agent_runtime.kernel_wiring import make_studio_agent_fn
from agent_runtime.subagent import SubAgentReport

logger = logging.getLogger(__name__)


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

    async def run(self, sspec):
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


def _report(ok=True, report_text="done", error=None):
    return SubAgentReport(
        name="member-1",
        ok=ok,
        report=report_text,
        turns=2,
        tokens_used=0,
        error=error,
    )


class TestAgentFnFailure:
    async def test_failed_report_raises(self):
        runner = _FakeStudioRunner(
            _report(ok=False, error="LLM call failed: Server error '503'")
        )
        agent_fn = make_studio_agent_fn(_FakeRuntime(runner))
        kspec = SubagentSpec(name="member-1", prompt="do work")
        with pytest.raises(RuntimeError, match="member-1 failed"):
            await agent_fn(kspec, _session(kspec))

    async def test_ok_report_returns_text(self):
        runner = _FakeStudioRunner(_report(report_text="done"))
        agent_fn = make_studio_agent_fn(_FakeRuntime(runner))
        kspec = SubagentSpec(name="member-1", prompt="do work")
        out = await agent_fn(kspec, _session(kspec))
        assert out == "done"

    async def test_kernel_marks_failed_run(self):
        # Kernel contract: agent_fn exception -> SubagentResult.status="failed"
        # with the error preserved (issue #835 observed chain step 3).
        runner = _FakeStudioRunner(
            _report(ok=False, error="LLM call failed: Server error '503 Local backend not available'")
        )
        agent_fn = make_studio_agent_fn(_FakeRuntime(runner))
        kspec = SubagentSpec(name="member-1", prompt="do work")
        result = await SubagentRunner().run(kspec, agent_fn)
        logger.info("kernel result status=%s error=%s", result.status, result.error)
        assert result.status == "failed"
        assert "503" in str(result.error)

    async def test_failed_run_zero_tokens_not_completed(self):
        runner = _FakeStudioRunner(_report(ok=False, error="boom"))
        agent_fn = make_studio_agent_fn(_FakeRuntime(runner))
        kspec = SubagentSpec(name="member-1", prompt="do work")
        result = await SubagentRunner().run(kspec, agent_fn)
        assert result.status != "completed"
        assert result.tokens_spent == 0
