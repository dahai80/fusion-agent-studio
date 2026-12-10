"""Tests for agent runtime engine."""

from __future__ import annotations

import pytest

from agent_runtime.context import AgentContext, AgentEventType
from agent_runtime.graph import AgentGraph, NodeConfig
from agent_runtime.runtime import AgentRuntime
from tools.base import BaseTool
from tools.registry import ToolRegistry


class MockTool(BaseTool):
    name = "mock_tool"
    description = "A mock tool for testing"
    parameters = {"input": {"type": "string", "description": "Input"}}

    async def execute(self, **kwargs) -> str:
        return f"Executed: {kwargs.get('input', '')}"


class FailingTool(BaseTool):
    name = "failing_tool"
    description = "A tool that always fails"
    parameters = {}

    async def execute(self, **kwargs) -> str:
        raise RuntimeError("Tool failed")


class MockMLXClient:
    """Mock fusion-mlx HTTP client for testing."""

    def __init__(self):
        self.call_count = 0
        self.responses = []
        self.last_tools = None

    def add_response(self, content: str, tool_calls: list | None = None, usage: dict | None = None):
        self.responses.append({"content": content, "tool_calls": tool_calls or [], "usage": usage})

    async def chat(self, model, messages, tools=None, temperature=0.7, max_tokens=4096, **kwargs):
        self.call_count += 1
        self.last_tools = tools
        if not self.responses:
            from server.fusion_mlx_client import LLMResponse

            return LLMResponse(content="Final answer", tool_calls=[])
        resp = self.responses.pop(0)
        from server.fusion_mlx_client import LLMResponse

        return LLMResponse(
            content=resp["content"],
            tool_calls=resp["tool_calls"],
            usage=resp.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0},
        )


@pytest.fixture
def tool_registry():
    registry = ToolRegistry()
    registry.register(MockTool())
    registry.register(FailingTool())
    return registry


@pytest.fixture
def mlx_client():
    return MockMLXClient()


@pytest.fixture
def simple_graph():
    graph = AgentGraph(name="Simple Test")
    graph.add_node("start", NodeConfig(type="start", label="Start"))
    graph.add_node("llm", NodeConfig(type="llm", label="LLM", model="test-model"))
    graph.add_node("end", NodeConfig(type="end", label="End"))
    graph.add_edge("start", "llm")
    graph.add_edge("llm", "end")
    return graph


class TestAgentRuntime:
    async def test_execute_simple_graph(self, mlx_client, tool_registry, simple_graph):
        mlx_client.add_response("Hello, world!")
        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(simple_graph, "Hi"):
            events.append(event)

        assert len(events) >= 2
        assert events[0].type == AgentEventType.START
        assert any(e.type == AgentEventType.END for e in events)

        # LLM should have been called
        assert mlx_client.call_count == 1

    async def test_execute_with_tool_call(self, mlx_client, tool_registry, simple_graph):
        # First response has a tool call, second is final
        mlx_client.add_response(
            "Let me check",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "mock_tool", "arguments": '{"input": "test"}'},
                }
            ],
        )
        mlx_client.add_response("Here is the result")

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(simple_graph, "Check something"):
            events.append(event)

        # Should have tool_call and tool_result events
        tool_calls = [e for e in events if e.type == AgentEventType.TOOL_CALL]
        tool_results = [e for e in events if e.type == AgentEventType.TOOL_RESULT]
        assert len(tool_calls) >= 1
        assert len(tool_results) >= 1
        assert tool_calls[0].name == "mock_tool"

    async def test_agent_loop_multi_round(self, mlx_client, tool_registry):
        graph = AgentGraph(name="Agent Loop")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "llm",
            NodeConfig(
                type="llm",
                label="LLM",
                model="test-model",
                loop_mode="agent",
                max_loop_iterations=5,
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "llm")
        graph.add_edge("llm", "end")

        mlx_client.add_response(
            "Let me check",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "mock_tool", "arguments": '{"input": "x"}'},
                }
            ],
        )
        mlx_client.add_response("Here is the result")

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(graph, "Check"):
            events.append(event)

        # 1 tool_call round + 1 final round => 2 LLM calls
        assert mlx_client.call_count == 2
        tool_calls = [e for e in events if e.type == AgentEventType.TOOL_CALL]
        assert len(tool_calls) == 1
        assert any(e.type == AgentEventType.END for e in events)

    async def test_agent_loop_max_iterations(self, mlx_client, tool_registry):
        graph = AgentGraph(name="Agent Loop Max")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "llm",
            NodeConfig(
                type="llm",
                label="LLM",
                model="test-model",
                loop_mode="agent",
                max_loop_iterations=2,
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "llm")
        graph.add_edge("llm", "end")

        for _ in range(10):
            mlx_client.add_response(
                "again",
                tool_calls=[
                    {
                        "id": "c",
                        "type": "function",
                        "function": {
                            "name": "mock_tool",
                            "arguments": '{"input": "x"}',
                        },
                    }
                ],
            )

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(graph, "loop"):
            events.append(event)

        # 1 initial + 2 loop iters = 3 calls, then cap reached and graph advances
        assert mlx_client.call_count == 3
        assert any(e.type == AgentEventType.END for e in events)

    async def test_agent_loop_token_budget_stops_before_next_call(self, mlx_client, tool_registry):
        # Issue #878: the budget gate lived only on the outer node loop; a
        # run looping tools inside a single agent-loop node made LLM calls
        # unchecked (measured: 400k spec budget, 1.43M actual). Each loop
        # iteration must stop at the cap before the next LLM call.
        graph = AgentGraph(name="Agent Loop Budget")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "llm",
            NodeConfig(
                type="llm",
                label="LLM",
                model="test-model",
                loop_mode="agent",
                max_loop_iterations=50,
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "llm")
        graph.add_edge("llm", "end")

        for _ in range(20):
            mlx_client.add_response(
                "again",
                tool_calls=[
                    {
                        "id": "c",
                        "type": "function",
                        "function": {"name": "mock_tool", "arguments": '{"input": "x"}'},
                    }
                ],
                usage={"prompt_tokens": 900, "completion_tokens": 100, "total_tokens": 1000},
            )

        from agent_runtime.token_budget import TokenBudget

        runtime = AgentRuntime(mlx_client, tool_registry)
        budget = TokenBudget(max_tokens=1500)
        budget.raw_max_tokens = 1500
        events = []
        async for event in runtime.execute_graph(graph, "loop", token_budget=budget):
            events.append(event)

        # Call 1: 1000 spent. Call 2: 2000 spent -> gate trips before call 3.
        assert mlx_client.call_count == 2
        assert any(e.type == AgentEventType.TOKEN_BUDGET_EXCEEDED for e in events)
        assert not any(e.type == AgentEventType.END for e in events)

    async def test_raw_cap_stops_high_cache_hit_run(self, mlx_client, tool_registry):
        # Issue #878 root cause: cost caps meter the uncached remainder
        # (#863), so an 88%-cache-hit run burned 1.43M raw tokens against a
        # 400k budget without tripping. raw_max_tokens stops on RAW spend.
        graph = AgentGraph(name="Agent Loop Raw Cap")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "llm",
            NodeConfig(
                type="llm",
                label="LLM",
                model="test-model",
                loop_mode="agent",
                max_loop_iterations=50,
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "llm")
        graph.add_edge("llm", "end")

        for _ in range(20):
            mlx_client.add_response(
                "again",
                tool_calls=[
                    {
                        "id": "c",
                        "type": "function",
                        "function": {"name": "mock_tool", "arguments": '{"input": "x"}'},
                    }
                ],
                usage={
                    "prompt_tokens": 9000,
                    "completion_tokens": 1000,
                    "total_tokens": 10000,
                    "prompt_tokens_details": {"cached_tokens": 8000},
                },
            )

        from agent_runtime.token_budget import TokenBudget

        runtime = AgentRuntime(mlx_client, tool_registry)
        budget = TokenBudget(max_tokens=0, raw_max_tokens=15000)
        events = []
        async for event in runtime.execute_graph(graph, "loop", token_budget=budget):
            events.append(event)

        # Per call: raw 10000, metered billable 2000. Raw cap 15000 trips
        # before call 3 while the metered spend (4000) never trips — the
        # metered cap alone would have let this run continue.
        assert mlx_client.call_count == 2
        assert any(e.type == AgentEventType.TOKEN_BUDGET_EXCEEDED for e in events)
        # The metered-vs-raw split needs a funnel that discounts cached
        # prompt tokens (#863); funnels at the 0.41 PyPI pin bill raw, so
        # spent_tokens there equals raw spend. The raw-cap trip above is
        # version-independent and always asserted.
        import fusion_harness.funnels as _funnels

        if hasattr(_funnels, "billable_prompt_tokens"):
            assert budget.spent_tokens < 15000

    async def test_agent_loop_without_budget_runs_to_tool_cap(self, mlx_client, tool_registry):
        # No token_budget -> the agent-loop gate is a no-op; behavior must
        # match the pre-#878 max_iterations path.
        graph = AgentGraph(name="Agent Loop No Budget")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "llm",
            NodeConfig(
                type="llm",
                label="LLM",
                model="test-model",
                loop_mode="agent",
                max_loop_iterations=2,
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "llm")
        graph.add_edge("llm", "end")

        for _ in range(10):
            mlx_client.add_response(
                "again",
                tool_calls=[
                    {
                        "id": "c",
                        "type": "function",
                        "function": {"name": "mock_tool", "arguments": '{"input": "x"}'},
                    }
                ],
                usage={"prompt_tokens": 900, "completion_tokens": 100, "total_tokens": 1000},
            )

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(graph, "loop"):
            events.append(event)

        assert mlx_client.call_count == 3
        assert any(e.type == AgentEventType.END for e in events)
        assert not any(e.type == AgentEventType.TOKEN_BUDGET_EXCEEDED for e in events)

    async def test_execute_with_invalid_tool_json(self, mlx_client, tool_registry, simple_graph):
        mlx_client.add_response(
            "Let me check",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "mock_tool", "arguments": "invalid json"},
                }
            ],
        )

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(simple_graph, "Check"):
            events.append(event)

        # Should error on invalid JSON
        errors = [e for e in events if e.type == AgentEventType.ERROR]
        assert len(errors) >= 1

    async def test_execute_with_nonexistent_tool(self, mlx_client, tool_registry, simple_graph):
        mlx_client.add_response(
            "Let me check",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "nonexistent_tool", "arguments": "{}"},
                }
            ],
        )
        mlx_client.add_response("Done")

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(simple_graph, "Check"):
            events.append(event)

        # Should handle missing tool gracefully
        tool_results = [e for e in events if e.type == AgentEventType.TOOL_RESULT]
        assert len(tool_results) >= 1
        assert "not found" in tool_results[0].content

    async def test_execute_with_failing_tool(self, mlx_client, tool_registry, simple_graph):
        mlx_client.add_response(
            "Let me check",
            tool_calls=[
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "failing_tool", "arguments": "{}"},
                }
            ],
        )
        mlx_client.add_response("Done")

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(simple_graph, "Check"):
            events.append(event)

        tool_results = [e for e in events if e.type == AgentEventType.TOOL_RESULT]
        assert len(tool_results) >= 1
        assert "Error" in tool_results[0].content

    async def test_execute_invalid_graph(self, mlx_client, tool_registry):
        graph = AgentGraph(name="Empty")
        # No nodes -> validation error
        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(graph, "Hi"):
            events.append(event)

        errors = [e for e in events if e.type == AgentEventType.ERROR]
        assert len(errors) >= 1

    async def test_execute_graph_no_llm_model(self, mlx_client, tool_registry):
        graph = AgentGraph(name="No LLM")
        graph.add_node("start", NodeConfig(type="start"))
        graph.add_node("end", NodeConfig(type="end"))
        graph.add_edge("start", "end")

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(graph, "Hi"):
            events.append(event)

        # No LLM nodes -> should just run through start -> end
        end_events = [e for e in events if e.type == AgentEventType.END]
        assert len(end_events) >= 1

    async def test_execute_with_existing_context(self, mlx_client, tool_registry, simple_graph):
        mlx_client.add_response("Continuing...")
        ctx = AgentContext(session_id="existing-session")
        ctx.add_message("user", "Previous message")

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(simple_graph, "New input", ctx):
            events.append(event)

        # Context should have been reused
        assert ctx.session_id == "existing-session"
        assert ctx.iteration_count > 0

    async def test_execute_node_condition_true(self, mlx_client, tool_registry):
        graph = AgentGraph(name="Condition Test")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "cond",
            NodeConfig(
                type="condition",
                label="Check",
                condition_expr="true",
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "cond")
        graph.add_edge("cond", "end", "true")

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(graph, "Test"):
            events.append(event)

        # Condition node runs, no LLM needed, should reach END
        end_events = [e for e in events if e.type == AgentEventType.END]
        assert len(end_events) >= 1

    async def test_execute_tool_node(self, mlx_client, tool_registry):
        graph = AgentGraph(name="Tool Test")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "tool_node",
            NodeConfig(
                type="tool",
                label="Read",
                tool_name="mock_tool",
                tool_params={"input": "hello"},
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "tool_node")
        graph.add_edge("tool_node", "end")

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(graph, ""):
            events.append(event)

        tool_results = [e for e in events if e.type == AgentEventType.TOOL_RESULT]
        assert len(tool_results) >= 1
        assert "Executed" in tool_results[0].content

    async def test_max_iterations(self, mlx_client, tool_registry):
        """Test that max iterations limit is respected."""
        graph = AgentGraph(name="Loop Test")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node("llm", NodeConfig(type="llm", label="LLM", model="test-model"))
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "llm")
        graph.add_edge("llm", "llm")  # self-loop -> infinite
        graph.add_edge("llm", "end")

        # Always respond with tool calls to keep looping
        mlx_client.add_response(
            "Thinking...",
            tool_calls=[
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "mock_tool", "arguments": '{"input": "x"}'},
                }
            ],
        )

        runtime = AgentRuntime(mlx_client, tool_registry, max_iterations=3)
        events = []
        async for event in runtime.execute_graph(graph, "Loop"):
            events.append(event)

        # Should have hit max iterations
        errors = [e for e in events if e.type == AgentEventType.ERROR]
        assert len(errors) >= 1

    async def test_llm_call_failure(self, mlx_client, tool_registry, simple_graph):
        """Test that LLM call failures are handled."""
        runtime = AgentRuntime(mlx_client, tool_registry)

        # MockMLXClient with no responses returns empty LLMResponse
        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(simple_graph, "Hi"):
            events.append(event)

        # Should still complete (empty response is valid)
        end_events = [e for e in events if e.type == AgentEventType.END]
        assert len(end_events) >= 1

    async def test_start_node_system_prompt(self, mlx_client, tool_registry):
        graph = AgentGraph(name="System Prompt Test")
        graph.add_node(
            "start",
            NodeConfig(
                type="start",
                label="Start",
                system_prompt="You are a test assistant.",
            ),
        )
        graph.add_node("llm", NodeConfig(type="llm", label="LLM", model="test-model"))
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "llm")
        graph.add_edge("llm", "end")

        mlx_client.add_response("OK")
        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime.execute_graph(graph, "Test"):
            events.append(event)

        assert mlx_client.call_count == 1

    def test_evaluate_condition_true(self, mlx_client, tool_registry):
        runtime = AgentRuntime(mlx_client, tool_registry)
        ctx = AgentContext()
        vm = runtime.variables
        assert runtime.condition_engine.evaluate("true", ctx, vm) == "true"
        assert runtime.condition_engine.evaluate("false", ctx, vm) == "false"

    def test_evaluate_condition_has_tool_calls(self, mlx_client, tool_registry):
        runtime = AgentRuntime(mlx_client, tool_registry)
        ctx = AgentContext()
        vm = runtime.variables
        assert runtime.condition_engine.evaluate("has_tool_calls", ctx, vm) == "false"
        ctx.add_message("assistant", "test", tool_calls=[{"id": "1"}])
        assert runtime.condition_engine.evaluate("has_tool_calls", ctx, vm) == "true"

    def test_evaluate_condition_has_error(self, mlx_client, tool_registry):
        runtime = AgentRuntime(mlx_client, tool_registry)
        ctx = AgentContext()
        vm = runtime.variables
        assert runtime.condition_engine.evaluate("has_error", ctx, vm) == "false"
        ctx.error = "error"
        assert runtime.condition_engine.evaluate("has_error", ctx, vm) == "true"

    def test_evaluate_condition_iteration(self, mlx_client, tool_registry):
        runtime = AgentRuntime(mlx_client, tool_registry)
        ctx = AgentContext()
        ctx.iteration_count = 5
        vm = runtime.variables
        assert runtime.condition_engine.evaluate("iteration >= 3", ctx, vm) == "true"
        assert runtime.condition_engine.evaluate("iteration >= 10", ctx, vm) == "false"
        assert runtime.condition_engine.evaluate("iteration <= 5", ctx, vm) == "true"
        assert runtime.condition_engine.evaluate("iteration <= 3", ctx, vm) == "false"
        assert runtime.condition_engine.evaluate("iteration > 3", ctx, vm) == "true"
        assert runtime.condition_engine.evaluate("iteration < 5", ctx, vm) == "false"
        assert runtime.condition_engine.evaluate("iteration == 5", ctx, vm) == "true"
        assert runtime.condition_engine.evaluate("iteration == 3", ctx, vm) == "false"

    def test_evaluate_condition_unknown(self, mlx_client, tool_registry):
        runtime = AgentRuntime(mlx_client, tool_registry)
        ctx = AgentContext()
        vm = runtime.variables
        assert runtime.condition_engine.evaluate("unknown_expression", ctx, vm) == "false"


class TestValidateToolArgs:
    def test_valid_args_pass_through(self, mlx_client, tool_registry):
        runtime = AgentRuntime(mlx_client, tool_registry)
        tool = tool_registry.get("mock_tool")
        result = runtime._validate_tool_args(tool, {"input": "hello"})
        assert result == {"input": "hello"}

    def test_unknown_args_dropped(self, mlx_client, tool_registry):
        runtime = AgentRuntime(mlx_client, tool_registry)
        tool = tool_registry.get("mock_tool")
        result = runtime._validate_tool_args(tool, {"input": "hi", "extra": "bad"})
        assert "extra" not in result
        assert result["input"] == "hi"

    def test_type_coercion_string(self, mlx_client, tool_registry):
        class IntTool(BaseTool):
            name = "int_tool"
            description = "int tool"
            parameters = {"count": {"type": "integer", "description": "count"}}

            async def execute(self, **kwargs) -> str:
                return str(kwargs.get("count", 0))

        reg = ToolRegistry()
        reg.register(IntTool())
        runtime = AgentRuntime(mlx_client, reg)
        tool = reg.get("int_tool")
        result = runtime._validate_tool_args(tool, {"count": "5"})
        assert result["count"] == 5

    def test_type_coercion_to_string(self, mlx_client, tool_registry):
        runtime = AgentRuntime(mlx_client, tool_registry)
        tool = tool_registry.get("mock_tool")
        result = runtime._validate_tool_args(tool, {"input": 42})
        assert result["input"] == "42"

    def test_missing_required_arg_warns(self, mlx_client, tool_registry):
        runtime = AgentRuntime(mlx_client, tool_registry)
        tool = tool_registry.get("mock_tool")
        result = runtime._validate_tool_args(tool, {})
        assert "input" not in result

    def test_no_schema_returns_args_unchanged(self, mlx_client, tool_registry):
        class NoSchemaTool(BaseTool):
            name = "noschema"
            description = "no schema"
            parameters = {}

            async def execute(self, **kwargs) -> str:
                return "ok"

        reg = ToolRegistry()
        reg.register(NoSchemaTool())
        runtime = AgentRuntime(mlx_client, reg)
        tool = reg.get("noschema")
        result = runtime._validate_tool_args(tool, {"anything": "goes"})
        assert result == {"anything": "goes"}


class TestErrorHandlerToolCallId:
    async def test_error_handler_with_call_xxx_tool_call_id(self, mlx_client, tool_registry):
        graph = AgentGraph()
        start = NodeConfig(label="start", type="start")
        tool1 = NodeConfig(
            label="tool1",
            type="tool",
            tool_name="mock_tool",
            tool_params={"input": "test"},
        )
        err = NodeConfig(label="err_handler", type="error_handler", max_retries=1, retry_delay=0)
        end = NodeConfig(label="end", type="end")
        graph.add_node("start", start)
        graph.add_node("tool1", tool1)
        graph.add_node("err_handler", err)
        graph.add_node("end", end)
        graph.add_edge("start", "tool1")
        graph.add_edge("tool1", "end")

        ctx = AgentContext()
        ctx.error = "some error"
        ctx.current_node_id = "tool1"
        ctx.add_message("tool", "Error: Tool failed", tool_call_id="call_abc123")
        ctx.messages[-1]["_node_id"] = "tool1"

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime._execute_error_handler_node(ctx, err, graph):
            events.append(event)

        assert ctx.error == ""

    async def test_error_handler_with_tool_prefix_tool_call_id(self, mlx_client, tool_registry):
        graph = AgentGraph()
        start = NodeConfig(label="start", type="start")
        tool1 = NodeConfig(
            label="tool1",
            type="tool",
            tool_name="mock_tool",
            tool_params={"input": "test"},
        )
        err = NodeConfig(label="err_handler", type="error_handler", max_retries=1, retry_delay=0)
        end = NodeConfig(label="end", type="end")
        graph.add_node("start", start)
        graph.add_node("tool1", tool1)
        graph.add_node("err_handler", err)
        graph.add_node("end", end)
        graph.add_edge("start", "tool1")
        graph.add_edge("tool1", "end")

        ctx = AgentContext()
        ctx.error = "some error"
        ctx.current_node_id = "tool1"
        ctx.add_message("tool", "Error: Tool failed", tool_call_id="tool_mock_tool")

        runtime = AgentRuntime(mlx_client, tool_registry)
        events = []
        async for event in runtime._execute_error_handler_node(ctx, err, graph):
            events.append(event)

        assert ctx.error == ""


class TestExecutorCompatShim:
    def test_node_executor_importable(self):
        from agent_runtime.executor import NodeExecutor

        assert NodeExecutor is not None

    def test_node_executor_init_raises_on_handler(self, mlx_client, tool_registry):
        from agent_runtime.executor import NodeExecutor

        ne = NodeExecutor(mlx_client, tool_registry)
        with pytest.raises(NotImplementedError):
            ne.get_handler("llm")


class JsonTool(BaseTool):
    name = "json_tool"
    description = "Returns a JSON string"
    parameters = {}

    async def execute(self, **kwargs) -> str:
        return '{"image_paths": ["/tmp/a.png", "/tmp/b.png"], "description": "hi"}'


class PlainTool(BaseTool):
    name = "plain_tool"
    description = "Returns a plain string"
    parameters = {}

    async def execute(self, **kwargs) -> str:
        return "/tmp/video.mp4"


class TestToolOutputMapping:
    """Tool node output_mapping: writes tool return values into variables for downstream nodes."""

    @pytest.mark.asyncio
    async def test_whole_result_mapping(self, mlx_client):
        registry = ToolRegistry()
        registry.register(PlainTool())
        graph = AgentGraph(name="WholeResult")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "t",
            NodeConfig(
                type="tool",
                label="Plain",
                tool_name="plain_tool",
                tool_params={"output_mapping": {"result": "video_path"}},
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "t")
        graph.add_edge("t", "end")
        runtime = AgentRuntime(mlx_client, registry)
        ctx = AgentContext()
        async for _ in runtime.execute_graph(graph, "go", context=ctx):
            pass
        # Audit A-1: output_mapping writes ctx.variables (per-exec), does not flow back
        # into the singleton.
        assert ctx.variables.get("video_path") == "/tmp/video.mp4"

    @pytest.mark.asyncio
    async def test_json_key_mapping(self, mlx_client):
        registry = ToolRegistry()
        registry.register(JsonTool())
        graph = AgentGraph(name="JsonKey")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "t",
            NodeConfig(
                type="tool",
                label="Json",
                tool_name="json_tool",
                tool_params={
                    "output_mapping": {
                        "image_paths": "image_paths",
                        "description": "desc",
                    }
                },
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "t")
        graph.add_edge("t", "end")
        runtime = AgentRuntime(mlx_client, registry)
        ctx = AgentContext()
        async for _ in runtime.execute_graph(graph, "go", context=ctx):
            pass
        # Audit A-1: output_mapping writes ctx.variables (per-exec), does not flow back
        # into the singleton.
        assert ctx.variables.get("image_paths") == ["/tmp/a.png", "/tmp/b.png"]
        assert ctx.variables.get("desc") == "hi"

    @pytest.mark.asyncio
    async def test_no_mapping_backward_compat(self, mlx_client):
        registry = ToolRegistry()
        registry.register(PlainTool())
        graph = AgentGraph(name="NoMapping")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node("t", NodeConfig(type="tool", label="Plain", tool_name="plain_tool"))
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "t")
        graph.add_edge("t", "end")
        runtime = AgentRuntime(mlx_client, registry)
        events = []
        async for event in runtime.execute_graph(graph, "go"):
            events.append(event)
        # Without mapping no variables are written, behavior matches the current contract
        assert runtime.variables.get("video_path") == ""
        tool_results = [e for e in events if e.type == AgentEventType.TOOL_RESULT]
        assert tool_results and tool_results[0].content == "/tmp/video.mp4"

    @pytest.mark.asyncio
    async def test_json_key_falls_back_to_whole(self, mlx_client):
        registry = ToolRegistry()
        registry.register(PlainTool())
        graph = AgentGraph(name="Fallback")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "t",
            NodeConfig(
                type="tool",
                label="Plain",
                tool_name="plain_tool",
                tool_params={"output_mapping": {"missing_key": "out"}},
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "t")
        graph.add_edge("t", "end")
        runtime = AgentRuntime(mlx_client, registry)
        ctx = AgentContext()
        async for _ in runtime.execute_graph(graph, "go", context=ctx):
            pass
        # Audit A-1: output_mapping writes ctx.variables (per-exec), does not flow back
        # into the singleton.
        # Non-JSON -> falls back to the whole value
        assert ctx.variables.get("out") == "/tmp/video.mp4"


class TestLLMNodeDisableTools:
    """LLM node disable_tools: when True, tools_schema is not injected."""

    @pytest.mark.asyncio
    async def test_disable_tools_passes_none(self, mlx_client, tool_registry):
        graph = AgentGraph(name="DisableTools")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "llm",
            NodeConfig(
                type="llm",
                label="Report",
                model="test-model",
                disable_tools=True,
            ),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "llm")
        graph.add_edge("llm", "end")
        mlx_client.add_response("plain-text daily report")
        runtime = AgentRuntime(mlx_client, tool_registry)
        async for _ in runtime.execute_graph(graph, "write the daily report"):
            pass
        # disable_tools=True -> tools passed to the LLM should be None
        assert mlx_client.last_tools is None

    @pytest.mark.asyncio
    async def test_default_injects_tools_schema(self, mlx_client, tool_registry):
        graph = AgentGraph(name="DefaultTools")
        graph.add_node("start", NodeConfig(type="start", label="Start"))
        graph.add_node(
            "llm",
            NodeConfig(type="llm", label="LLM", model="test-model"),
        )
        graph.add_node("end", NodeConfig(type="end", label="End"))
        graph.add_edge("start", "llm")
        graph.add_edge("llm", "end")
        mlx_client.add_response("ok")
        runtime = AgentRuntime(mlx_client, tool_registry)
        async for _ in runtime.execute_graph(graph, "go"):
            pass
        # Default injection -> tools_schema non-empty and contains registered tools
        assert mlx_client.last_tools is not None
        assert isinstance(mlx_client.last_tools, list)
        assert len(mlx_client.last_tools) >= 1
        names = {t.get("function", {}).get("name") for t in mlx_client.last_tools}
        assert "mock_tool" in names
