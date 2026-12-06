"""Tests for issue #665 - daemon graceful exits must be attributable.

28 unattributed AutoRestart events in 94 min: every graceful exit logged a
bare "Daemon stopped" with no signal name or stop reason, so supervisor
restart churn was undiagnosable. stop() now logs stop_reason (signal:NAME /
requested_stop / internal_error / unknown) and the signal handler names the
signal it received.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal

import pytest

from agent_runtime.daemon_server import DaemonServer


@pytest.fixture
def daemon(tmp_path):
    d = DaemonServer(socket_path=str(tmp_path / "test.sock"))
    d._agents_index_loaded = True
    return d


class TestStopReasonLogging:
    async def test_stop_cancels_owned_background_tasks(self, daemon):
        async def pending_worker():
            await asyncio.Event().wait()

        task_names = (
            "_wakeup_eval_task",
            "_mlx_reattach_task",
            "_cluster_task",
            "_shell_registry_task",
            "_http_task",
        )
        tasks = [asyncio.create_task(pending_worker()) for _ in task_names]
        for name, task in zip(task_names, tasks, strict=True):
            setattr(daemon, name, task)

        await daemon.stop()

        assert all(task.cancelled() for task in tasks)
        assert not [
            task for task in asyncio.all_tasks() if task is not asyncio.current_task()
        ]

    async def test_stop_blocks_reattach_respawn_during_shutdown(self, daemon):
        # In-flight RPCs run between stop()'s owned-task snapshot and server
        # close; a re-attach scheduled there used to escape stop() ownership.
        class _RespawningRegistry:
            async def close(self):
                await daemon._ensure_mlx_attached()

        async def down():
            return False

        daemon._check_mlx_health = down
        daemon._mcp_registry = _RespawningRegistry()

        await daemon.stop()

        assert daemon._mlx_reattach_task is None
        assert not [
            task for task in asyncio.all_tasks() if task is not asyncio.current_task()
        ]

    async def test_stop_closes_registered_mcp_transports(self, daemon):
        from unittest.mock import AsyncMock

        from tools import ToolRegistry
        from tools.mcp_tool import MCPRegistry

        mcp = MCPRegistry(ToolRegistry())
        transport = AsyncMock()
        mcp._transports["stdio:test"] = transport
        daemon._mcp_registry = mcp

        await daemon.stop()

        transport.close.assert_awaited_once()

    async def test_stop_logs_reason_default_unknown(self, daemon, caplog):
        with caplog.at_level(logging.INFO, logger="agent_runtime.daemon_server"):
            await daemon.stop()
        assert any("Daemon stopped (stop_reason=unknown)" in r.getMessage() for r in caplog.records)

    async def test_stop_logs_signal_reason(self, daemon, caplog):
        daemon.stop_reason = "signal:SIGTERM"
        with caplog.at_level(logging.INFO, logger="agent_runtime.daemon_server"):
            await daemon.stop()
        assert any("stop_reason=signal:SIGTERM" in r.getMessage() for r in caplog.records)

    async def test_shutdown_rpc_records_requested_stop(self, daemon):
        await daemon._handle_daemon_shutdown({})
        assert daemon.stop_reason == "requested_stop"


class TestSignalPath:
    async def test_sigterm_run_forever_records_signal_reason(self, daemon, monkeypatch, caplog):
        # Full wiring: run_forever installs per-signal handlers; a real
        # SIGTERM must name the signal, set stop_reason, and exit cleanly.
        started = asyncio.Event()

        async def fake_start():
            started.set()

        async def fake_stop():
            return None

        monkeypatch.setattr(daemon, "_validate_config", lambda: None)
        monkeypatch.setattr(daemon, "start", fake_start)
        monkeypatch.setattr(daemon, "stop", fake_stop)

        with caplog.at_level(logging.INFO, logger="agent_runtime.daemon_server"):
            task = asyncio.create_task(daemon.run_forever())
            await asyncio.wait_for(started.wait(), timeout=5)
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.wait_for(task, timeout=5)

        assert daemon.stop_reason == "signal:SIGTERM"
        assert any("received SIGTERM" in r.getMessage() for r in caplog.records)

    async def test_sighup_also_handled(self, daemon, monkeypatch):
        async def fake_start():
            await asyncio.sleep(0)

        async def fake_stop():
            return None

        monkeypatch.setattr(daemon, "_validate_config", lambda: None)
        monkeypatch.setattr(daemon, "start", fake_start)
        monkeypatch.setattr(daemon, "stop", fake_stop)
        task = asyncio.create_task(daemon.run_forever())
        await asyncio.sleep(0.05)
        os.kill(os.getpid(), signal.SIGHUP)
        await asyncio.wait_for(task, timeout=5)
        assert daemon.stop_reason == "signal:SIGHUP"
