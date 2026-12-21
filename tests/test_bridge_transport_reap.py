# TEST-002: deterministic subprocess lifecycle verification for
# FusionCodeBridge. Every terminal path (timeout, execution error, stream
# generator close, cancel escalation) must reap the killed child before
# returning, otherwise BaseSubprocessTransport.__del__ fires after the
# loop is closed and emits "RuntimeError: Event loop is closed".

import asyncio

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
async def test_cancel_escalation_reaps_after_kill(tracked_procs, monkeypatch):
    bridge = FusionCodeBridge(binary_path="/bin/sleep")
    task = CodeTask(prompt="30", timeout=30.0)
    bridge._build_command = lambda t: ["/bin/sleep", "30"]

    async def stubborn_terminate():
        # terminate() has no effect on this fake target because /bin/sleep
        # actually dies; instead simulate terminate() succeeding but the
        # process ignoring it by patching terminate to a no-op so the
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
