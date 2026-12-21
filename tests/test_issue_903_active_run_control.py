"""Regression coverage for the versioned active-run control contract (#903)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path

import pytest

from agent_runtime.active_run_control import ActiveRunControl, RunControlValidationError
from agent_runtime.context import AgentContext, AgentEvent, AgentEventType
from agent_runtime.daemon_server import DaemonServer
from agent_runtime.graph import AgentGraph, NodeConfig
from agent_runtime.llm_gateway import LLMGateway, ModelConfig
from agent_runtime.persistence import AgentStore
from agent_runtime.runtime import AgentRuntime
from agent_runtime.task_store import TaskStore
from agent_runtime.variable_manager import VariableManager
from tools import ToolRegistry
from tools.base import BaseTool
from tools.terminal_tools import TerminalTool

logger = logging.getLogger(__name__)


def _control(tmp_path):
    return ActiveRunControl(tmp_path / "control.db")


def _test_daemon(tmp_path):
    daemon = DaemonServer(
        socket_path=str(tmp_path / "test.sock"),
        ws_port=0,
        cluster_port=0,
        http_port=0,
        store_path=str(tmp_path / "store.db"),
    )
    daemon._task_store = TaskStore(db_path=str(tmp_path / "tasks.db"))
    return daemon


def test_stale_and_duplicate_events_cannot_regress_usage_or_generation(tmp_path):
    control = _control(tmp_path)
    accepted = control.append(
        "exec-1",
        "accepted",
        order_id="order-1",
        operation_key="op-1",
        attempt_id="attempt-1",
        fencing_token=2,
        idempotency_key="submit-1",
        spec_hash="spec-a",
        handoff_hash="handoff-a",
    )
    running = control.append("exec-1", "running", fencing_token=2, attempt_id="attempt-1")
    stale = control.append(
        "exec-1",
        "usage",
        fencing_token=1,
        sequence=accepted["sequence"],
        attempt_id="old-attempt",
        usage={"prompt_tokens": 9999, "completion_tokens": 9999, "completeness": "exact"},
    )
    duplicate = control.append("exec-1", "running", fencing_token=2, attempt_id="attempt-1")
    usage = control.append(
        "exec-1",
        "usage",
        fencing_token=2,
        attempt_id="attempt-1",
        usage={"prompt_tokens": 12, "completion_tokens": 3, "completeness": "partial"},
    )
    completed = control.append("exec-1", "completed", fencing_token=2, attempt_id="attempt-1")
    late = control.append("exec-1", "running", fencing_token=2, attempt_id="attempt-1")

    assert running["sequence"] > accepted["sequence"]
    assert stale["accepted"] is False
    assert stale["stale"] is True
    assert duplicate["sequence"] == running["sequence"]
    assert duplicate["duplicate"] is True
    assert usage["state"]["usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 3,
        "completeness": "partial",
    }
    assert late["accepted"] is False
    assert completed["state"]["status"] == "completed"
    assert control.state("exec-1")["fencing_token"] == 2
    assert len(control.events("exec-1", include_stale=True)) == 7


def test_missing_usage_is_unknown_not_invented_zero(tmp_path):
    control = _control(tmp_path)
    control.append("exec-1", "accepted", fencing_token=1, attempt_id="attempt-1")
    with pytest.raises(RunControlValidationError):
        control.append(
            "exec-1",
            "usage",
            fencing_token=1,
            attempt_id="attempt-1",
            usage={"prompt_tokens": None, "completion_tokens": None, "completeness": "exact"},
        )
    assert control.state("exec-1")["usage"]["completeness"] == "unknown"
    assert control.state("exec-1")["usage"]["prompt_tokens"] is None


def test_control_records_survive_restart_with_hash_linked_unresolved_operations(tmp_path):
    control = _control(tmp_path)
    control.append(
        "exec-1",
        "accepted",
        fencing_token=3,
        attempt_id="attempt-1",
        idempotency_key="key-1",
        unresolved_operations=[{"operation_key": "write-1", "effect_hash": "abc"}],
        worktree_hash="tree-a",
        artifact_hashes={"deck": "artifact-a"},
        model_version="qwen-test",
        handoff_version="handoff.v2",
    )
    control.close()
    restored = _control(tmp_path)
    state = restored.state("exec-1")
    assert state["fencing_token"] == 3
    assert state["unresolved_operations"][0]["effect_hash"] == "abc"
    assert state["artifact_hashes"]["deck"] == "artifact-a"
    assert restored.append(
        "exec-1", "accepted", fencing_token=3, attempt_id="attempt-1", idempotency_key="key-1"
    )["duplicate"] is True


@pytest.mark.asyncio
async def test_task_cancel_cancels_actual_async_execution_and_drains(tmp_path):
    daemon = _test_daemon(tmp_path)
    entered = asyncio.Event()
    cleaned = asyncio.Event()

    async def run():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    daemon._active_executions["exec-1"] = asyncio.create_task(run())
    daemon._execution_tasks["task-1"] = "exec-1"
    try:
        await entered.wait()
        result = await daemon._cancel_task_execution(
            "task-1", execution_id="exec-1", attempt_id="attempt-1", fencing_token=1
        )
        assert result["status"] == "canceled"
        assert result["cleanup_complete"] is True
        assert cleaned.is_set()
        assert daemon._active_executions["exec-1"].done()
        duplicate = await daemon._cancel_task_execution(
            "task-1", execution_id="exec-1", attempt_id="attempt-1", fencing_token=1
        )
        assert duplicate["duplicate"] is True
        assert duplicate["status"] == "canceled"
    finally:
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_cancel_timeout_is_visible_not_lossless(tmp_path):
    daemon = _test_daemon(tmp_path)

    async def resistant():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.Event().wait()

    daemon._active_executions["exec-1"] = asyncio.create_task(resistant())
    daemon._execution_tasks["task-1"] = "exec-1"
    daemon._cancel_drain_timeout = 0.02
    try:
        await asyncio.sleep(0)
        result = await daemon._cancel_task_execution("task-1")
        assert result["status"] == "cancel_timeout"
        assert "async_execution" in result["outstanding_resources"]
        assert result["cleanup_complete"] is False
        state = daemon._run_control.state("exec-1")
        assert state["status"] == "outcome_unknown"
    finally:
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_stale_cancellation_cannot_mutate_newer_generation(tmp_path):
    daemon = _test_daemon(tmp_path)
    daemon._active_executions["exec-new"] = asyncio.create_task(asyncio.Event().wait())
    daemon._execution_tasks["task-1"] = "exec-new"
    daemon._run_control.append("exec-new", "accepted", attempt_id="new", fencing_token=5)
    try:
        result = await daemon._cancel_task_execution(
            "task-1", execution_id="exec-old", attempt_id="old", fencing_token=4
        )
        assert result["status"] == "stale"
        assert daemon._active_executions["exec-new"].done() is False
        assert daemon._run_control.state("exec-new")["status"] == "accepted"
    finally:
        daemon._active_executions["exec-new"].cancel()
        await asyncio.gather(*daemon._active_executions.values(), return_exceptions=True)
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_cancel_persists_checkpoint_usage_and_unresolved_operations(tmp_path):
    daemon = _test_daemon(tmp_path)
    daemon._active_executions["exec-1"] = asyncio.create_task(asyncio.Event().wait())
    daemon._execution_tasks["task-1"] = "exec-1"
    store = AgentStore(str(tmp_path / "checkpoint-store.db"))
    checkpoint = {
        "messages": [{"role": "user", "content": "resume"}],
        "iteration_count": 3,
        "variables": {},
        "node_id": "tool-1",
        "pending_tool_calls": [{"id": "call-1"}],
    }

    async def checkpoint_fn():
        state = dict(checkpoint)
        state["control"] = {
            "execution_id": "exec-1",
            "usage": daemon._run_control.state("exec-1")["usage"],
            "checkpoint_required": True,
        }
        store.save_checkpoint(
            graph_id="g1", session_id="sess-1", node_id="tool-1", state=state
        )

    daemon._execution_checkpoints["exec-1"] = checkpoint_fn
    daemon._run_control.append("exec-1", "accepted", attempt_id="a1", fencing_token=1)
    try:
        result = await daemon._cancel_task_execution("task-1")
        assert result["status"] == "canceled"
        saved = store.load_latest_checkpoint(session_id="sess-1")
        assert saved.current_node_id == "tool-1"
        state = json.loads(saved.context_json)
        assert state["control"]["execution_id"] == "exec-1"
        assert state["control"]["usage"]["completeness"] == "unknown"
        assert state["control"]["checkpoint_required"] is True
        assert state["pending_tool_calls"][0]["id"] == "call-1"
    finally:
        store.close()
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


async def _checkpoint_execution_context(
    daemon, execution_id: str, ctx: AgentContext, graph_id: str
) -> int:
    rt = daemon._get_runtime()
    rt.store = daemon.store
    graph = type("CheckpointGraph", (), {"name": graph_id})()
    await rt._save_checkpoint(ctx, graph)
    latest = daemon.store.load_latest_checkpoint(session_id=ctx.session_id, graph_id=graph_id)
    state = json.loads(latest.context_json)
    state["control"] = {
        "execution_id": execution_id,
        "usage": daemon._run_control.state(execution_id)["usage"],
        "checkpoint_required": True,
    }
    return daemon.store.save_checkpoint(
        graph_id=graph_id,
        session_id=ctx.session_id,
        node_id=ctx.current_node_id,
        state=state,
    )


@pytest.mark.asyncio
async def test_real_execution_checkpoint_callback_uses_agent_store(tmp_path):
    daemon = _test_daemon(tmp_path)
    daemon.store.create_session("session-real", "graph-real")
    ctx = AgentContext(session_id="session-real", variables=VariableManager())
    ctx.current_node_id = "tool-real"
    ctx.iteration_count = 4
    ctx.messages = [
        {"role": "assistant", "tool_calls": [{"id": "pending-real", "function": {}}]}
    ]
    daemon._execution_contexts["exec-real"] = ctx
    daemon._run_control.append("exec-real", "accepted", attempt_id="attempt-real", fencing_token=1)
    ctx.metadata.update(
        {
            "execution_id": "exec-real",
            "attempt_id": "attempt-real",
            "fencing_token": 1,
            "graph_id": "graph-real",
        }
    )
    daemon._runtime = AgentRuntime(tool_registry=ToolRegistry())
    daemon._execution_checkpoints["exec-real"] = (
        lambda: daemon._checkpoint_execution_context("exec-real")
    )
    try:
        await daemon._checkpoint_execution_context("exec-real")
        saved = daemon.store.load_latest_checkpoint(session_id="session-real")
        state = json.loads(saved.context_json)
        assert saved.current_node_id == "tool-real"
        assert state["pending_tool_calls"][0]["id"] == "pending-real"
        assert state["control"]["execution_id"] == "exec-real"
        assert state["control"]["usage"]["completeness"] == "unknown"
        assert state["active_control"]["attempt_id"] == "attempt-real"
        assert state["active_control"]["fencing_token"] == 1
    finally:
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_task_cancel_rpc_uses_real_execution_drain(tmp_path):
    daemon = _test_daemon(tmp_path)
    from agent_runtime.task_store import Task

    task = Task(task_id="task-rpc", graph_id="graph-rpc", input="cancel", status="running")
    daemon._task_store.submit(task)
    cleaned = asyncio.Event()

    async def run():
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    daemon._active_executions["exec-rpc"] = asyncio.create_task(run())
    daemon._execution_tasks["task-rpc"] = "exec-rpc"
    try:
        await asyncio.sleep(0)
        from agent_runtime.dispatchers.infra import InfraDispatcher

        result = await InfraDispatcher(daemon)._handle_task_cancel({"task_id": "task-rpc"})
        assert result["status"] == "ok"
        assert result["cancellation"]["status"] == "canceled"
        assert cleaned.is_set()
        assert daemon._task_store.get("task-rpc").status == "canceled"
    finally:
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_terminal_subprocess_cancellation_kills_process_group(monkeypatch):
    # Backend resolution is env-driven: with Docker present, "auto" routes
    # terminal exec into a throwaway container where host /tmp is not
    # visible. Pin the local backend so the process-group assertions
    # exercise the host spawn path they were written for.
    monkeypatch.setenv("FUSION_WORKSPACE_BACKEND", "local")
    tool = TerminalTool()
    marker = Path(f"/tmp/issue903-child-{uuid.uuid4().hex}")
    command = f"sleep 30 & echo $! > {marker}; wait"
    # #903: pin the local backend — the test asserts host-side process-group
    # kill semantics. With Docker present, workspace="auto" resolves the
    # container backend and the marker file lands inside the throwaway
    # container, never on the host, so the start-wait would time out.
    running = asyncio.create_task(
        tool.execute(command=command, timeout=60, workspace="local")
    )
    deadline = time.monotonic() + 3
    while not marker.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert marker.exists(), "child process did not start"
    child_pid = int(marker.read_text().strip())
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert running.done()
    kill_deadline = time.monotonic() + 5
    last_alive = True
    while time.monotonic() < kill_deadline:
        try:
            os.kill(child_pid, 0)
            last_alive = True
        except ProcessLookupError:
            last_alive = False
            break
        await asyncio.sleep(0.05)
    assert not last_alive, "child process survived process-group kill"
    marker.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_real_graph_execution_cancel_checkpoints_and_exposes_control(tmp_path):
    daemon = _test_daemon(tmp_path)
    graph = AgentGraph(name="graph-cancel-real")
    graph.id = graph.name
    graph.add_node("start", NodeConfig(type="start", label="Start", x=0, y=0))
    graph.add_node("end", NodeConfig(type="end", label="End", x=200, y=0))
    graph.add_edge("start", "end")
    daemon.store.save_graph(graph)
    daemon.store.create_session("session-cancel-real", graph.id)
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def execute_graph(*args, **kwargs):
        ctx = kwargs["context"]
        ctx.current_node_id = "start"
        yield AgentEvent(type=AgentEventType.START, content="started")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    from agent_runtime.runtime import AgentRuntime
    from tools import ToolRegistry

    daemon._runtime = AgentRuntime(tool_registry=ToolRegistry())
    daemon._runtime.execute_graph = execute_graph
    daemon._runtime.store = daemon.store
    try:
        submitted = await daemon._handle_graph_execute_async(
            {
                "graph_id": graph.id,
                "input": "cancel me",
                "session_id": "session-cancel-real",
                "task_id": "",
            }
        )
        execution_id = submitted["execution_id"]
        await asyncio.wait_for(started.wait(), timeout=2)
        canceling = asyncio.create_task(daemon._handle_graph_cancel({"execution_id": execution_id}))
        await asyncio.sleep(0)
        pending = await daemon._handle_graph_status({"execution_id": execution_id})
        if not canceling.done():
            assert pending["control"]["status"] == "cancel_requested"
        result = await asyncio.wait_for(canceling, timeout=2)
        assert result["status"] == "cancelled"
        assert result["control_status"] == "canceled"
        assert cleaned.is_set()
        status = await daemon._handle_graph_status({"execution_id": execution_id})
        assert status["status"] == "cancelled"
        assert status["control"]["status"] == "canceled"
        checkpoint = daemon.store.load_latest_checkpoint(session_id="session-cancel-real")
        checkpoint_state = json.loads(checkpoint.context_json)
        assert checkpoint_state["control"]["execution_id"] == execution_id
        assert checkpoint_state["control"]["checkpoint_required"] is True
    finally:
        await asyncio.gather(*daemon._active_executions.values(), return_exceptions=True)
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_recover_all_active_runs_is_outcome_unknown(tmp_path):
    control = _control(tmp_path)
    control.append("exec-running", "accepted", attempt_id="a1", fencing_token=1)
    control.append("exec-running", "running", attempt_id="a1", fencing_token=1)
    control.append("exec-complete", "accepted", attempt_id="a1", fencing_token=1)
    control.append("exec-complete", "completed", attempt_id="a1", fencing_token=1)
    recovered = control.recover_all()
    assert recovered == 1
    state = control.state("exec-running")
    assert state["status"] == "outcome_unknown"
    assert "restart_before_terminal_outcome" in state["outstanding_resources"]
    assert control.state("exec-complete")["status"] == "completed"


@pytest.mark.asyncio
async def test_enabled_budget_revocation_cancels_actual_execution(tmp_path):
    daemon = _test_daemon(tmp_path)
    cleaned = asyncio.Event()

    async def run():
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    daemon._active_executions["exec-budget"] = asyncio.create_task(run())
    daemon._execution_tasks["task-budget"] = "exec-budget"
    await asyncio.sleep(0)
    try:
        result = await daemon._handle_budget_set(
            {"max_tokens": 1, "execution_id": "exec-budget", "revoke": True}
        )
        assert result["cancellation"]["status"] == "canceled"
        assert cleaned.is_set()
    finally:
        await asyncio.gather(*daemon._active_executions.values(), return_exceptions=True)
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_cancel_restart_recovery_is_outcome_unknown_not_canceled(tmp_path):
    daemon = _test_daemon(tmp_path)
    daemon._run_control.append(
        "exec-restart", "accepted", attempt_id="a1", fencing_token=2
    )
    daemon._run_control.append(
        "exec-restart", "cancel_requested", attempt_id="a1", fencing_token=2
    )
    daemon.store.close()
    daemon._task_store.close()
    daemon._run_control.close()

    restored = _test_daemon(tmp_path)
    try:
        state = restored._run_control.recover("exec-restart")
        assert state["status"] == "outcome_unknown"
        assert "restart_before_cancel_drain" in state["outstanding_resources"]
        status = await restored._handle_graph_status({"execution_id": "exec-restart"})
        assert status["control"]["status"] == "outcome_unknown"
    finally:
        restored.store.close()
        restored._task_store.close()
        restored._run_control.close()


@pytest.mark.asyncio
async def test_cancel_requested_is_queryable_while_drain_waits(tmp_path):
    daemon = _test_daemon(tmp_path)
    cleaned = asyncio.Event()

    async def run():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            cleaned.set()
            raise

    daemon._active_executions["exec-pending"] = asyncio.create_task(run())
    daemon._run_control.append(
        "exec-pending", "accepted", attempt_id="attempt-pending", fencing_token=1
    )
    await asyncio.sleep(0)
    try:
        canceling = asyncio.create_task(
            daemon._cancel_execution(execution_id="exec-pending", reason="operator")
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            status = await daemon._handle_graph_status({"execution_id": "exec-pending"})
            if status["control"]["status"] == "cancel_requested" and not canceling.done():
                break
            await asyncio.sleep(0.005)
        else:
            pytest.fail("cancel_requested state was not observable during drain")
        assert status["status"] == "cancel_requested"
        result = await asyncio.wait_for(canceling, timeout=2)
        assert result["status"] == "canceled"
        assert cleaned.is_set()
    finally:
        await asyncio.gather(*daemon._active_executions.values(), return_exceptions=True)
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_enabled_lease_revoke_cancels_task_execution(tmp_path):
    daemon = _test_daemon(tmp_path)
    cleaned = asyncio.Event()

    async def run():
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    daemon._active_executions["exec-lease"] = asyncio.create_task(run())
    daemon._execution_tasks["task-lease"] = "exec-lease"
    daemon.store.save_lease(
        {
            "lease_id": "lease-revoke",
            "resource_id": "gpu:mlx",
            "task_id": "task-lease",
            "owner_role": "test",
            "owner_agent": "test",
            "status": "granted",
            "position": 0,
            "ttl": 0,
            "granted_at": time.time(),
            "expires_at": 0,
            "released_at": 0,
            "reason": "",
            "team": "default",
        }
    )
    await asyncio.sleep(0)
    try:
        result = await daemon._handle_resource_lease_release(
            {"lease_id": "lease-revoke", "reason": "lease_revoked", "revoke": True}
        )
        assert result["status"] == "released"
        assert result["cancellation"]["status"] == "canceled"
        assert cleaned.is_set()
    finally:
        await asyncio.gather(*daemon._active_executions.values(), return_exceptions=True)
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_streaming_http_closes_on_task_cancellation():
    import httpx

    from server.fusion_mlx_client import FusionMLXClient

    entered = asyncio.Event()
    exited = asyncio.Event()

    class CancelAwareStream:
        async def __aenter__(self):
            entered.set()
            return self

        def raise_for_status(self):
            return None

        async def __aexit__(self, *args):
            exited.set()
            return False

        async def aiter_lines(self):
            try:
                yield "data: " + json.dumps({"choices": [{"delta": {"content": "first"}}]})
                await asyncio.Event().wait()
            finally:
                exited.set()

    transport = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: None))
    transport.stream = lambda *args, **kwargs: CancelAwareStream()
    client = FusionMLXClient.__new__(FusionMLXClient)
    client._client = transport
    client.base_url = "http://test"
    client.default_model = "test-model"

    async def consume():
        async for _ in client.chat_stream(model="test-model", messages=[]):
            pass

    running = asyncio.create_task(consume())
    await asyncio.wait_for(entered.wait(), timeout=2)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert exited.is_set()
class _EffectTool(BaseTool):
    name = "issue903_effect"
    description = "Append one externally visible effect"
    parameters = {"value": {"type": "string"}}

    def __init__(self, effects_path, entered=None, release=None, crash=False):
        self.effects_path = effects_path
        self.entered = entered
        self.release = release
        self.crash = crash

    async def execute(self, value="one", **kwargs):
        with self.effects_path.open("a", encoding="utf-8") as handle:
            handle.write(value + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            await self.release.wait()
        if self.crash:
            raise RuntimeError("simulated process crash after external effect")
        return json.dumps({"effect": value})


def _effect_graph():
    graph = AgentGraph(name="issue903-effects", start_node_id="start")
    graph.add_node("start", NodeConfig(type="start", label="start"))
    graph.add_node(
        "effect",
        NodeConfig(
            type="tool",
            label="effect",
            tool_name="issue903_effect",
            tool_params={"value": "one"},
        ),
    )
    graph.add_node("end", NodeConfig(type="end", label="end"))
    graph.add_edge("start", "effect")
    graph.add_edge("effect", "end")
    return graph


def _effect_runtime(tmp_path, tool, control=None):
    registry = ToolRegistry()
    registry.register(tool)
    runtime = AgentRuntime(
        llm_gateway=None,
        tool_registry=registry,
        store=AgentStore(str(tmp_path / "runtime.db")),
    )
    if control is not None:
        runtime.active_run_control = control
    return runtime


def _effect_context(control):
    control.append("exec-effect", "accepted", attempt_id="attempt-1", fencing_token=1)
    context = AgentContext(session_id="effect-session", variables=VariableManager())
    context.metadata.update(
        {
            "execution_id": "exec-effect",
            "attempt_id": "attempt-1",
            "fencing_token": 1,
        }
    )
    return context


@pytest.mark.asyncio
async def test_tool_crash_after_effect_surfaces_unresolved_without_duplicate(tmp_path):
    effects = tmp_path / "effects.log"
    control = ActiveRunControl(tmp_path / "control.db")
    runtime = _effect_runtime(tmp_path, _EffectTool(effects, crash=True), control)
    events = [
        event
        async for event in runtime.execute_graph(
            _effect_graph(), context=_effect_context(control)
        )
    ]
    assert effects.read_text().splitlines() == ["one"]
    state = control.state("exec-effect")
    assert state["unresolved_operations"]
    assert state["status"] == "outcome_unknown"
    assert events[-1].type == AgentEventType.ERROR
    assert "outcome_unknown" in events[-1].content


@pytest.mark.asyncio
async def test_tool_resume_replays_receipt_without_reexecuting_effect(tmp_path):
    effects = tmp_path / "effects.log"
    control = ActiveRunControl(tmp_path / "control.db")
    runtime = _effect_runtime(tmp_path, _EffectTool(effects), control)
    context = _effect_context(control)
    async for _ in runtime.execute_graph(_effect_graph(), context=context):
        pass
    checkpoint = runtime.store.load_latest_checkpoint(
        graph_id="issue903-effects", session_id="effect-session"
    )
    if checkpoint is None:
        context.current_node_id = "effect"
        await runtime._save_checkpoint(context, _effect_graph())
        checkpoint = runtime.store.load_latest_checkpoint(
            graph_id="issue903-effects", session_id="effect-session"
        )
    state = json.loads(checkpoint.context_json)
    state["messages"] = [
        message for message in state["messages"] if message.get("role") != "tool"
    ]
    runtime.store.save_checkpoint(
        graph_id="issue903-effects",
        session_id="effect-session",
        node_id="effect",
        state=state,
    )
    assert effects.read_text().splitlines() == ["one"]

    restored_control = ActiveRunControl(tmp_path / "control.db")
    restored = _effect_runtime(tmp_path, _EffectTool(effects), restored_control)
    events = [
        event async for event in restored.resume_from_checkpoint(_effect_graph(), "effect-session")
    ]
    assert effects.read_text().splitlines() == ["one"]
    assert any(
        event.type == AgentEventType.TOOL_RESULT
        and event.metadata.get("recovery_replayed") is True
        for event in events
    )


@pytest.mark.asyncio
async def test_cancel_after_external_effect_cannot_replay_effect(tmp_path):
    effects = tmp_path / "effects.log"
    entered = asyncio.Event()
    release = asyncio.Event()
    control = ActiveRunControl(tmp_path / "control.db")
    tool = _EffectTool(effects, entered=entered, release=release)
    runtime = _effect_runtime(tmp_path, tool, control)
    running = asyncio.create_task(
        _collect(runtime.execute_graph(_effect_graph(), context=_effect_context(control)))
    )
    await asyncio.wait_for(entered.wait(), timeout=2)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    release.set()
    await asyncio.sleep(0)
    assert effects.read_text().splitlines() == ["one"]
    state = control.state("exec-effect")
    assert state["unresolved_operations"] or state["external_effects"]

    restored = _effect_runtime(tmp_path, _EffectTool(effects), control)
    await restored._save_checkpoint(_effect_context(control), _effect_graph())
    events = [
        event async for event in restored.resume_from_checkpoint(_effect_graph(), "effect-session")
    ]
    assert effects.read_text().splitlines() == ["one"]
    assert any(event.metadata.get("recovery_replayed") for event in events) or any(
        event.type == AgentEventType.ERROR and "outcome_unknown" in event.content
        for event in events
    )


@pytest.mark.asyncio
async def test_tool_crash_after_effect_is_rejected_on_resume(tmp_path):
    effects = tmp_path / "effects.log"
    control = ActiveRunControl(tmp_path / "control.db")
    runtime = _effect_runtime(tmp_path, _EffectTool(effects, crash=True), control)
    context = _effect_context(control)
    events = [
        event async for event in runtime.execute_graph(_effect_graph(), context=context)
    ]
    assert events[-1].type == AgentEventType.ERROR
    assert "outcome_unknown" in events[-1].content
    assert control.state("exec-effect")["status"] == "outcome_unknown"
    await runtime._save_checkpoint(context, _effect_graph())
    restored = _effect_runtime(tmp_path, _EffectTool(effects), control)
    resumed = [
        event async for event in restored.resume_from_checkpoint(_effect_graph(), "effect-session")
    ]
    assert effects.read_text().splitlines() == ["one"]
    assert resumed[-1].type == AgentEventType.ERROR
    assert "outcome_unknown" in resumed[-1].content
    assert control.state("exec-effect")["unresolved_operations"]


@pytest.mark.asyncio
async def test_daemon_resume_replays_receipt_and_reports_actual_terminal_state(tmp_path):
    effects = tmp_path / "effects.log"
    daemon = _test_daemon(tmp_path)
    graph = _effect_graph()
    graph.id = graph.name
    daemon.store.save_graph(graph)
    daemon.store.create_session("effect-session", graph.name)
    daemon._runtime = _effect_runtime(tmp_path, _EffectTool(effects))
    daemon._runtime.store = daemon.store
    daemon._runtime.active_run_control = daemon._run_control
    daemon._ensure_run_control("exec-effect", attempt_id="attempt-1")
    context = _effect_context(daemon._run_control)
    async for _ in daemon._runtime.execute_graph(graph, context=context):
        pass
    context.current_node_id = "effect"
    await daemon._runtime._save_checkpoint(context, graph)
    saved = daemon.store.load_latest_checkpoint(session_id="effect-session")
    state = json.loads(saved.context_json)
    state["messages"] = [message for message in state["messages"] if message.get("role") != "tool"]
    daemon.store.save_checkpoint(
        graph_id=graph.name,
        session_id="effect-session",
        node_id="effect",
        state=state,
    )
    try:
        result = await daemon._handle_graph_resume(
            {"graph_id": graph.name, "session_id": "effect-session"}
        )
        assert effects.read_text().splitlines() == ["one"]
        assert result["status"] == "completed"
        assert result["control_status"] == "completed"
        assert any(
            event["type"] == "tool_result"
            and (event.get("metadata") or {}).get("recovery_replayed") is True
            for event in result["events"]
        )
    finally:
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_daemon_resume_does_not_mask_outcome_unknown_as_completed(tmp_path):
    effects = tmp_path / "effects.log"
    daemon = _test_daemon(tmp_path)
    graph = _effect_graph()
    graph.id = graph.name
    daemon.store.save_graph(graph)
    daemon.store.create_session("effect-session", graph.name)
    daemon._runtime = _effect_runtime(tmp_path, _EffectTool(effects, crash=True))
    daemon._runtime.store = daemon.store
    daemon._runtime.active_run_control = daemon._run_control
    daemon._ensure_run_control("exec-effect", attempt_id="attempt-1")
    context = _effect_context(daemon._run_control)
    async for _ in daemon._runtime.execute_graph(graph, context=context):
        pass
    await daemon._runtime._save_checkpoint(context, graph)
    daemon._runtime.tools = ToolRegistry()
    daemon._runtime.tools.register(_EffectTool(effects))
    try:
        result = await daemon._handle_graph_resume(
            {"graph_id": graph.name, "session_id": "effect-session"}
        )
        assert effects.read_text().splitlines() == ["one"]
        assert result["status"] == "outcome_unknown"
        assert result["control_status"] == "outcome_unknown"
        assert result["events"][-1]["type"] == "error"
    finally:
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_parallel_branch_inherits_external_effect_guard(tmp_path):
    effects = tmp_path / "effects.log"
    control = ActiveRunControl(tmp_path / "control.db")
    runtime = _effect_runtime(tmp_path, _EffectTool(effects), control)
    graph = AgentGraph(name="parallel-effect", start_node_id="start")
    graph.add_node("start", NodeConfig(type="start", label="start"))
    graph.add_node("parallel", NodeConfig(type="parallel", label="parallel"))
    graph.add_node(
        "effect",
        NodeConfig(
            type="tool",
            label="effect",
            tool_name="issue903_effect",
            tool_params={"value": "parallel"},
        ),
    )
    graph.add_node("merge", NodeConfig(type="end", label="merge"))
    graph.add_edge("start", "parallel")
    graph.add_edge("parallel", "effect")
    graph.add_edge("effect", "merge")
    events = [
        event async for event in runtime.execute_graph(graph, context=_effect_context(control))
    ]
    assert effects.read_text().splitlines() == ["parallel"]
    assert control.state("exec-effect")["external_effects"]
    assert not any(event.type == AgentEventType.ERROR for event in events)


async def _collect(events):
    return [event async for event in events]


@pytest.mark.asyncio
async def test_sub_flow_inherits_external_effect_guard(tmp_path):
    effects = tmp_path / "effects.log"
    control = ActiveRunControl(tmp_path / "control.db")
    runtime = _effect_runtime(tmp_path, _EffectTool(effects), control)
    inner = _effect_graph()
    inner.id = "issue903-inner"
    runtime.store.save_graph(inner)
    graph = AgentGraph(name="parent-effect", start_node_id="start")
    graph.add_node("start", NodeConfig(type="start", label="start"))
    graph.add_node(
        "child",
        NodeConfig(
            type="sub_flow",
            label="child",
            tool_params={"flow_id": "issue903-inner"},
        ),
    )
    graph.add_node("end", NodeConfig(type="end", label="end"))
    graph.add_edge("start", "child")
    graph.add_edge("child", "end")
    events = [
        event async for event in runtime.execute_graph(graph, context=_effect_context(control))
    ]
    assert effects.read_text().splitlines() == ["one"]
    assert control.state("exec-effect")["external_effects"]
    assert not any(event.type == AgentEventType.ERROR for event in events)


@pytest.mark.asyncio
async def test_cancel_checkpoint_resume_replays_effect_once(tmp_path):
    effects = tmp_path / "effects.log"
    daemon = _test_daemon(tmp_path)
    graph = _effect_graph()
    graph.id = graph.name
    daemon.store.save_graph(graph)
    daemon.store.create_session("effect-session", graph.name)
    daemon._runtime = _effect_runtime(tmp_path, _EffectTool(effects))
    daemon._runtime.store = daemon.store
    daemon._runtime.active_run_control = daemon._run_control
    daemon._ensure_run_control("exec-effect", attempt_id="attempt-1")
    context = _effect_context(daemon._run_control)
    async for _ in daemon._runtime.execute_graph(graph, context=context):
        pass
    context.current_node_id = "effect"
    await daemon._runtime._save_checkpoint(context, graph)
    saved = daemon.store.load_latest_checkpoint(session_id="effect-session")
    state = json.loads(saved.context_json)
    state["messages"] = [message for message in state["messages"] if message.get("role") != "tool"]
    daemon.store.save_checkpoint(
        graph_id=graph.name,
        session_id="effect-session",
        node_id="effect",
        state=state,
    )
    daemon._execution_contexts["exec-effect"] = context
    daemon._execution_checkpoints["exec-effect"] = (
        lambda: daemon._checkpoint_execution_context("exec-effect")
    )
    daemon._active_executions["exec-effect"] = asyncio.create_task(asyncio.Event().wait())
    try:
        canceled = await daemon._cancel_execution(execution_id="exec-effect", reason="drill")
        assert canceled["status"] == "canceled"
        assert canceled["checkpoint_ref"]
        resumed = await daemon._handle_graph_resume(
            {"graph_id": graph.name, "session_id": "effect-session"}
        )
        assert resumed["status"] == "completed"
        assert effects.read_text().splitlines() == ["one"]
        assert any(
            event["type"] == "tool_result"
            and (event.get("metadata") or {}).get("recovery_replayed") is True
            for event in resumed["events"]
        )
    finally:
        await asyncio.gather(*daemon._active_executions.values(), return_exceptions=True)
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_new_resume_generation_preserves_unresolved_effects(tmp_path):
    control = _control(tmp_path)
    control.append("exec-effect", "accepted", attempt_id="attempt-1", fencing_token=1)
    control.begin_external_effect(
        "exec-effect",
        operation_key="effect:0:issue903_effect",
        effect_hash="hash-1",
        fencing_token=1,
        attempt_id="attempt-1",
    )
    control.append("exec-effect", "outcome_unknown", attempt_id="attempt-1", fencing_token=1)
    resumed = control.append(
        "exec-effect",
        "accepted",
        attempt_id="attempt-2",
        fencing_token=2,
        unresolved_operations=control.state("exec-effect")["unresolved_operations"],
    )
    assert resumed["state"]["unresolved_operations"][0]["operation_key"] == (
        "effect:0:issue903_effect"
    )


@pytest.mark.asyncio
async def test_async_execution_reports_unknown_effect_outcome(tmp_path):
    from agent_runtime.task_store import Task

    effects = tmp_path / "effects.log"
    daemon = _test_daemon(tmp_path)
    daemon._runtime = _effect_runtime(tmp_path, _EffectTool(effects, crash=True))
    daemon._runtime.store = daemon.store
    graph = _effect_graph()
    daemon.store.create_session("effect-session", graph.name)
    daemon._task_store.submit(
        Task(task_id="task-effect", graph_id=graph.name, input="execute", status="running")
    )
    running = asyncio.create_task(
        daemon._run_graph_async(
            "exec-effect",
            graph,
            graph.name,
            "execute",
            "effect-session",
            "task-effect",
            "default",
            {},
        )
    )
    daemon._active_executions["exec-effect"] = running
    try:
        await asyncio.wait_for(running, timeout=5)
        state = daemon._run_control.state("exec-effect")
        task = daemon._task_store.get("task-effect")
        assert state["status"] == "outcome_unknown"
        assert state["unresolved_operations"]
        assert task.status == "failed"
        assert task.last_result["control_status"] == "outcome_unknown"
        assert effects.read_text().splitlines() == ["one"]
    finally:
        await asyncio.gather(running, return_exceptions=True)
        daemon.store.close()
        daemon._task_store.close()
        daemon._run_control.close()


@pytest.mark.asyncio
async def test_checkpoint_resume_starts_at_saved_node(tmp_path):
    calls = []

    class Probe(BaseTool):
        name = "issue903_probe"
        description = "Record execution"
        parameters = {"value": {"type": "string"}}

        async def execute(self, value="", **kwargs):
            calls.append(value)
            return value

    registry = ToolRegistry()
    registry.register(Probe())
    store = AgentStore(str(tmp_path / "resume.db"))
    runtime = AgentRuntime(llm_gateway=None, tool_registry=registry, store=store)
    graph = AgentGraph(name="resume-position", start_node_id="start")
    graph.add_node("start", NodeConfig(type="start", label="start"))
    graph.add_node(
        "first",
        NodeConfig(type="tool", label="first", tool_name="issue903_probe", tool_params={"value": "first"}),
    )
    graph.add_node(
        "second",
        NodeConfig(type="tool", label="second", tool_name="issue903_probe", tool_params={"value": "second"}),
    )
    graph.add_node("end", NodeConfig(type="end", label="end"))
    graph.add_edge("start", "first")
    graph.add_edge("first", "second")
    graph.add_edge("second", "end")
    store.create_session("resume-session", graph.name)
    store.save_checkpoint(
        graph_id=graph.name,
        session_id="resume-session",
        node_id="second",
        state={"messages": [], "iteration_count": 2, "variables": {}},
    )
    async for _ in runtime.resume_from_checkpoint(graph, "resume-session"):
        pass
    assert calls == ["second"]


class _ToolGatewayClient:
    def __init__(self, parallel=False):
        self.parallel = parallel
        self.calls = 0

    async def chat(self, model="", messages=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            calls = [
                {"id": "call-a", "function": {"name": "issue903_effect", "arguments": '{"value":"a"}'}}
            ]
            if self.parallel:
                calls.append(
                    {"id": "call-b", "function": {"name": "issue903_effect", "arguments": '{"value":"b"}'}}
                )
            return type("Response", (), {"content": "", "tool_calls": calls, "usage": {}, "model": model, "finish_reason": "tool_calls"})()
        return type("Response", (), {"content": "done", "tool_calls": [], "usage": {}, "model": model, "finish_reason": "stop"})()


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.asyncio
async def test_llm_tool_paths_persist_effect_receipts(tmp_path, parallel):
    effects = tmp_path / "effects.log"
    control = ActiveRunControl(tmp_path / "control.db")
    gateway = LLMGateway()
    gateway.set_default_client(_ToolGatewayClient(parallel=parallel))
    gateway.register_model(ModelConfig(name="model", provider="local", context_length=2048))
    registry = ToolRegistry()
    registry.register(_EffectTool(effects))
    runtime = AgentRuntime(llm_gateway=gateway, tool_registry=registry)
    runtime.active_run_control = control
    graph = AgentGraph(name="llm-effects", start_node_id="start")
    graph.add_node("start", NodeConfig(type="start", label="start"))
    graph.add_node(
        "llm",
        NodeConfig(type="llm", label="llm", model="model", parallel_tool_calls=parallel),
    )
    graph.add_node("end", NodeConfig(type="end", label="end"))
    graph.add_edge("start", "llm")
    graph.add_edge("llm", "end")
    async for _ in runtime.execute_graph(graph, context=_effect_context(control)):
        pass
    state = control.state("exec-effect")
    assert len(state["external_effects"]) == (2 if parallel else 1)
    assert {effect["operation_key"] for effect in state["external_effects"]} == (
        {"call-a", "call-b"} if parallel else {"call-a"}
    )
    assert state["unresolved_operations"] == []




@pytest.mark.asyncio
async def test_graph_status_evidence_fallback_reports_outcome_unknown(tmp_path):
    daemon = _test_daemon(tmp_path)
    execution_id = "exec-unknown-evidence"
    daemon._write_evidence(
        execution_id,
        {
            "type": "execution.outcome_unknown",
            "execution_id": execution_id,
            "error": "external effect unresolved",
            "events_count": 4,
            "artifact_ids": [],
            "ts": time.time(),
        },
    )
    result = await daemon._handle_graph_status({"execution_id": execution_id})
    assert result["status"] == "outcome_unknown"
    assert result["error"] == "external effect unresolved"
