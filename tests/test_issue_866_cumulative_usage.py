# Issue #866 (aa94892 follow-up): cumulative per-run spend accounting.
# token_usage() recomputes from surviving messages and collapses after
# compaction drops history — token_usage_cumulative() must never shrink.
from __future__ import annotations

from agent_runtime.context import AgentContext


class TestCumulativeUsage:
    def test_accumulates_across_calls(self):
        ctx = AgentContext()
        ctx.add_message("assistant", "a", usage={"prompt_tokens": 100, "completion_tokens": 10})
        ctx.add_message("assistant", "b", usage={"prompt_tokens": 200, "completion_tokens": 20})
        cu = ctx.token_usage_cumulative()
        assert cu["prompt_tokens"] == 300
        assert cu["completion_tokens"] == 30
        assert cu["total"] == 330

    def test_survives_history_drop(self):
        ctx = AgentContext()
        for i in range(5):
            ctx.add_message("assistant", f"m{i}", usage={"prompt_tokens": 1000, "completion_tokens": 50})
        before = ctx.token_usage_cumulative()
        # simulate compaction dropping all but the last message
        ctx.messages = ctx.messages[-1:]
        after = ctx.token_usage_cumulative()
        assert before["prompt_tokens"] == 5000
        assert after == before
        # recomputed-from-messages usage collapses instead
        assert ctx.token_usage()["prompt_tokens"] == 1000

    def test_falls_back_to_token_usage_without_payloads(self):
        ctx = AgentContext()
        ctx.add_message("assistant", "no usage here")
        cu = ctx.token_usage_cumulative()
        assert cu == ctx.token_usage()

    def test_malformed_usage_ignored(self):
        ctx = AgentContext()
        ctx.add_message("assistant", "a", usage={"prompt_tokens": "bad"})
        # the malformed entry never lands in the counter; with no good call
        # seen the method falls back to the recomputed usage
        assert ctx.token_usage_cumulative() == ctx.token_usage()
        ctx.add_message("assistant", "b", usage={"prompt_tokens": 10, "completion_tokens": 1})
        cu = ctx.token_usage_cumulative()
        assert cu["prompt_tokens"] == 10
        assert ctx.cumulative_usage["calls"] == 1

    def test_none_values_counted_as_zero(self):
        ctx = AgentContext()
        ctx.add_message("assistant", "a", usage={"prompt_tokens": None, "completion_tokens": None})
        assert ctx.cumulative_usage["calls"] == 1
        assert ctx.token_usage_cumulative()["prompt_tokens"] == 0
