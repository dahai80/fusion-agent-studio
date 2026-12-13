"""Background terminal + task handles — terminal(background=true) returns a
handle immediately; task_output/task_stop/task_list manage the handle.

Previously the terminal tool was one-shot: every command blocked its caller
until exit, so long-running work (dev servers, builds, watchers) wedged the
agent loop. Background spawns run in their own process group (task_stop kills
children too), tee output to a log file, and apply the same catastrophic
command blocklist as foreground runs.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from tools.registry import ToolRegistry
from tools.task_tools import TaskListTool, TaskOutputTool, TaskStopTool, get_task_registry
from tools.terminal_tools import TerminalTool


@pytest.fixture(autouse=True)
def _clean_registry():
    # Fresh registry per test so task ids/asserts never see leftovers.
    import tools.task_tools as tt

    old = tt._registry
    tt._registry = tt.BackgroundTaskRegistry()
    yield
    tt._registry = old


def _registry_with_terminal():
    r = ToolRegistry()
    r.register(TerminalTool())
    r.register(TaskOutputTool())
    r.register(TaskStopTool())
    r.register(TaskListTool())
    return r


async def _wait_status(task_id, statuses, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rec = get_task_registry().get(task_id)
        if rec and rec.status in statuses:
            return rec
        await asyncio.sleep(0.05)
    raise AssertionError(f"task {task_id} never reached {statuses}")


class TestBackgroundSpawn:
    @pytest.mark.asyncio
    async def test_spawn_returns_handle_immediately(self):
        term = TerminalTool()
        t0 = time.monotonic()
        result = await term.execute(command="sleep 5", background=True)
        elapsed = time.monotonic() - t0
        assert result.startswith("Started background task task-"), result
        assert "task_output" in result and "task_stop" in result
        assert elapsed < 3.0, f"spawn blocked for {elapsed:.1f}s — not background"
        task_id = result.split()[3]
        rec = get_task_registry().get(task_id)
        assert rec is not None and rec.status == "running"
        assert rec.pid is not None
        # Cleanup.
        stop = TaskStopTool()
        await stop.execute(task_id=task_id)

    @pytest.mark.asyncio
    async def test_output_polls_and_completion_status(self):
        term = TerminalTool()
        result = await term.execute(
            command="echo hello-bg; echo err-bg >&2", background=True
        )
        task_id = result.split()[3]
        rec = await _wait_status(task_id, {"completed", "failed"})
        assert rec.status == "completed", rec.status
        assert rec.exit_code == 0
        out = await TaskOutputTool().execute(task_id=task_id)
        assert "hello-bg" in out
        assert "err-bg" in out  # stderr merged into the log
        assert "status=completed" in out
        assert "exit code 0" in out

    @pytest.mark.asyncio
    async def test_stop_kills_process_group(self):
        # Children spawned by the command must die with the group.
        term = TerminalTool()
        result = await term.execute(
            command="sleep 30 & sleep 30", background=True
        )
        task_id = result.split()[3]
        rec = get_task_registry().get(task_id)
        assert rec and rec.pid is not None
        stop_result = await TaskStopTool().execute(task_id=task_id)
        assert "stopped" in stop_result
        await _wait_status(task_id, {"stopped"})
        assert rec.exit_code is not None

    @pytest.mark.asyncio
    async def test_list_shows_tasks(self):
        term = TerminalTool()
        r1 = await term.execute(command="echo one", background=True)
        r2 = await term.execute(command="echo two", background=True)
        listing = await TaskListTool().execute()
        assert r1.split()[3] in listing
        assert r2.split()[3] in listing

    @pytest.mark.asyncio
    async def test_unknown_task_ids_error_cleanly(self):
        out = await TaskOutputTool().execute(task_id="task-nope")
        assert out.startswith("Error:")
        stop = await TaskStopTool().execute(task_id="task-nope")
        assert stop.startswith("Error:")

    @pytest.mark.asyncio
    async def test_catastrophic_blocklist_applies_to_background(self):
        term = TerminalTool()
        result = await term.execute(command="rm -rf /", background=True)
        assert result.startswith("Error: command matched a catastrophic pattern")

    @pytest.mark.asyncio
    async def test_background_docker_rejected(self):
        term = TerminalTool()
        result = await term.execute(command="echo x", background=True, workspace="docker")
        assert result.startswith("Error: background=true is only supported")

    @pytest.mark.asyncio
    async def test_foreground_mode_unaffected(self):
        term = TerminalTool()
        result = await term.execute(command="echo fg-ok", timeout=10)
        assert "fg-ok" in result


class TestRegistryWiring:
    def test_task_tools_registered_in_default_registry(self):
        from tools import create_default_registry

        registry = create_default_registry()
        for name in ("task_output", "task_stop", "task_list"):
            tool = registry.get(name)
            assert tool is not None, f"{name} not registered"
            assert tool.name == name

    def test_terminal_schema_exposes_background(self):
        term = TerminalTool()
        assert "background" in term.parameters
