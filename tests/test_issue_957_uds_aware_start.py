import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agent_runtime.daemon_server import DaemonServer
from agent_runtime.rpc_auth import PRE_AUTH_ALLOWLIST

logger = logging.getLogger(__name__)


@pytest.mark.asyncio
async def test_daemon_active_sessions_returns_only_count(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_STUDIO_SOCKET", str(tmp_path / "s.sock"))
    server = DaemonServer()
    server._active_executions = {"a": MagicMock(), "b": MagicMock(), "c": MagicMock()}
    result = await server._handle_daemon_active_sessions({})
    assert result == {"active_sessions": 3}
    # no secret fields leak through
    assert "ws_token" not in result
    assert "api_key" not in result
    assert "auth_dir" not in result


@pytest.mark.asyncio
async def test_daemon_active_sessions_zero_when_idle(tmp_path):
    server = DaemonServer()
    server._active_executions = {}
    result = await server._handle_daemon_active_sessions({})
    assert result == {"active_sessions": 0}


def test_active_sessions_in_pre_auth_allowlist():
    assert "daemon.active_sessions" in PRE_AUTH_ALLOWLIST
    # the existing health probes remain allowlisted
    assert "ping" in PRE_AUTH_ALLOWLIST
    assert "daemon.ping" in PRE_AUTH_ALLOWLIST


def test_active_sessions_dispatched_via_core_handlers():
    server = DaemonServer()
    handler = server._get_handler("daemon.active_sessions")
    assert handler is not None
    assert handler == server._handle_daemon_active_sessions


def test_start_sh_no_op_requires_uds_health():
    # Structural guard: the early-exit in start() must consult is_healthy
    # (process + UDS), not just is_running. Otherwise a live process with a
    # missing UDS would short-circuit into a false-success "already running"
    # and skip replacement of the unhealthy daemon.
    start_sh = Path(__file__).resolve().parents[1] / "start.sh"
    body = start_sh.read_text()
    # the early-exit branch must gate on is_healthy
    assert "if is_healthy; then" in body, (
        "start() early-exit must use is_healthy so a process-only state "
        "with a broken UDS is NOT treated as ready"
    )
    # the unhealthy-but-running branch must fall through to a real restart
    assert "unhealthy" in body.lower() or "replacement" in body.lower() or "stop" in body, (
        "start() must handle the running-but-unhealthy case by stopping the "
        "stale process before launching a new one"
    )
