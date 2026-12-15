
import pytest

from agent_runtime.context_pruner import (
    ALL_RULE_NAMES,
    RULE_DEDUP_ERRORS,
    RULE_DROP_RESOLVED,
    RULE_LOG_VERBOSITY,
    RULE_STRIP_BOILERPLATE,
    ContextPruner,
    PruneRule,
)

TRACEBACK = (
    "Traceback (most recent call last):\n"
    + "\n".join(f'  File "/opt/py/lib/s{i}.py", line {i}, in mod{i}' for i in range(12))
    + "\nValueError: boom"
)


def _tb_msg(text):
    return {"role": "tool", "content": text}


def test_stack_trace_truncated_to_last_5():
    msgs = [_tb_msg("before\n\n" + TRACEBACK + "\n\nafter")]
    out = ContextPruner().prune(msgs)
    content = out[0]["content"]
    assert "Traceback (most recent call last):" in content
    assert "stack frames removed" in content
    assert "ValueError: boom" in content
    assert "in mod0" not in content


def test_repeated_error_dedup_keeps_latest():
    msgs = [
        _tb_msg(TRACEBACK),
        {"role": "assistant", "content": "retrying"},
        _tb_msg(TRACEBACK),
    ]
    out = ContextPruner(rules=[PruneRule(RULE_DEDUP_ERRORS)]).prune(msgs)
    assert "identical error reported later" in out[0]["content"]
    assert "ValueError: boom" in out[2]["content"]


def test_resolved_issue_removed():
    msgs = [
        _tb_msg(TRACEBACK),
        {"role": "assistant", "content": "patched the loader"},
        {"role": "tool", "content": "pytest: 12 passed, exit code 0"},
    ]
    out = ContextPruner(rules=[PruneRule(RULE_DROP_RESOLVED)]).prune(msgs)
    assert "resolved by a later success" in out[0]["content"]


def test_resolved_issue_kept_when_no_success():
    msgs = [_tb_msg(TRACEBACK), {"role": "assistant", "content": "investigating"}]
    out = ContextPruner(rules=[PruneRule(RULE_DROP_RESOLVED)]).prune(msgs)
    assert "ValueError: boom" in out[0]["content"]


def test_boilerplate_strip_keeps_first():
    dup = {"role": "system", "content": "You are a reviewer. Long instructions."}
    msgs = [dict(dup), dict(dup), {"role": "user", "content": "hi"}]
    out = ContextPruner(rules=[PruneRule(RULE_STRIP_BOILERPLATE)]).prune(msgs)
    assert "You are a reviewer" in out[0]["content"]
    assert "identical boilerplate retained earlier" in out[1]["content"]
    assert out[2]["content"] == "hi"


def test_log_verbosity_strips_debug_lines():
    text = (
        "2026-12-15 10:00:00,123 DEBUG handler entered\n"
        "INFO starting job\n"
        "TRACE detail dump\n"
        "ERROR failed to load"
    )
    msgs = [{"role": "tool", "content": text}]
    out = ContextPruner(rules=[PruneRule(RULE_LOG_VERBOSITY)]).prune(msgs)
    assert "DEBUG" not in out[0]["content"]
    assert "TRACE" not in out[0]["content"]
    assert "INFO starting job" in out[0]["content"]
    assert "ERROR failed to load" in out[0]["content"]


def test_tokens_saved_positive():
    msgs = [_tb_msg("x " * 4000 + "\n" + TRACEBACK)]
    pruner = ContextPruner()
    pruner.prune(msgs)
    assert pruner.tokens_saved > 0


def test_prune_never_mutates_input():
    msgs = [{"role": "tool", "content": "2026-01-01 00:00:00,000 DEBUG noisy line\nkeep"}]
    original = msgs[0]["content"]
    ContextPruner().prune(msgs)
    assert msgs[0]["content"] == original


def test_disabled_rule_is_noop():
    msgs = [_tb_msg(TRACEBACK)]
    rules = [PruneRule(name, enabled=False) for name in ALL_RULE_NAMES]
    out = ContextPruner(rules=rules).prune(msgs)
    assert out[0]["content"] == TRACEBACK


def test_last_message_never_boilerplate_stripped():
    dup = {"role": "user", "content": "same text"}
    msgs = [dict(dup), dict(dup)]
    out = ContextPruner(rules=[PruneRule(RULE_STRIP_BOILERPLATE)]).prune(msgs)
    assert out[-1]["content"] == "same text"


class _CapturingMLX:
    def __init__(self):
        self.seen_messages = []

    async def chat(self, model, messages, tools=None, temperature=0.7, max_tokens=4096, **kwargs):
        from server.fusion_mlx_client import LLMResponse

        self.seen_messages.append(list(messages))
        return LLMResponse(content="done", tool_calls=[])


async def _run_llm_graph(ctx_messages):
    from agent_runtime.context import AgentContext
    from agent_runtime.graph import AgentGraph, NodeConfig
    from agent_runtime.runtime import AgentRuntime

    mlx = _CapturingMLX()
    from tools.registry import ToolRegistry

    rt = AgentRuntime(mlx, ToolRegistry())
    g = AgentGraph(id="g900", name="g900")
    g.add_node("s", NodeConfig(type="start", label="S"))
    g.add_node("l", NodeConfig(type="llm", label="L", model="m1"))
    g.add_node("e", NodeConfig(type="end", label="E"))
    g.add_edge("s", "l")
    g.add_edge("l", "e")
    ctx = AgentContext()
    ctx.messages = list(ctx_messages)
    async for _ in rt.execute_graph(g, "go", ctx):
        pass
    return mlx.seen_messages


@pytest.mark.asyncio
async def test_llm_node_prunes_history_when_env_set(monkeypatch):
    monkeypatch.setenv("FUSION_CONTEXT_PRUNE", "1")
    seen = await _run_llm_graph(
        [
            {"role": "tool", "content": "2026-12-15 10:00:00,000 DEBUG noisy\nreal signal"},
            {"role": "user", "content": "go"},
        ]
    )
    history = [m for m in seen[-1] if m.get("role") == "tool"]
    assert history and "DEBUG" not in history[-1]["content"]
    assert "real signal" in history[-1]["content"]


@pytest.mark.asyncio
async def test_llm_node_no_prune_when_env_unset(monkeypatch):
    monkeypatch.delenv("FUSION_CONTEXT_PRUNE", raising=False)
    raw = "2026-12-15 10:00:00,000 DEBUG noisy\nreal signal"
    seen = await _run_llm_graph([{"role": "tool", "content": raw}])
    history = [m for m in seen[-1] if m.get("role") == "tool"]
    assert history and history[-1]["content"] == raw


def test_kpi_synthetic_history_reduction():
    parts = []
    for i in range(10):
        parts.append(_tb_msg(TRACEBACK + f" variant {i % 3}"))
        parts.append(
            {
                "role": "tool",
                "content": "\n".join(
                    f"2026-12-15 10:{i:02d}:00,000 DEBUG frame {j}" for j in range(30)
                ),
            }
        )
    parts.append({"role": "user", "content": "final answer please"})
    pruner = ContextPruner()
    out = pruner.prune([dict(m) for m in parts])
    before = sum(len(m.get("content") or "") for m in parts)
    after = sum(len(m.get("content") or "") for m in out)
    reduction = (before - after) / before
    assert reduction >= 0.30
    assert pruner.tokens_saved > 0
    assert out[-1]["content"] == "final answer please"
