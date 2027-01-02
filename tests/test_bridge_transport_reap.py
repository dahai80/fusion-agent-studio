# TEST-002: deterministic subprocess lifecycle verification for
# FusionCodeBridge. Every terminal path (timeout, execution error, stream
# generator close, cancel escalation) must reap the killed child before
# returning, otherwise BaseSubprocessTransport.__del__ fires after the
# loop is closed and emits "RuntimeError: Event loop is closed".

import asyncio
import os
import subprocess

import pytest

from agent_runtime.fusion_code_bridge import CodeTask, FusionCodeBridge


@pytest.fixture
def tracked_procs(monkeypatch):
    procs = []
    real_create = asyncio.create_subprocess_exec

    async def tracked(*args, **kwargs):
        proc = await real_create(*args, **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked)
    return procs


async def _wait_reaped(proc, timeout=5.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if proc.returncode is not None:
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.mark.asyncio
async def test_timeout_path_reaps_killed_process(tracked_procs):
    bridge = FusionCodeBridge(binary_path="/bin/sleep")
    bridge._build_command = lambda t: ["/bin/sleep", "30"]
    task = CodeTask(prompt="30", timeout=0.3)
    result = await bridge.execute(task)
    assert result.exit_code == -1
    assert "Timeout" in result.error
    assert len(tracked_procs) == 1
    assert await _wait_reaped(tracked_procs[0]), (
        "killed process was not reaped before execute() returned; its "
        "transport __del__ can fire after the event loop closes"
    )


@pytest.mark.asyncio
async def test_execution_error_path_kills_and_reaps(tracked_procs, monkeypatch):
    bridge = FusionCodeBridge(binary_path="/bin/sleep")
    bridge._build_command = lambda t: ["/bin/sleep", "30"]
    task = CodeTask(prompt="30", timeout=5.0)

    async def exploding_communicate():
        raise RuntimeError("simulated communicate failure")

    real_create = asyncio.create_subprocess_exec

    async def make_and_break(*args, **kwargs):
        proc = await real_create(*args, **kwargs)
        monkeypatch.setattr(proc, "communicate", exploding_communicate)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", make_and_break)
    result = await bridge.execute(task)
    assert result.exit_code == -1
    assert len(tracked_procs) == 1
    assert await _wait_reaped(tracked_procs[0]), (
        "process left alive after communicate() failure"
    )


@pytest.mark.asyncio
async def test_stream_generator_close_kills_running_process(tracked_procs):
    bridge = FusionCodeBridge(binary_path="/bin/sh")
    task = CodeTask(prompt="30", timeout=30.0)
    bridge._build_command = lambda t: ["/bin/sh", "-c", "echo start; sleep 30"]

    agen = bridge.execute_stream(task)
    await agen.__anext__()
    await agen.aclose()

    assert len(tracked_procs) == 1
    assert await _wait_reaped(tracked_procs[0]), (
        "stream generator close left the child process running"
    )


@pytest.mark.asyncio
async def test_stream_close_closes_pipes_and_reaps_group_descendants(tracked_procs):
    # #1010: the shell spawns a sleeping descendant that inherits the
    # stdout/stderr pipes. Closing the stream must kill the whole process
    # group and close the owned pipes while the loop is still live — a
    # descendant holding a pipe open would block the EOF read below.
    bridge = FusionCodeBridge(binary_path="/bin/sh")
    task = CodeTask(prompt="x", timeout=30.0)
    descendant_marker = f"sleep 3001010{os.getpid()}"
    bridge._build_command = lambda t: [
        "/bin/sh", "-c", f"echo start; {descendant_marker}"
    ]

    agen = bridge.execute_stream(task)
    await agen.__anext__()
    await agen.aclose()

    proc = tracked_procs[0]
    assert await _wait_reaped(proc), "stream close left the shell unreaped"
    data = await asyncio.wait_for(proc.stdout.read(), timeout=2.0)
    assert data == b"", "stdout pipe not driven to EOF after stream close"
    deadline = asyncio.get_event_loop().time() + 5.0
    while asyncio.get_event_loop().time() < deadline:
        if subprocess.run(
            ["pgrep", "-f", descendant_marker], capture_output=True
        ).returncode != 0:
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("group descendant outlived the stream close")


@pytest.mark.asyncio
async def test_cancel_escalation_reaps_after_kill(tracked_procs, monkeypatch):
    bridge = FusionCodeBridge(binary_path="/bin/sleep")
    task = CodeTask(prompt="30", timeout=30.0)
    bridge._build_command = lambda t: ["/bin/sleep", "30"]

    def stubborn_terminate():
        # Process.terminate() is a synchronous contract; a no-op double
        # here simulates terminate() succeeding without effect so the
        # escalation path (kill) is exercised.
        pass

    execute_task = asyncio.create_task(bridge.execute(task))
    await asyncio.sleep(0.2)
    proc = tracked_procs[0]
    monkeypatch.setattr(proc, "terminate", stubborn_terminate)
    await bridge.cancel()
    result = await execute_task
    assert result is not None
    assert await _wait_reaped(proc), (
        "cancel escalation killed the process but did not reap it"
    )
