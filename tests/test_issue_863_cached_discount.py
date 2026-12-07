"""Issue #863 item 2: cached prompt tokens ride the provider prefix cache
and are billed at a fraction of full price — caps meter the uncached
remainder only, while raw counters stay unmodified for reporting."""

from agent_runtime.context import AgentContext
from agent_runtime.token_budget import TokenBudget


def test_record_usage_discounts_cached():
    b = TokenBudget(max_tokens=1000)
    b.record_usage(1000, 100, cached_tokens=800)
    assert b.spent_tokens == 300
    assert b.prompt_tokens == 1000
    assert b.cached_tokens == 800
    assert not b.is_exceeded()


def test_record_usage_accumulates_discounted_deltas():
    b = TokenBudget(max_tokens=10000)
    b.record_usage(1000, 50, cached_tokens=800)
    b.record_usage(1000, 50, cached_tokens=900)
    # billable: (1000-800)+50 + (1000-900)+50 = 250+150 = 400
    assert b.spent_tokens == 400
    assert b.cached_tokens == 1700


def test_record_usage_clamps_cached_above_prompt():
    b = TokenBudget(max_tokens=1000)
    b.record_usage(100, 10, cached_tokens=500)
    assert b.cached_tokens == 100
    assert b.spent_tokens == 10


def test_record_usage_no_cache_unchanged():
    b = TokenBudget(max_tokens=1000)
    b.record_usage(100, 10)
    assert b.spent_tokens == 110


def test_to_dict_roundtrip_keeps_cached():
    b = TokenBudget(max_tokens=1000)
    b.record_usage(1000, 100, cached_tokens=800)
    b2 = TokenBudget.from_dict(b.to_dict())
    assert b2.cached_tokens == 800
    assert b2.spent_tokens == 300


def test_context_cumulative_tracks_cached():
    ctx = AgentContext()
    ctx.add_message(
        "assistant",
        "x",
        usage={
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "prompt_tokens_details": {"cached_tokens": 800},
        },
    )
    cum = ctx.token_usage_cumulative()
    assert cum["cached_tokens"] == 800
    assert cum["total"] == 1100
